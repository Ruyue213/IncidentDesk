"""Project a run into redacted, read-only traces and measured workflow outcomes."""

import hashlib
import json
import math
from collections import defaultdict
from datetime import datetime

from incident_desk.evaluation.benchmark import ROUTES, STRATEGIES
from incident_desk.schemas import Reference, validate_references
from incident_desk.verification import latest_probe, probe_result

EVENT_LIMIT = 400
TRIAL_LIMIT = 100
EVENTS = {
    "run.queued",
    "run.state_changed",
    "run.cancel_requested",
    "tool.started",
    "tool.finished",
    "ticket.created",
    "action.started",
    "action.finished",
    "operation.decided",
    "operation.frozen",
    "report.validation_failed",
    "investigation.route",
    "investigation.review",
    "investigation.context",
    "investigation.stopped",
}
TOOLS = {
    "get_service_evidence",
    "inspect_project",
    "run_business_probe",
    "search_knowledge",
    "search_project",
    "get_metric_history",
    "read_project_file",
    "recall_snapshot",
    "propose_service_action",
    "create_ticket",
}
FAILURES = {
    "TimeoutError": "timeout",
    "BudgetExceeded": "budget",
    "RateLimitError": "rate_limit",
    "GraphRecursionError": "step_limit",
    "AuthenticationError": "model_connection",
    "APIConnectionError": "model_connection",
    "ValidationError": "validation",
    "StructuredOutputValidationError": "validation",
    "InvalidModelOutput": "validation",
    "Conflict": "conflict",
}


def allowed(value, choices):
    return value if isinstance(value, str) and value in choices else None


def _number(value):
    return value if type(value) in {float, int} and 0 <= value <= 1e12 else None


def _event(row, start):
    # Neither caller-controlled labels nor event keys, tool arguments, exception
    # text, outcome reasons, quotes or generated content are safe trace fields.
    event = {"kind": allowed(row["kind"], EVENTS) or "other"}
    stamp = datetime.fromisoformat(row["created_at"])
    event["elapsed_ms"] = round(max(0, (stamp - start).total_seconds() * 1000))
    payload = row["payload"]
    if event["kind"] in {"tool.started", "tool.finished"}:
        event["tool"] = allowed(payload.get("tool"), TOOLS)
        if event["kind"] == "tool.finished":
            event["status"] = allowed(
                payload.get("status"),
                {
                    "success",
                    "error",
                    "unavailable",
                    "ok",
                    "partial",
                    "complete",
                    "refused",
                    "degraded",
                },
            )
            event["duration_ms"] = _number(payload.get("duration_ms"))
    elif event["kind"] == "run.state_changed":
        event["status"] = allowed(
            payload.get("status"),
            {"WAITING_APPROVAL", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"},
        )
    elif event["kind"] == "action.finished":
        event["status"] = allowed(payload.get("status"), {"SUCCEEDED", "FAILED", "UNKNOWN"})
    elif event["kind"] == "operation.decided":
        event["status"] = allowed(payload.get("decision"), {"approve", "reject"})
    elif event["kind"] == "investigation.route":
        event["status"] = allowed(payload.get("route"), ROUTES)
    elif event["kind"] == "investigation.stopped":
        event["status"] = allowed(
            payload.get("reason"),
            {
                "budget",
                "repeated_tool",
                "evidence_budget",
                "fixed_collection",
                "scoped_checks_passed",
                "additional_sources",
                "target_stopped",
            },
        )
    elif event["kind"] == "investigation.context":
        for field in ("before_bytes", "after_bytes", "memories"):
            event[field] = _number(payload.get(field))
    elif event["kind"] == "investigation.review":
        event["count"] = _number(payload.get("count"))
        event["flagged"] = _number(payload.get("flagged"))
    return event


def _latest_business_result(probes):
    latest = latest_probe(probes)
    return probe_result(latest) if latest else None


def _proof(report, evidence):
    refs = report.get("supporting_evidence", []) + report.get("contradicting_evidence", [])
    verified = 0
    for ref in refs:
        try:
            validate_references([Reference.model_validate(ref)], evidence)
        except ValueError:
            continue
        verified += 1
    probes = [
        item
        for item in evidence.values()
        if item.get("source") == "business_probe"
        and (item.get("provenance") or {}).get("purpose") == "operator_outcome_verification"
    ]
    return {
        "references": len(refs),
        "matched": verified,
        "checks": len(probes),
        "business_ok": _latest_business_result(probes),
    }


def _issues(run, trace, proof, outcome):
    issues = []
    if run["status"] == "FAILED":
        error = run.get("error") or {}
        code = error.get("type") if isinstance(error, dict) else None
        issues.append(FAILURES.get(code, "workflow") if isinstance(code, str) else "workflow")
    statuses = {e.get("status") for e in trace if e["kind"] == "tool.finished"}
    if statuses & {"error", "refused"}:
        issues.append("tool")
    if statuses & {"unavailable", "degraded"}:
        issues.append("collection")
    if run.get("report_repairs"):
        issues.append("repair")
    if proof["matched"] != proof["references"]:
        issues.append("citation")
    if any(e.get("flagged") for e in trace):
        issues.append("claim")
    if run["usage"]["unknown_usage_calls"]:
        issues.append("unsettled")
    if run.get("ticket_id") or run.get("action_receipt"):
        if (run.get("operation") or {}).get("decision") != "approve":
            issues.append("missing_approval")
    receipt = run.get("action_receipt") or {}
    if receipt.get("status") in {"FAILED", "UNKNOWN"}:
        issues.append("effect")
    if proof["business_ok"] is False:
        issues.append("probe")
    elif proof["checks"] and proof["business_ok"] is None:
        issues.append("unavailable")
    if outcome and outcome["diagnosis"] == "rejected":
        issues.append("rejected")
    if outcome and outcome["recovery"] == "verified" and proof["business_ok"] is False:
        issues.append("stale_assessment")
    if outcome and outcome["recovery"] == "failed" and proof["business_ok"] is True:
        issues.append("recheck_assessment")
    return issues


async def _history(connection, run):
    # Outcomes and ledger tables are optional. In particular OutcomeStore.latest()
    # would initialize a missing table, so do not instantiate either store here.
    tables = set(
        (
            await connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'")
        ).scalars()
    )
    request = run["request"]
    rows = (
        (
            await connection.exec_driver_sql(
                """SELECT id, status, active_seconds, tool_calls,
                  json_extract(request_json,'$.strategy') AS strategy,
                  json_extract(request_json,'$.model_profile_version') AS profile,
                  json_extract(request_json,'$.retrieval_mode') AS retrieval,
                  json_extract(request_json,'$.retrieval_config') AS config,
                  json_extract(request_json,'$.knowledge_generation') AS generation,
                  json_extract(request_json,'$.skill_id') AS skill,
                  CASE WHEN json_extract(request_json,'$.memory_experimental')=1 THEN 2
                       ELSE json_extract(request_json,'$.use_memory') END AS memories,
                  json_extract(request_json,'$.action_scope') AS permissions
           FROM runs WHERE json_extract(request_json,'$.service_id') = ?
            AND coalesce(json_extract(request_json,'$.mode'),'fixture') = ?
            AND json_extract(request_json,'$.project_version') IS ?
            AND status IN ('SUCCEEDED','FAILED','CANCELLED')
           ORDER BY created_at DESC, id DESC LIMIT ?""",
                (
                    request["service_id"],
                    request.get("mode", "fixture"),
                    request.get("project_version"),
                    TRIAL_LIMIT,
                ),
            )
        )
        .mappings()
        .all()
    )
    ids = tuple({row["id"] for row in rows} | {run["id"]})
    slots = ",".join("?" for _ in ids)
    outcomes = {}
    if "outcomes" in tables:
        labels = (
            await connection.exec_driver_sql(
                f"""SELECT run_id, revision,
                  json_extract(payload_json,'$.diagnosis_assessment') AS diagnosis,
                  json_extract(payload_json,'$.recovery_assessment') AS recovery
                FROM outcomes o WHERE run_id IN ({slots}) AND revision=(
                  SELECT max(revision) FROM outcomes WHERE run_id=o.run_id)""",
                ids,
            )
        ).mappings()
        for row in labels:
            outcomes[row["run_id"]] = {
                "diagnosis": allowed(row["diagnosis"], {"confirmed", "rejected", "inconclusive"}),
                "recovery": allowed(row["recovery"], {"verified", "failed", "not_attempted"}),
                "revision": row["revision"],
            }
    costs = {}
    if "model_calls" in tables:
        billing = (
            await connection.exec_driver_sql(
                f"""SELECT run_id, sum(known_cost_cny) AS cost, count(*) AS calls,
                     sum(input_tokens + output_tokens) AS tokens,
                     CASE WHEN min(scope='reliability-fake') THEN 'scripted'
                          WHEN min(scope='runtime') THEN 'runtime'
                          ELSE 'other' END AS execution,
                     count(*) - count(known_cost_cny) AS unsettled
                FROM model_calls WHERE run_id IN ({slots}) GROUP BY run_id""",
                ids,
            )
        ).mappings()
        costs = {row["run_id"]: row for row in billing}
    return outcomes.get(run["id"]), _summarize(rows, outcomes, costs)


def _summarize(rows, outcomes, costs):
    groups = defaultdict(list)
    for row in rows:
        setup = [row[key] for key in ("generation", "config", "skill", "memories", "permissions")]
        signature = hashlib.sha256(json.dumps(setup).encode()).hexdigest()[:10]
        strategy = allowed(row["strategy"], STRATEGIES) or "legacy"
        retrieval = allowed(row["retrieval"], {"hybrid", "lexical", "dense"})
        execution = costs.get(row["id"], {}).get("execution", "unrecorded")
        groups[strategy, _number(row["profile"]), retrieval, signature, execution].append(row)

    result = []
    for (strategy, profile, retrieval, signature, execution), group in groups.items():
        labels = [outcomes[r["id"]] for r in group if r["id"] in outcomes]
        succeeded = sum(r["status"] == "SUCCEEDED" for r in group)
        elapsed = sorted(r["active_seconds"] for r in group)
        cost = sum(costs.get(r["id"], {}).get("cost") or 0 for r in group)
        unknown = sum(costs.get(r["id"], {}).get("unsettled", 0) for r in group)
        result.append(
            {
                "strategy": strategy,
                "execution": execution,
                "profile": profile,
                "retrieval": retrieval,
                "config": signature,
                "trials": len(group),
                "succeeded": succeeded,
                "annotated": len(labels),
                "confirmed": sum(a["diagnosis"] == "confirmed" for a in labels),
                "attempted": sum(a["recovery"] in {"verified", "failed"} for a in labels),
                "verified": sum(a["recovery"] == "verified" for a in labels),
                "tool_calls": sum(r["tool_calls"] for r in group),
                "model_calls": sum(costs.get(r["id"], {}).get("calls", 0) for r in group),
                "known_tokens": sum(costs.get(r["id"], {}).get("tokens") or 0 for r in group),
                "active_p50_s": elapsed[math.ceil(len(group) * 0.5) - 1],
                "active_p95_s": elapsed[math.ceil(len(group) * 0.95) - 1],
                "unknown_usage_calls": unknown,
                "cost_per_success_cny": cost / succeeded
                if succeeded and not unknown and execution != "unrecorded"
                else None,
            }
        )
    return result


async def review(repo, run_id):
    run = await repo.get_run(run_id)
    evidence = {item["id"]: item for item in await repo.list_evidence(run_id)}
    proof = _proof(run.get("diagnosis") or {}, evidence)
    raw = []
    while len(raw) < EVENT_LIMIT + 1:
        limit = min(200, EVENT_LIMIT + 1 - len(raw))
        batch = await repo.events(run_id, raw[-1]["event_id"] if raw else 0, limit)
        raw.extend(batch)
        if len(batch) < limit:
            break
    started = datetime.fromisoformat(run["created_at"])
    trace = [_event(e, started) for e in raw[:EVENT_LIMIT]]
    async with repo.engine.connect() as connection:
        await connection.exec_driver_sql("BEGIN")
        outcome, groups = await _history(connection, run)
    return {
        "schema": "evaluation-review-v1",
        "revision": run["revision"],
        "trace": trace,
        "truncated": len(raw) > EVENT_LIMIT,
        "evidence": proof,
        "operator": outcome,
        "independent_verification": False,
        "findings": _issues(run, trace, proof, outcome),
        "groups": groups,
        "trial_limit": TRIAL_LIMIT,
    }
