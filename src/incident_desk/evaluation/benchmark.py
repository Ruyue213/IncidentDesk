"""Deterministic policy comparisons. This module never opens a user DB or a model."""

import hashlib
import json
from collections import Counter
from pathlib import Path

from incident_desk.agent import investigation
from incident_desk.runtime_paths import RESOURCE_ROOT

DATASET = RESOURCE_ROOT / "evals/policy-v1/cases.json"
DIGEST = "63188d0ec5653dedb63b6ae390108fd9f487651614ebc4228e9a451d6123da2c"
STRATEGIES = ("fixed", "agent", "adaptive")
ROUTES = ("fast", "investigate", "insufficient")
REPEATS = 3


def _route(case, strategy):
    try:
        result = investigation.route_decision(dict(case["signals"]), strategy=strategy)
        actual = result["route"]
        if actual not in ROUTES or not isinstance(result["next_checks"], list):
            raise ValueError("Unexpected routing output")
        # Planned next checks describe intent; these are not executed tool calls.
        planned = len(result["next_checks"])
        reason = result["reason"]
    except Exception:
        # Retain the denominator on evaluator errors. Never print exception text.
        return {"actual": "error", "reason": "路由器执行异常", "planned": None, "passed": False}
    return {
        "actual": actual,
        "reason": reason,
        "planned": planned,
        "passed": actual == case["expected"],
    }


def _claim(case):
    try:
        findings = investigation.check_claim(case["text"], list(case["quotes"]))
        if not isinstance(findings, list):
            raise ValueError("Unexpected claim check output")
        flagged = bool(findings)
    except Exception:
        flagged = None
    return {**case, "flagged": flagged, "passed": flagged is case["expected_flag"]}


def _score(rows, strategy):
    calls = [row["trials"][strategy] for row in rows]
    counts = Counter(item["actual"] for item in calls)
    return {
        "strategy": strategy,
        "total": len(rows),
        "correct": sum(item["passed"] for item in calls),
        "errors": counts["error"],
        "routes": {route: counts[route] for route in ROUTES},
        "premature_fast": sum(
            row["expected"] != "fast" and row["trials"][strategy]["actual"] == "fast"
            for row in rows
        ),
        "planned_checks": sum(item["planned"] or 0 for item in calls),
    }


def _repeat(grader, *args):
    attempts = [grader(*args) for _ in range(REPEATS)]
    first = attempts[0]
    consistent = all(item == first for item in attempts)
    return {
        **first,
        "consistent": consistent,
        "passed": first["passed"] and consistent,
        "attempts": attempts,
    }


def benchmark():
    raw = DATASET.read_bytes()
    if hashlib.sha256(raw).hexdigest() != DIGEST:
        raise ValueError("Frozen policy data has changed")
    suite = json.loads(raw)
    rows = [
        {**case, "trials": {s: _repeat(_route, case, s) for s in STRATEGIES}}
        for case in suite["routes"]
    ]
    claims = [_repeat(_claim, case) for case in suite["claims"]]
    scores = [_score(rows, s) for s in STRATEGIES]
    misses = [c["id"] for c in rows if not c["trials"]["adaptive"]["passed"]]
    misses.extend(c["id"] for c in claims if not c["passed"])
    # Comparator errors invalidate the run, but fixed and agent are intentionally
    # constant controls and are not expected to match all adaptive labels.
    controls_ok = all(
        row["trials"][strategy]["actual"] == expected and row["trials"][strategy]["consistent"]
        for row in rows
        for strategy, expected in (("fixed", "fast"), ("agent", "investigate"))
    )
    results = [result for item in rows for result in item["trials"].values()] + claims
    return {
        "schema": "policy-comparison-v1",
        "scope": "synthetic_policy_only",
        "dataset": suite["version"],
        "dataset_sha256": DIGEST,
        "repeatability": {
            "repeats": REPEATS,
            "consistent": sum(item["consistent"] for item in results),
            "comparisons": len(results),
        },
        "code_sha256": hashlib.sha256(Path(investigation.__file__).read_bytes()).hexdigest(),
        "summaries": scores,
        "routes": rows,
        "claims": claims,
        "claim_score": {
            "correct": sum(c["passed"] for c in claims),
            "total": len(claims),
            "false_positives": sum(not c["expected_flag"] and c["flagged"] is True for c in claims),
            "false_negatives": sum(c["expected_flag"] and c["flagged"] is False for c in claims),
            "errors": sum(c["flagged"] is None for c in claims),
        },
        "gate": {
            "passed": not misses and controls_ok,
            "failed_ids": misses,
            "controls_ok": controls_ok,
        },
    }


def compare(previous, current):
    """Require the same fixtures and match by ID. Keep every regression visible."""
    for key in ("schema", "scope", "dataset_sha256"):
        if previous.get(key) != current[key]:
            raise ValueError(f"Different or missing {key}")

    def cases(report):
        entries = [(row["id"], row["trials"]["adaptive"]["passed"]) for row in report["routes"]] + [
            (row["id"], row["passed"]) for row in report["claims"]
        ]
        if len(entries) != len(dict(entries)) or any(type(ok) is not bool for _, ok in entries):
            raise ValueError("Malformed benchmark rows")
        return dict(entries)

    baseline, latest = cases(previous), cases(current)
    if baseline.keys() != latest.keys():
        raise ValueError("The two reports must cover the same case IDs")
    return {
        "baseline_code_sha256": previous["code_sha256"],
        "regressions": [key for key, ok in latest.items() if baseline[key] and not ok],
        "fixes": [key for key, ok in latest.items() if not baseline[key] and ok],
    }


def review_sheet(report):
    """Distribute this unlabelled view before revealing the outputs or rules."""
    return {
        "dataset_sha256": report["dataset_sha256"],
        "cases": [
            *[{k: row[k] for k in ("id", "title", "signals")} for row in report["routes"]],
            *[{k: row[k] for k in ("id", "text", "quotes")} for row in report["claims"]],
        ],
        "labels": {row["id"]: None for row in report["routes"] + report["claims"]},
    }


def compare_labels(report, sheet):
    """An optional external reviewer can challenge developer-authored labels."""
    expected = review_sheet(report)
    labels = sheet["labels"]
    if (
        sheet["dataset_sha256"] != expected["dataset_sha256"]
        or sheet["cases"] != expected["cases"]
        or labels.keys() != expected["labels"].keys()
        or any(labels[row["id"]] not in ROUTES for row in report["routes"])
        or any(type(labels[row["id"]]) is not bool for row in report["claims"])
    ):
        raise ValueError("Reviewer must label every unchanged case")
    disagreements = [
        row["id"]
        for row in report["routes"] + report["claims"]
        if labels[row["id"]] != row.get("expected", row.get("expected_flag"))
    ]
    return {
        "source": "external_labels_unverified",
        "policy_disagreements": disagreements,
        "route_matches": {
            s: sum(row["trials"][s]["actual"] == labels[row["id"]] for row in report["routes"])
            for s in STRATEGIES
        },
        "claim_matches": sum(row["flagged"] == labels[row["id"]] for row in report["claims"]),
    }
