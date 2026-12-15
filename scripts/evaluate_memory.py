"""Offline, synthetic, chronological case-memory ranking benchmark. No model calls."""

import argparse
import hashlib
import json
import math
import platform
import re
import statistics
import time
from datetime import datetime, timedelta
from pathlib import Path

ARMS = ("A", "B", "C", "C_reviewed", "D")
BASELINE_SHA = "336ffafb0760e401be2f8f8938733b874d33e7a99611d549c74a2d1feae9df2e"
ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "evals/memory-v1"
BASE_SHA = "630cd4716ed0cfc92591c0fc22b322b36cac86d45e3e8ab8434e9be4f63b2386"


def _legacy_terms(text):
    words = set(re.findall(r"[a-z0-9_]{2,}", text.casefold()))
    for phrase in re.findall(r"[\u4e00-\u9fff]+", text):
        words.update(phrase[i : i + 2] for i in range(len(phrase) - 1))
    return words


def legacy_rank(question, rows):
    """Frozen lexical branch of v0.5.0b1. Input in descending creation order.

    The SQL project/expiry predicate already ran. Outcome checks run after LIMIT 100.
    Simulate a stable point-in-time snapshot (no races during the ranking call).
    """
    terms = _legacy_terms(question)
    matches = []
    for row in rows[:100]:
        if row.get("invalid"):
            continue
        other = _legacy_terms(row["note"])
        score = len(terms & other) / max(1, len(terms | other))
        if score >= 0.08:
            matches.append((score, row))
    selected = []
    seen = set()
    for _, row in sorted(matches, key=lambda pair: pair[0], reverse=True):
        if row["note"] in seen:
            continue
        selected.append(row)
        seen.add(row["note"])
        if len(selected) == 3:
            break
    return selected


def load_data():
    data = json.loads((DATA / "cases.json").read_text())
    data["actions"] = json.loads((DATA / "actions.json").read_text())
    bg = data["background"]
    for index in range(bg["count"]):
        data["cases"].append(
            {
                "id": f"background-{index}",
                "hour": bg["start_hour"] + index,
                "symptom": bg["template"].format(index=index),
                "scope": "warehouse",
                "cause": "scheduler pressure",
                "check": "review jobs",
            }
        )
    return data


def instant(data, hour):
    return datetime.fromisoformat(data["clock"]) + timedelta(hours=hour)


def snapshot(data, hour):
    """As-of replay of journal events. No access to qrels, pair labels, or future actions."""
    rows = {}
    for case in sorted(data["cases"], key=lambda c: c["hour"], reverse=True):
        if case["hour"] >= hour:
            continue
        if min(case.get("revoked", math.inf), case.get("expires", math.inf)) <= hour:
            continue
        if any(case.get(k, data[k]) != data[k] for k in ("project", "version")):
            continue
        fields = {
            "symptoms": case["symptom"],
            "cause": case["cause"],
            "scope": case["scope"],
            "verification": case["check"],
            "signals": "",
            "counter_evidence": "",
            "resolution": "",
        }
        rows[case["id"]] = {
            "run_id": case["id"],
            "note": " ".join(x for x in fields.values() if x),
            "fields": fields,
            "created_at": instant(data, case["hour"]).isoformat(),
            "invalid": case.get("invalidated", math.inf) <= hour,
            "state": "active",
            "helpful": 0,
            "harmful": 0,
        }
    return rows


def governed(data, hour, rows):
    index = {r["run_id"]: r.copy() for r in rows}
    for event in data["actions"]:
        if event["hour"] >= hour:
            continue
        for key in event["members"]:
            if key in index and key != event.get("keep"):
                index[key]["state"] = "merged" if event["action"] == "merge" else "conflict"
    for event in data["feedback"]:
        if event["hour"] < hour and event["id"] in index and event["vote"] != "irrelevant":
            field = "helpful" if event["vote"] == "helpful" else "harmful"
            index[event["id"]][field] += 1
    return list(index.values())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validate(data):
    frozen = DATA / "baseline.json"
    if digest(frozen) != BASELINE_SHA:
        raise ValueError("Baseline changed. Create a new benchmark version.")
    manifest = json.loads(frozen.read_text())
    for filename, expected in manifest["files"].items():
        if digest(DATA / filename) != expected:
            raise ValueError("Frozen corpus changed")
    if manifest["legacy_source_sha256"] != BASE_SHA:
        raise ValueError("Legacy source identity changed")
    codes = [row["id"] for row in data["cases"]]
    if len(codes) != len(set(codes)):
        raise ValueError("Case identifiers must be unique")
    for key, hour, question, labels in data["queries"]:
        rows = snapshot(data, hour)
        if not all(k in rows and not rows[k]["invalid"] and v in (1, 2) for k, v in labels.items()):
            raise ValueError(f"Invalid relevance judgement in {key}")
        predicted = [row["run_id"] for row in legacy_rank(question, list(rows.values()))]
        if predicted != manifest["predictions"][key]:
            raise ValueError(f"Legacy lexical ranking changed in {key}")
    return manifest["files"]


def dcg(grades):
    return sum((2**grade - 1) / math.log2(i + 2) for i, grade in enumerate(grades))


def quality(predictions, gold, aliases):
    """A duplicate occupies a slot but earns no additional relevance credit."""
    gains = []
    seen = set()
    for key in predictions[:3]:
        canonical = aliases.get(key, key)
        gains.append(0 if canonical in seen else gold.get(canonical, 0))
        seen.add(canonical)
    relevant = sum(g > 0 for g in gains)
    if not gold:
        return {"false_recall": bool(predictions)}
    return {
        "recall@3": relevant / len(gold),
        "precision@3": relevant / 3,
        "mrr@3": next((1 / (i + 1) for i, g in enumerate(gains) if g), 0),
        "ndcg@3": dcg(gains) / dcg(sorted(gold.values(), reverse=True)[:3]),
    }


def distribution(values):
    values = sorted(values)
    return {f"p{q}": round(values[math.ceil(len(values) * q / 100) - 1], 4) for q in (50, 95)}


def summarize(rows, arm):
    positives = [r[arm] for r in rows if r["gold"]]
    negatives = [r[arm] for r in rows if not r["gold"]]
    false_recalls = sum(r["false_recall"] for r in negatives)
    result = {
        "answerable": len(positives),
        "no_hint": len(negatives),
        **{
            key: round(statistics.mean(r[key] for r in positives), 6)
            for key in ("recall@3", "precision@3", "mrr@3", "ndcg@3")
        },
        "false_recalls": false_recalls,
        "false_recall_rate": round(false_recalls / len(negatives), 6),
    }
    hints = sum(len(r[arm]["ids"]) for r in rows)
    stale = sum(r[arm]["stale"] for r in rows)
    return {
        **result,
        "returned": hints,
        "stale": stale,
        "stale_rate": round(stale / hints, 6) if hints else None,
        "quarantined": sum(r[arm]["quarantined"] for r in rows),
        "merged": sum(r[arm]["merged"] for r in rows),
        "latency_ms": distribution([r[arm]["ms"] for r in rows]),
    }


def trial(rows, question, now, arm):
    if arm == "A":
        return []
    if arm == "B":
        return legacy_rank(question, rows)
    if arm not in ARMS:
        raise ValueError("Unknown trial arm")
    from incident_desk.agent.memory_rank import rank_cases

    return rank_cases(question, rows, experimental=arm == "D", now=now)


def measure(data, hour, question, repeats):
    cases = list(snapshot(data, hour).values())
    active = [r for r in cases if not r["invalid"]]
    current_ids = {r["run_id"] for r in active}
    reviewed = governed(data, hour, active)
    restricted = {r["run_id"] for r in reviewed if r["state"] == "conflict"}
    merged = {r["run_id"] for r in reviewed if r["state"] == "merged"}
    reviewed_only = [dict(r, helpful=0, harmful=0) for r in reviewed]
    inputs = {"A": [], "B": cases, "C": active, "C_reviewed": reviewed_only, "D": reviewed}
    now = instant(data, hour)
    results = {}
    for arm, rows in inputs.items():

        def run_once(rows=rows, arm=arm):
            return [r["run_id"] for r in trial(rows, question, now, arm)]

        expected = run_once()
        if len(expected) > 3 or len(set(expected)) != len(expected):
            raise ValueError("Invalid top-3 output")
        times = []
        for _ in range(repeats):
            start = time.perf_counter_ns()
            actual = run_once()
            times.append((time.perf_counter_ns() - start) / 1e6)
            if actual != expected:
                raise ValueError("Ranking changed across identical calls")
        results[arm] = {
            "ids": expected,
            "stale": len(set(expected) - current_ids),
            "quarantined": len(set(expected) & restricted),
            "merged": len(set(expected) & merged),
            "ms": round(statistics.median(times), 5),
        }
    return results


def conflicts(data):
    from incident_desk.agent.memory_rank import suggest_relation

    # Evaluate the actual suggestion engine *before* any human quarantine decisions.
    rows = snapshot(data, data["split_hour"])
    pairs = []
    tp = fp = fn = tn = 0
    for left, right, label in data["pairs"]:
        suggestion = suggest_relation(rows[left], rows[right])
        predicted = suggestion == "conflict"
        tp += int(label and predicted)
        fp += int(not label and predicted)
        fn += int(label and not predicted)
        tn += int(not label and not predicted)
        pairs.append({"left": left, "right": right, "gold": label, "suggested": suggestion})
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "f1": round((2 * tp) / (2 * tp + fp + fn), 6),
        "pairs": pairs,
    }


def load_test(data, repeats):
    """Keep history age fixed while increasing unrelated eligible volume."""
    result = {}
    target = next(t for t in data["queries"] if t[0] == "t11")
    for n in (100, 1000, 5000):
        extra = [
            {
                "id": f"pressure-{i}",
                "hour": 120 + i / n,
                "symptom": f"incremental refresh bucket {i}",
                "scope": "index",
                "cause": "throttled",
                "check": "check capacity",
            }
            for i in range(n - 1)
        ]
        corpus = {**data, "cases": [next(r for r in data["cases"] if r["id"] == "disk"), *extra]}
        result[str(n)] = measure(corpus, target[1], target[2], repeats)
    return result


def evaluate(repeats=5, *, stress=True):
    from incident_desk.agent import memory_rank

    data = load_data()
    hashes = validate(data)
    aliases = {key: group[0] for group in data["equivalent"] for key in group}
    splits = {"development": [], "acceptance": []}
    for key, hour, question, gold in data["queries"]:
        scores = measure(data, hour, question, repeats)
        for row in scores.values():
            row.update(quality(row["ids"], gold, aliases))
        split = "development" if hour < data["split_hour"] else "acceptance"
        splits[split].append(
            {"id": key, "hour": hour, "question": question, "gold": gold, **scores}
        )
    return {
        "schema": "memory-ranking-v1",
        "scope": "synthetic_lexical_snapshot_no_model",
        "runtime": {
            "os": platform.system(),
            "arch": platform.machine(),
            "python": platform.python_version(),
        },
        "sha256": {
            **hashes,
            "baseline.json": BASELINE_SHA,
            "legacy_source": BASE_SHA,
            "memory_rank.py": digest(Path(memory_rank.__file__)),
            "evaluate_memory.py": digest(Path(__file__)),
        },
        "repeats": repeats,
        "summary": {
            name: {arm: summarize(rows, arm) for arm in ARMS} for name, rows in splits.items()
        },
        "conflict_detection": conflicts(data),
        "queries": splits,
        "scale": load_test(data, repeats) if stress else {},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="New JSON file. Existing files are protected.")
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if not 1 <= args.repeats <= 100:
        parser.error("repeats must be between 1 and 100")
    report = evaluate(args.repeats)
    if args.output:
        with args.output.open("x", encoding="utf-8") as out:
            json.dump(report, out, ensure_ascii=False, indent=2)
            out.write("\n")
    print(json.dumps(report["summary"], indent=2))
    print("Conflict F1", report["conflict_detection"]["f1"])
    if any(stats["stale"] for split in report["summary"].values() for stats in split.values()):
        raise SystemExit("Unexpected stale case in ranking")
    if any(
        (split[a]["quarantined"] or split[a]["merged"])
        for split in report["summary"].values()
        for a in ("C_reviewed", "D")
    ):
        raise SystemExit("Ineligible reviewed memory in ranking")


if __name__ == "__main__":
    main()
