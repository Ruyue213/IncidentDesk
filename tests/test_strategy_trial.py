"""Offline accounting tests. No model configuration, network, or user workspace."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Barrier
from types import SimpleNamespace

import pytest

from incident_desk.agent.budget import BudgetExceeded, CallLedger
from incident_desk.projects import ProjectStore
from incident_desk.settings import Settings
from scripts import compare_live_strategies as comparison
from scripts.compare_live_strategies import (
    SCOPE,
    _observed,
    import_completed_trials,
    reserve_trial,
    settle_trial,
)

FIRST = "a" * 32
SECOND = "b" * 32
THIRD = "c" * 32


def ledger(home, budget=300):
    settings = Settings.model_construct(local_dir=home, project_budget_cny=budget)
    return CallLedger(settings.app_db, settings)


def test_opening_label_does_not_mistake_negated_phrase_for_a_verdict():
    assert comparison.opening_label("业务通过。未发现业务异常。") == "业务通过"
    assert comparison.opening_label("业务异常：检查配置") == "业务异常"
    assert comparison.opening_label("稍后确认是否业务通过") is None
    assert comparison.opening_label("业务通过率降低") is None


def synthetic_calls(home, trial):
    local = ledger(home / "strategy-trials" / trial)
    for status in ("SUCCEEDED", "FAILED", "IN_FLIGHT"):
        call = local.reserve("isolated", "runtime", "offline-model", {"mock": status})
        if status != "IN_FLIGHT":
            local.finish(
                call,
                status=status,
                duration=0.25,
                usage={"input_tokens": 100, "output_tokens": 20} if status == "SUCCEEDED" else None,
            )
    return local


def total(main):
    with main.connect() as db:
        return db.execute(
            "SELECT SUM(COALESCE(known_cost_cny,reserved_cny)) FROM model_calls"
        ).fetchone()[0]


def test_settlement_keeps_unknown_charges_and_isolates_private_columns(tmp_path):
    main = ledger(tmp_path, 2)
    assert reserve_trial(main, FIRST) == 2
    local = synthetic_calls(tmp_path, FIRST)
    for target in (local, main):
        with target.connect() as db:
            db.execute("ALTER TABLE model_calls ADD COLUMN private_text TEXT")
    with local.connect() as db:
        db.execute("UPDATE model_calls SET private_text='do not copy'")
    with pytest.raises(BudgetExceeded):
        main.reserve("runtime", "runtime", "mock", {})
    assert settle_trial(main, FIRST) == 3
    assert total(main) == pytest.approx(total(local))
    transferred = {row["status"]: row for row in main.rows(SCOPE)}
    assert set(transferred) == {"SUCCEEDED", "FAILED", "IN_FLIGHT"}
    for src in local.rows():
        row = transferred[src["status"]]
        assert row["id"].endswith(src["id"])
        assert row["run_id"] != "isolated"
        assert row["private_text"] is None
        for field in ("reserved_cny", "known_cost_cny", "request_sha256", "pricing_json"):
            assert row[field] == src[field]
    assert import_completed_trials(main, [FIRST]) == 0
    assert reserve_trial(main, SECOND) == pytest.approx(2 - total(local))
    assert total(main) == pytest.approx(2)


def test_crashed_trial_and_settlement_failure_retain_full_reservation(tmp_path):
    main = ledger(tmp_path, 2)
    reserve_trial(main, FIRST)
    main = ledger(tmp_path, 2)
    with pytest.raises(ValueError, match="private trial"):
        settle_trial(main, FIRST)
    local = synthetic_calls(tmp_path, FIRST)
    with local.connect() as db:
        db.execute("UPDATE model_calls SET reserved_cny=-1 WHERE status='IN_FLIGHT'")
    with pytest.raises(ValueError, match="Invalid trial accounting"):
        settle_trial(main, FIRST)
    with pytest.raises(ValueError, match="still active"):
        import_completed_trials(main, [FIRST])
    with pytest.raises(BudgetExceeded):
        reserve_trial(main, SECOND)
    assert len(main.rows()) == 1 and total(main) == 2


def test_explicit_backfill_is_atomic_idempotent_and_prevents_double_spending(tmp_path):
    main = ledger(tmp_path, 300)
    first = synthetic_calls(tmp_path, FIRST)
    second = synthetic_calls(tmp_path, SECOND)
    with pytest.raises(BudgetExceeded, match="Import previous"):
        reserve_trial(main, THIRD)
    with pytest.raises(ValueError, match="private trial"):
        import_completed_trials(main, [FIRST, THIRD])
    assert main.rows() == []
    assert import_completed_trials(main, [FIRST, SECOND, FIRST]) == 6
    assert import_completed_trials(main, [FIRST, SECOND]) == 0
    assert total(main) == pytest.approx(total(first) + total(second))
    assert reserve_trial(main, THIRD) == 2
    assert total(main) == pytest.approx(2 + total(first) + total(second))
    with second.connect() as db:
        db.execute("UPDATE model_calls SET known_cost_cny=0.1 WHERE status='SUCCEEDED'")
    with pytest.raises(ValueError, match="changed"):
        import_completed_trials(main, [SECOND])


def test_concurrent_trials_and_runtime_share_one_atomic_limit(tmp_path):
    main = ledger(tmp_path, 1.01)
    barrier = Barrier(3)

    def compete(trial):
        barrier.wait(timeout=5)
        try:
            if trial:
                reserve_trial(main, trial)
            else:
                main.reserve("runtime", "runtime", "mock", {})
        except BudgetExceeded:
            return False
        return True

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sum(pool.map(compete, [None, FIRST, SECOND])) == 1
    assert len(main.rows()) == 1 and 0 < total(main) <= 1.01


def test_backfill_rejects_outside_directory_and_symbolic_link(tmp_path):
    main = ledger(tmp_path)
    with pytest.raises(ValueError, match="directory ID"):
        import_completed_trials(main, ["../outside"])
    local = synthetic_calls(tmp_path, FIRST)
    (tmp_path / "strategy-trials" / SECOND).symlink_to(local.path.parent, target_is_directory=True)
    with pytest.raises(ValueError, match="private trial"):
        import_completed_trials(main, [SECOND])
    assert main.rows() == []


@pytest.mark.parametrize(
    "quote,fault,ok",
    [
        ('{"distance": 1}', True, True),
        ('"distance":10', True, False),
        ('"distance":1.2', True, False),
        ('{"distance":0,"a":3}', False, True),
        ('"business_ok":false', True, True),
        ('"business_ok":falsehood', True, False),
    ],
)
def test_probe_citation_requires_exact_value(quote, fault, ok):
    assert _observed(quote, fault, quote) is ok
    assert not _observed('"distance":1', True, '{"response": {"distance":10}}')


@pytest.mark.asyncio
@pytest.mark.parametrize("aborted", [False, True])
async def test_script_holds_shared_budget_until_last_call_even_on_error(
    tmp_path, monkeypatch, aborted
):
    main = ledger(tmp_path, 1.25)
    fake = main.settings.model_copy(update={"api_key": True})
    monkeypatch.setattr(comparison, "load_settings", lambda: main.settings)
    monkeypatch.setattr(
        comparison,
        "ModelConfigStore",
        lambda base: SimpleNamespace(
            active_version=lambda: 1,
            settings_for_version=lambda version: fake,
        ),
    )
    monkeypatch.setattr(comparison, "route_service", lambda config: nullcontext())

    def prepare(settings, url, target, unused):
        ProjectStore(settings.local_dir).save(
            {
                "id": comparison.PROJECT_ID,
                "root": target,
                "name": "isolated",
            }
        )

    async def measure(repo, settings, project, strategy, fault):
        assert total(main) == settings.project_budget_cny == 1.25
        source = CallLedger(settings.app_db, settings)
        call = source.reserve("test", "runtime", "mock", {})
        if aborted:
            source.finish(call, status="FAILED", duration=0.0)
            raise RuntimeError("offline failure")
        source.finish(
            call,
            status="SUCCEEDED",
            duration=0.0,
            usage={
                "input_tokens": 10,
                "output_tokens": 20,
            },
        )
        return {"status": "SUCCEEDED", "operation_created": False}

    monkeypatch.setattr(comparison, "prepare_project", prepare)
    monkeypatch.setattr(comparison, "measure", measure)
    if aborted:
        with pytest.raises(RuntimeError, match="offline failure"):
            await comparison.trial()
        [row] = main.rows(SCOPE)
        assert row["status"] == "FAILED" and row["known_cost_cny"] is None
    else:
        await comparison.trial()
        rows = main.rows(SCOPE)
        assert len(rows) == 6 and all(row["status"] == "SUCCEEDED" for row in rows)
    assert 0 < total(main) < 1.25
