"""Regression probes for the redacted review and the frozen, offline policy suite."""

import json
import sqlite3

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from incident_desk.agent.budget import CallLedger
from incident_desk.api.evaluations import create_evaluations_router
from incident_desk.evaluation import benchmark as policy
from incident_desk.evaluation import review
from incident_desk.outcomes import OutcomeInput, OutcomeStore
from incident_desk.settings import Settings
from incident_desk.storage.repository import Repository

INPUT = {
    "service_id": "secret-project",
    "mode": "live",
    "strategy": "adaptive",
    "action_scope": "read_only",
    "question": "secret-question",
    "project_version": 1,
    "start": "2026-01-01T00:00:00Z",
    "end": "2026-01-01T01:00:00Z",
}
PROOF = {
    "id": "secret-snapshot",
    "version": "v1",
    "source": "business_probe",
    "content": "secret-probe",
    "observed_at": "2026-01-01T00:10:00Z",
    "provenance": {"purpose": "operator_outcome_verification", "business_ok": True},
}
REF = {"id": PROOF["id"], "version": PROOF["version"], "quote": PROOF["content"]}


@pytest_asyncio.fixture
async def setup(tmp_path):
    settings = Settings(_env_file=None, api_key=None, local_dir=tmp_path)
    repo = Repository(settings.app_db)
    await repo.init()
    app = FastAPI()
    app.include_router(create_evaluations_router(settings, repo))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        yield client, repo, settings
    await repo.close()


@pytest.mark.asyncio
async def test_frozen_contract_scores_match_across_ui_cli_and_repetitions(setup):
    client, _, _ = setup
    report = (await client.get("/api/evaluations/benchmark")).json()
    assert report == policy.benchmark()
    assert report["scope"] == "synthetic_policy_only"
    assert report["gate"] == {"passed": True, "controls_ok": True, "failed_ids": []}
    assert [r["correct"] for r in report["summaries"]] == [4, 9, 18]
    assert report["claim_score"]["correct"] == 12
    assert report["repeatability"] == {"consistent": 66, "comparisons": 66, "repeats": 3}
    assert len(report["routes"][0]["trials"]["agent"]["attempts"]) == 3


@pytest.mark.asyncio
async def test_invalid_dataset_fails_closed_before_policy_use(setup, tmp_path, monkeypatch):
    client, _, _ = setup
    changed = tmp_path / "private-input.json"
    changed.write_text("{}")
    monkeypatch.setattr(policy, "DATASET", changed)
    response = await client.get("/api/evaluations/benchmark")
    assert response.status_code == 503
    assert "private-input" not in response.text


def test_errors_wrong_actions_and_changed_controls_are_never_dropped(monkeypatch):
    baseline = policy.benchmark()
    monkeypatch.setattr(policy.investigation, "route_decision", lambda *a, **kw: {})
    monkeypatch.setattr(policy.investigation, "check_claim", lambda *a: [])
    report = policy.benchmark()
    assert not report["gate"]["passed"] and not report["gate"]["controls_ok"]
    assert report["summaries"][2]["errors"] == 18
    assert report["claim_score"]["false_negatives"] == 6
    diff = policy.compare(baseline, report)
    assert len(diff["regressions"]) == 24
    assert not diff["fixes"]
    assert policy.compare(report, baseline)["fixes"] == diff["regressions"]
    with pytest.raises(ValueError):
        policy.compare(baseline | {"claims": []}, report)
    with pytest.raises(ValueError):
        policy.compare(baseline | {"dataset_sha256": "different"}, report)


def test_inconsistent_repeated_dispatch_rejects_even_a_correct_first_attempt(monkeypatch):
    original = policy.investigation.route_decision
    count = 0

    def flaky(signals, strategy):
        nonlocal count
        result = original(signals, strategy)
        if strategy == "adaptive":
            count += 1
            if count == 2:
                result["route"] = "investigate"
        return result

    monkeypatch.setattr(policy.investigation, "route_decision", flaky)
    report = policy.benchmark()
    assert not report["gate"]["passed"]
    assert report["gate"]["failed_ids"] == ["S01"]
    assert report["repeatability"]["consistent"] == 65


def test_external_labels_require_full_unchanged_suite_and_never_override_gate():
    report = policy.benchmark()
    sheet = policy.review_sheet(report)
    assert all("expected" not in case and "trials" not in case for case in sheet["cases"])
    with pytest.raises(ValueError):
        policy.compare_labels(report, sheet)
    sheet["labels"].update({r["id"]: r["expected"] for r in report["routes"]})
    sheet["labels"].update({c["id"]: c["expected_flag"] for c in report["claims"]})
    sheet["labels"]["S01"] = "investigate"
    result = policy.compare_labels(report, sheet)
    assert result["route_matches"]["adaptive"] == 17
    assert result["policy_disagreements"] == ["S01"]
    assert result["source"] == "external_labels_unverified"
    assert report["gate"]["passed"]
    sheet["cases"][0]["title"] = "changed"
    with pytest.raises(ValueError):
        policy.compare_labels(report, sheet)


@pytest.mark.asyncio
async def test_review_cannot_create_ledger_outcomes_events_or_replay_effects(setup):
    client, repo, settings = setup
    run, _ = await repo.create_run(INPUT, "secret-submission")
    run_id = run["id"]
    path = f"/api/runs/{run_id}/evaluation"
    before = await repo.events(run_id)
    assert (await client.get("/api/runs/unknown/evaluation")).status_code == 404
    assert (await client.post(path)).status_code == 405
    report = (await client.get(path)).json()
    assert report["operator"] is None and not report["groups"]
    assert report["evidence"]["business_ok"] is None
    assert await repo.events(run_id) == before
    assert await repo.get_run(run_id) == run
    with sqlite3.connect(settings.app_db) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM sqlite_master WHERE name IN ('outcomes', 'model_calls')"
            ).fetchone()[0]
            == 0
        )


@pytest.mark.asyncio
async def test_trace_redaction_group_scope_and_recent_failed_probe(setup):
    client, repo, settings = setup
    run, _ = await repo.create_run(INPUT, "secret-task")
    run_id = run["id"]
    await repo.record_event(run_id, "secret-kind", {"data": "secret-raw"})
    await repo.record_event(run_id, "tool.started", {"tool": "secret-tool"})
    await repo.record_event(
        run_id,
        "tool.finished",
        {
            "tool": "run_business_probe",
            "call_id": "secret-id",
            "status": "error",
            "duration_ms": 12.4,
            "message": "secret-message",
        },
    )
    await repo.save_evidence(run_id, PROOF)
    await repo.transition(
        run_id,
        "SUCCEEDED",
        diagnosis={
            "summary": "secret-summary",
            "supporting_evidence": [REF, REF | {"quote": "wrong"}],
        },
    )
    await OutcomeStore(settings.app_db).record(
        run_id,
        OutcomeInput(
            diagnosis_assessment="confirmed",
            diagnosis_reason="secret-evaluation",
            recovery_assessment="verified",
            recovery_reason="secret-recovery",
            verification_references=[REF],
        ),
    )
    await repo.save_evidence(
        run_id,
        PROOF
        | {
            "id": "secret-latest",
            "observed_at": "2026-01-01T00:11:00Z",
            "provenance": {"purpose": "operator_outcome_verification", "business_ok": False},
        },
    )
    for idx, extra in enumerate([{"project_version": 2}, {"service_id": "unrelated"}]):
        other, _ = await repo.create_run(INPUT | extra, f"other-{idx}")
        await repo.transition(other["id"], "SUCCEEDED")
    report = (await client.get(f"/api/runs/{run_id}/evaluation")).json()
    assert "secret" not in json.dumps(report) and run_id not in json.dumps(report)
    assert report["trace"][1]["kind"] == "other"
    assert report["trace"][2]["tool"] is None
    assert report["trace"][3]["duration_ms"] == 12.4
    assert not report["independent_verification"]
    assert report["operator"]["recovery"] == "verified"
    assert report["evidence"] == {"matched": 1, "references": 2, "checks": 2, "business_ok": False}
    assert set(report["findings"]) == {"tool", "citation", "probe", "stale_assessment"}
    assert len(report["groups"]) == report["groups"][0]["trials"] == 1
    assert report["groups"][0]["annotated"] == report["groups"][0]["confirmed"] == 1


@pytest.mark.asyncio
async def test_partial_trace_unknown_cost_and_failure_denominators(setup, monkeypatch):
    client, repo, settings = setup
    monkeypatch.setattr(review, "EVENT_LIMIT", 1)
    first, _ = await repo.create_run(INPUT, "active")
    await repo.transition(first["id"], "SUCCEEDED")
    failed, _ = await repo.create_run(INPUT, "failed")
    await repo.transition(failed["id"], "FAILED", error={"type": "BudgetExceeded"})
    ledger = CallLedger(settings.app_db, settings)
    success_call = ledger.reserve(first["id"], "offline-test", "test", {})
    ledger.finish(
        success_call,
        status="SUCCEEDED",
        duration=0.15,
        usage={"input_tokens": 10, "output_tokens": 0},
    )
    pending = ledger.reserve(failed["id"], "offline-test", "test", {})
    path = f"/api/runs/{failed['id']}/evaluation"
    data = (await client.get(path)).json()
    assert data["truncated"] and len(data["trace"]) == 1
    group = data["groups"][0]
    assert group["succeeded"] == 1 and group["trials"] == 2
    assert group["unknown_usage_calls"] == 1 and group["cost_per_success_cny"] is None
    assert set(data["findings"]) == {"budget", "unsettled"}
    ledger.finish(
        pending, status="FAILED", duration=0.1, usage={"input_tokens": 10, "output_tokens": 5}
    )
    result = (await client.get(path)).json()["groups"][0]
    assert result["known_tokens"] == 25 and result["model_calls"] == 2
    assert result["cost_per_success_cny"] == sum(r["known_cost_cny"] for r in ledger.rows()) > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", [{"outcome": "unavailable"}, {"http_status": None}])
async def test_latest_probe_transport_failure_is_not_a_negative_assertion(setup, transport):
    client, repo, settings = setup
    run, _ = await repo.create_run(INPUT, "prior-pass")
    run_id = run["id"]
    # The prior pass has a later clock reading, but its instant precedes the timeout.
    await repo.save_evidence(run_id, PROOF | {"collected_at": "2026-01-01T08:00:00+08:00"})
    await repo.transition(run_id, "SUCCEEDED", diagnosis={"supporting_evidence": [REF]})
    await OutcomeStore(settings.app_db).record(
        run_id,
        OutcomeInput(
            diagnosis_assessment="confirmed",
            diagnosis_reason="secret-reason",
            recovery_assessment="verified",
            recovery_reason="secret-prior-check",
            verification_references=[REF],
        ),
    )
    await repo.save_evidence(
        run_id,
        PROOF
        | {
            "id": "secret-transport",
            "collected_at": "2026-01-01T00:11:00Z",
            "content": json.dumps(transport | {"business_ok": False, "error": "secret-error"}),
            "provenance": PROOF["provenance"] | {"business_ok": False},
        },
    )
    data = (await client.get(f"/api/runs/{run_id}/evaluation")).json()
    assert "secret" not in json.dumps(data)
    assert data["evidence"]["checks"] == 2
    assert data["evidence"]["business_ok"] is None
    assert data["operator"]["recovery"] == "verified" and data["groups"][0]["verified"] == 1
    assert data["findings"] == ["unavailable"]


def test_latest_check_uses_absolute_time_and_refuses_unorderable_evidence():
    prior = PROOF | {"observed_at": "2026-01-01T08:00:00+08:00"}
    latest = PROOF | {"provenance": PROOF["provenance"] | {"business_ok": False}}
    assert review._latest_business_result([prior, latest]) is False
    assert review._latest_business_result([latest, prior]) is False
    assert review._latest_business_result([PROOF, latest]) is None
    assert review._latest_business_result([PROOF, latest | {"observed_at": "bad"}]) is None
    assert review._latest_business_result([PROOF | {"observed_at": "2026-01-01T00:00:00"}]) is None
    assert (
        review._latest_business_result(
            [
                PROOF
                | {
                    "content": {"business_ok": True, "http_status": 200},
                    "provenance": {"purpose": "operator_outcome_verification"},
                }
            ]
        )
        is True
    )


@pytest.mark.asyncio
async def test_recovered_probe_and_degraded_tools_do_not_rewrite_negative_label(setup):
    client, repo, settings = setup
    run, _ = await repo.create_run(INPUT, "prior-failure")
    run_id = run["id"]
    for status in ("complete", "refused", "degraded", "unavailable"):
        await repo.record_event(
            run_id, "tool.finished", {"tool": "search_knowledge", "status": status}
        )
    await repo.save_evidence(
        run_id,
        PROOF
        | {
            "provenance": PROOF["provenance"] | {"business_ok": False},
        },
    )
    await repo.transition(run_id, "SUCCEEDED", diagnosis={"supporting_evidence": [REF]})
    await OutcomeStore(settings.app_db).record(
        run_id,
        OutcomeInput(
            diagnosis_assessment="confirmed",
            diagnosis_reason="secret-reason",
            recovery_assessment="failed",
            recovery_reason="secret-failed",
            verification_references=[REF],
        ),
    )
    await repo.save_evidence(
        run_id,
        PROOF
        | {
            "id": "later-passed",
            "observed_at": "2026-01-01T00:11:00Z",
        },
    )
    data = (await client.get(f"/api/runs/{run_id}/evaluation")).json()
    assert data["evidence"]["business_ok"] is True
    assert data["operator"]["recovery"] == "failed" and data["groups"][0]["verified"] == 0
    assert set(data["findings"]) == {"tool", "collection", "recheck_assessment"}
    assert [e["status"] for e in data["trace"] if e["kind"] == "tool.finished"] == [
        "complete",
        "refused",
        "degraded",
        "unavailable",
    ]
