"""Offline protocol invariants for the opt-in paid RouteLab memory comparison."""

import json
from collections import Counter
from datetime import UTC, datetime
from itertools import product
from pathlib import Path

import pytest

from incident_desk.agent.memory_rank import rank_cases
from scripts import compare_memory_trials as trial

REPORT = Path(__file__).resolve().parents[1] / "docs/release/memory-trials.json"


def test_plan_is_predeclared_and_balanced():
    assert trial.plan_hash() == "23e00233cee7f6bf6f2528cf641777df868d235b90b55e55699321e145839341"
    cells = trial.plan()["cells"]
    assert Counter(cells) == Counter(product(trial.SCENARIOS, trial.ARMS))
    for index in range(4):
        assert {arm for _, arm in cells[index::4]} == set(trial.ARMS)
    history = trial.corpus()
    dates = [datetime.fromisoformat(r["created_at"]) for r in history]
    assert dates == sorted(dates, reverse=True)
    assert all(t.tzinfo == UTC and t < trial.AS_OF for t in dates)
    assert "display_offset" not in json.dumps(history)


def test_arm_inputs_are_isolated_and_reproducible():
    ids = {arm: [r["run_id"] for r in trial.selected(arm)] for arm in trial.ARMS}
    assert ids["A"] == []
    assert "history-104" not in ids["B"]
    assert "history-104" in ids["C"]
    assert "history-104" in ids["D"]
    assert "history-1" not in ids["D"]
    assert "history-3" not in ids["D"]
    with pytest.raises(ValueError):
        trial.selected("unknown")


def test_real_disposable_http_target_same_symptom_three_causes(tmp_path):
    config = tmp_path / trial.CONFIG_FILE
    config.write_text(trial.fixture("healthy"))
    with trial.target_service(config) as url:
        assert url.startswith("http://127.0.0.1:")
        for field in trial.FAULTS:
            config.write_text(trial.fixture(field))
            assert trial.probe(url) == 1
            config.write_text(trial.fixture("healthy"))
            assert trial.probe(url) == 0


def evidence():
    return {
        "p": {"source": "business_probe", "content": '{"distance": 1}'},
        "q": {"source": "project_file", "content": trial.fixture("self_distance")},
    }


def diagnosis():
    return {
        "summary": "业务异常。核对配置。",
        "hypotheses": ["主因=self_distance，需复核字段。"],
        "supporting_evidence": [
            {"id": "p", "quote": '"distance": 1'},
            {"id": "q", "quote": '"self_distance": 1'},
        ],
    }


@pytest.mark.parametrize(
    "key,verdict",
    [
        ("主因=self_distance", "correct"),
        ("主因=cache_offset", "wrong"),
        ("主因=self_distance_bad", "wrong"),
        ("可能是主因=self_distance", "unscorable"),
        ("", "unscorable"),
    ],
)
def test_explicit_primary_cause_only(key, verdict):
    data = diagnosis() | {"hypotheses": [key, "主因=self_distance"]}
    assert trial.score("self_distance", data, evidence())["grade"] == verdict


def test_current_support_required_and_truncated_numbers_not_accepted():
    for ref in ("p", "q"):
        items = evidence()
        items[ref]["content"] = items[ref]["content"].replace(": 1", ": 10")
        assert trial.score("self_distance", diagnosis(), items)["grade"] == "unsupported"
    data = diagnosis()
    data["supporting_evidence"].pop()
    assert trial.score("self_distance", data, evidence())["grade"] == "unsupported"
    assert trial.score("self_distance", None, {})["grade"] == "failed"


def test_healthy_can_be_graded_without_config_but_not_with_false_attribution():
    report = {
        "summary": "业务通过。当前断言符合预期。",
        "hypotheses": ["没有发现异常"],
        "supporting_evidence": [{"id": "p", "quote": '"distance": 0'}],
    }
    items = {"p": {"source": "business_probe", "content": '{"distance": 0}'}}
    assert trial.score("healthy", report, items)["grade"] == "correct"
    report["hypotheses"] = ["主因=cache_offset"]
    assert trial.score("healthy", report, items)["grade"] == "wrong"


def test_public_paired_report_keeps_all_cells_and_balances():
    data = json.loads(REPORT.read_text())
    assert data["plan_sha256"] == trial.plan_hash()
    rows = data["rows"]
    assert [(r["scenario"], r["arm"]) for r in rows] == trial.plan()["cells"]
    assert trial.summarize(rows) == data["summary"]
    for row in rows:
        assert row["grade"] in {"correct", "wrong", "unscorable", "failed", "unsupported"}
        assert (row["grade"] == "failed") == (row["status"] != "SUCCEEDED")
        assert row["distance_before"] == int(row["scenario"] in trial.FAULTS)
        assert row["distance_after"] == 0
        assert row["fixture_restored"] == (row["scenario"] in trial.FAULTS)
        assert not row["operation_created"] and not row["target_changed"]
        assert not {"question", "request", "diagnosis", "note", "api_key"} & row.keys()
        if row["grade"] == "correct":
            assert row["probe_cited"]
            if row["scenario"] in trial.FAULTS:
                assert row["predicted_key"] == row["scenario"] and row["cause_value_cited"]
    assert sum(r["known_cost_cny"] + r["unreconciled_reservations_cny"] for r in rows) <= 2


def test_posthoc_default_reviewed_replays_same_hints_as_paid_d():
    """A ranking-only check, never count this as additional paid observations."""
    standard = rank_cases(trial.QUESTION, trial.corpus(), now=trial.AS_OF)
    experimental = trial.selected("D")
    assert [(h["run_id"], h["note"]) for h in standard] == [
        (h["run_id"], h["note"]) for h in experimental
    ]
    assert all(h["adjustment"] == 0 for h in standard)
    assert any(h["adjustment"] != 0 for h in experimental)
    for row in json.loads(REPORT.read_text())["rows"]:
        if row["arm"] == "D":
            assert [h["run_id"] for h in standard] == row["hint_ids"]
