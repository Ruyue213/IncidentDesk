"""Release tests for time-isolated, synthetic memory ranking and its scoring contract."""

import json
from datetime import UTC

import pytest

from scripts import evaluate_memory as benchmark


def test_frozen_predictions_and_time_split():
    data = benchmark.load_data()
    benchmark.validate(data)
    assert len(data["queries"]) == 41
    assert benchmark.instant(data, 300).tzinfo == UTC
    assert len([q for q in data["queries"] if q[1] < data["split_hour"]]) == 9
    for hour, expected in ((14, False), (15, True)):
        assert ("cert" in benchmark.snapshot(data, hour)) == expected
    at_cutoff = benchmark.snapshot(data, 300)
    assert not {"late", "dead", "revoke", "other", "version"}.intersection(at_cutoff)
    assert "revoke" in benchmark.snapshot(data, 299)
    assert at_cutoff["recheck"]["invalid"]
    assert not benchmark.snapshot(data, 279)["recheck"]["invalid"]
    assert not {"gold", "pairs", "equivalent"} & at_cutoff["disk"].keys()


def test_journal_is_independent_of_judgements_and_future_votes():
    data = benchmark.load_data()
    for key in ("queries", "pairs", "equivalent"):
        del data[key]

    def current(hour):
        rows = benchmark.snapshot(data, hour).values()
        return {r["run_id"]: r for r in benchmark.governed(data, hour, rows)}

    assert current(275)["pool"]["state"] == "active"
    assert current(276)["pool"]["state"] == "merged"
    assert current(280)["cache_on"]["state"] == "active"
    assert current(300)["cache_on"]["state"] == "conflict"
    assert current(300)["tail_alt"]["harmful"] == 1
    assert current(300)["slowio"]["harmful"] == 0
    assert current(300)["cpu"]["helpful"] == 0
    assert current(380)["cpu"]["helpful"] == 0
    assert current(381)["cpu"]["helpful"] == 1


def test_drift_in_frozen_corpus_fails_closed(tmp_path, monkeypatch):
    for name in ("baseline.json", "cases.json", "actions.json"):
        (tmp_path / name).write_bytes((benchmark.DATA / name).read_bytes())
    monkeypatch.setattr(benchmark, "DATA", tmp_path)
    data = benchmark.load_data()
    (tmp_path / "actions.json").write_text("[]")
    with pytest.raises(ValueError, match="Frozen corpus"):
        benchmark.validate(data)
    (tmp_path / "baseline.json").write_text(json.dumps({"files": {}}))
    with pytest.raises(ValueError, match="Baseline changed"):
        benchmark.validate(data)


def test_legacy_sql_window_precedes_verification_and_deduplicates_exact_notes():
    old = {"note": "clock skew"}
    invalid = {"note": "clock skew", "invalid": True}
    assert benchmark.legacy_rank("clock", [invalid] * 100 + [old]) == []
    assert benchmark.legacy_rank("clock", [invalid] * 98 + [old, old]) == [old]


def test_graded_metric_contract_handles_duplicates_missing_slots_and_no_hint():
    gold = {"a": 2, "b": 1}
    scores = benchmark.quality(["a", "b"], gold, {})
    assert scores["recall@3"] == scores["ndcg@3"] == scores["mrr@3"] == 1
    assert scores["precision@3"] == pytest.approx(2 / 3)
    dup = benchmark.quality(["c", "a2", "a"], gold, {"a2": "a"})
    assert dup["recall@3"] == dup["mrr@3"] == 0.5
    assert dup["precision@3"] == pytest.approx(1 / 3)
    assert dup["ndcg@3"] < benchmark.quality(["a"], gold, {})["ndcg@3"]
    assert benchmark.quality(["b", "a"], gold, {})["ndcg@3"] < 1
    assert benchmark.quality([], gold, {})["ndcg@3"] == 0
    assert benchmark.quality([], {}, {}) == {"false_recall": False}
    assert benchmark.quality(["a"], {}, {}) == {"false_recall": True}


def test_real_ranking_preserves_visibility_and_legacy_recall_floor():
    result = benchmark.evaluate(1, stress=False)
    summary = result["summary"]["acceptance"]
    assert summary["A"]["returned"] == 0
    assert summary["A"]["stale_rate"] is None
    assert summary["B"]["answerable"] == 20
    assert summary["B"]["no_hint"] == 12
    assert summary["B"]["recall@3"] == pytest.approx(0.625)
    assert summary["B"]["false_recalls"] == 3
    for arm in ("C_reviewed", "D"):
        assert not any(summary[arm][k] for k in ("stale", "quarantined", "merged"))
    assert summary["C_reviewed"]["recall@3"] >= summary["B"]["recall@3"]
    assert summary["C_reviewed"]["false_recalls"] <= summary["B"]["false_recalls"]
    late = next(row for row in result["queries"]["acceptance"] if row["id"] == "t11")
    assert not late["B"]["ids"]
    assert "disk" in late["C_reviewed"]["ids"]
    cm = result["conflict_detection"]
    assert cm["tp"] + cm["fn"] == 2
    assert cm["fp"] + cm["tn"] == 8
    assert cm["f1"] == pytest.approx(2 * cm["tp"] / (2 * cm["tp"] + cm["fp"] + cm["fn"]), abs=1e-6)


def test_experiment_is_separate_and_uses_frozen_clock(monkeypatch):
    from incident_desk.agent import memory_rank

    seen = []

    def capture(question, rows, *, experimental, now):
        seen.append((experimental, now, {r["run_id"]: r for r in rows}))
        return []

    monkeypatch.setattr(memory_rank, "rank_cases", capture)
    data = benchmark.load_data()
    benchmark.measure(data, 301, "any query", 1)
    raw, reviewed, experiment = seen[::2]
    assert not raw[0] and not reviewed[0] and experiment[0]
    assert all(when == benchmark.instant(data, 301) for _, when, _ in seen)
    assert raw[2]["pool"]["state"] == "active"
    assert reviewed[2]["pool"]["state"] == "merged"
    assert reviewed[2]["tail"]["helpful"] == 0
    assert experiment[2]["tail"]["helpful"] == 1
