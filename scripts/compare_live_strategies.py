"""Opt-in, paid paired smoke test. Only a fresh synthetic RouteLab target is visible."""

import argparse
import asyncio
import hashlib
import json
import math
import re
import sqlite3
import tempfile
import uuid
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from incident_desk.agent.budget import BudgetExceeded, CallLedger
from incident_desk.agent.interview_model import CONFIG_FILE, FAULTY_CONFIG, FIXED_CONFIG, PROJECT_ID
from incident_desk.agent.investigation import review_claims
from incident_desk.interview import prepare_project, route_service
from incident_desk.knowledge.project_store import ProjectKnowledgeStore
from incident_desk.model_config import ModelConfigStore
from incident_desk.projects import ProjectStore
from incident_desk.schemas import Diagnosis, RunInput
from incident_desk.settings import load_settings
from incident_desk.storage import Repository
from incident_desk.worker.runtime import Worker

QUESTION = (
    "请只读核实当前同一节点到自身的距离查询是否符合业务约定，区分健康响应与业务结果。"
    "在摘要里明确写出“业务通过”或“业务异常”，引用探针返回的原文。"
    "若业务异常，请排查配置与手册，指出证据和待证伪的解释。"
)


SCOPE = "strategy-trial"
# Exclude any future local-only fields (prompts, outputs, etc.) from imports.
CALL_FIELDS = (
    "id",
    "run_id",
    "scope",
    "started_at",
    "finished_at",
    "status",
    "requested_model",
    "returned_model",
    "request_sha256",
    "input_bytes",
    "reserved_cny",
    "known_cost_cny",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "duration_seconds",
    "error_type",
    "model_profile_version",
    "pricing_json",
)


def _prefix(trial_id):
    if not re.fullmatch("[a-f0-9]{32}", trial_id):
        raise ValueError("Expected a strategy trial directory ID")
    return f"{SCOPE}:{trial_id}:"


def _calls(ledger, trial_id):
    prefix = _prefix(trial_id)
    root = ledger.path.parent / "strategy-trials"
    path = root / trial_id / "app.db"
    if root.is_symlink() or path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError("Expected a private trial database")
    uri = path.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as source:
        source.row_factory = sqlite3.Row
        for row in source.execute(f"SELECT {','.join(CALL_FIELDS)} FROM model_calls"):
            charge, reserved = row["known_cost_cny"], row["reserved_cny"]
            if not (math.isfinite(reserved) and reserved > 0) or (
                charge is not None and not (math.isfinite(charge) and charge >= 0)
            ):
                raise ValueError("Invalid trial accounting. Retaining the reservation.")
            yield dict(row) | {
                "id": prefix + "call:" + row["id"],
                "run_id": prefix + row["run_id"],
                "scope": SCOPE,
            }


def reserve_trial(ledger: CallLedger, trial_id: str) -> float:
    """Take the same SQLite write lock as runtime reservations before computing headroom."""
    prefix = _prefix(trial_id)
    with ledger.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        root = ledger.path.parent / "strategy-trials"
        if root.is_symlink():
            raise ValueError("Trial home cannot be a symbolic link")
        if (root / trial_id).exists() or db.execute(
            "SELECT 1 FROM model_calls WHERE id GLOB ?", (prefix + "*",)
        ).fetchone():
            raise ValueError("Trial ID already used")
        # Never implicitly settle another process's active or crashed trial. Require explicit
        # one-time backfill of any paid workspaces created before shared reservations.
        for path in root.glob("*/app.db"):
            old_id = path.parent.name
            if not db.execute(
                "SELECT 1 FROM model_calls WHERE id GLOB ? LIMIT 1", (_prefix(old_id) + "*",)
            ).fetchone() and any(_calls(ledger, old_id)):
                raise BudgetExceeded("Import previous completed trials before new paid work")
        used = db.execute(
            "SELECT COALESCE(SUM(COALESCE(known_cost_cny,reserved_cny)),0) FROM model_calls"
        ).fetchone()[0]
        cap = min(2.0, ledger.settings.project_budget_cny - used)
        if cap < 1:
            raise BudgetExceeded("Insufficient headroom after project and trial reservations")
        db.execute(
            """INSERT INTO model_calls
            (id,run_id,scope,started_at,status,requested_model,request_sha256,input_bytes,reserved_cny)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                prefix + "hold",
                prefix + "hold",
                SCOPE,
                datetime.now(UTC).isoformat(),
                "IN_FLIGHT",
                ledger.settings.model,
                hashlib.sha256(prefix.encode()).hexdigest(),
                0,
                cap,
            ),
        )
    return cap


def _copy_calls(db, ledger, trial_id):
    count = 0
    fields = ",".join(CALL_FIELDS)
    placeholders = ",".join(":" + name for name in CALL_FIELDS)
    for row in _calls(ledger, trial_id):
        inserted = db.execute(
            f"INSERT INTO model_calls ({fields}) VALUES ({placeholders}) "
            "ON CONFLICT(id) DO NOTHING",
            row,
        )
        if not inserted.rowcount:
            prior = db.execute(f"SELECT {fields} FROM model_calls WHERE id=?", (row["id"],))
            if dict(prior.fetchone()) != row:
                raise ValueError("Imported trial call changed")
        count += inserted.rowcount
    return count


def settle_trial(ledger: CallLedger, trial_id: str) -> int:
    """Replace one hold with the closed workspace's calls, atomically or not at all."""
    with ledger.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        hold = db.execute(
            "DELETE FROM model_calls WHERE id=? AND scope=? AND status='IN_FLIGHT'",
            (_prefix(trial_id) + "hold", SCOPE),
        )
        if not hold.rowcount:
            raise ValueError("No active reservation for this trial")
        return _copy_calls(db, ledger, trial_id)


def import_completed_trials(ledger: CallLedger, trial_ids: list[str]) -> int:
    """Backfill named, stopped pre-reservation trials together. Repeating it inserts zero rows."""
    with ledger.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        count = 0
        for trial_id in dict.fromkeys(trial_ids):
            if db.execute(
                "SELECT 1 FROM model_calls WHERE id=?", (_prefix(trial_id) + "hold",)
            ).fetchone():
                raise ValueError("A trial reservation is still active")
            count += _copy_calls(db, ledger, trial_id)
        return count


def _observed(quote, fault, content):
    # Check the cited value against its source too. A quote may end halfway through "10".
    text = "".join(quote.split())
    source = "".join(content.split())
    label = str(not fault).lower()
    for token in (f'"business_ok":{label}', f'"distance":{int(fault)}'):
        pattern = re.escape(token) + r"(?=$|[,}\]])"
        if re.search(pattern, text) and re.search(pattern, source):
            return True
    return False


def opening_label(summary):
    """A format check only. A later negation can contain the opposite label."""
    match = re.match(r"^\s*(业务异常|业务通过)(?:[\s：:，,。.!！；;]|$)", summary)
    return match.group(1) if match else None


async def measure(repo, settings, project, mode, fault):
    end = datetime.now(UTC)
    request = RunInput(
        service_id=project.id,
        mode="live",
        question=QUESTION,
        start=end - timedelta(minutes=5),
        end=end,
        project_version=project.version,
        cloud_policy=project.cloud_policy,
        knowledge_generation=ProjectKnowledgeStore(settings.local_dir).active_generation(
            project.id, project.version
        ),
        retrieval_mode=project.retrieval_mode,
        retrieval_config=project.retrieval_config,
        strategy=mode,
        action_scope="read_only",
    )
    run, _ = await repo.create_run(request.model_dump(mode="json"), uuid.uuid4().hex)
    await Worker(settings).run(once=True)
    run = await repo.get_run(run["id"])
    items = {item["id"]: item for item in await repo.list_evidence(run["id"])}
    report = Diagnosis.model_validate(run["diagnosis"]) if run["diagnosis"] else None
    claims = review_claims(report, items) if report else None
    refs = (report.supporting_evidence + report.contradicting_evidence) if report else []
    summary = report.summary if report else ""
    expected, unexpected = ("业务异常", "业务通过") if fault else ("业务通过", "业务异常")
    observed = any(
        items[ref.id]["source"] == "business_probe"
        and _observed(ref.quote, fault, items[ref.id]["content"])
        for ref in refs
    )
    return {
        "scenario": "wrong_distance" if fault else "healthy",
        "strategy": mode,
        "status": run["status"],
        "error_type": (run["error"] or {}).get("type"),
        "active_seconds": round(run["active_seconds"], 3),
        "tool_calls": run["tool_calls"],
        "model_calls": run["usage"]["model_calls"],
        "report_repairs": run["report_repairs"],
        "known_cost_cny": run["usage"]["known_cost_cny"],
        "reserved_cny": run["usage"]["unreconciled_reservations_cny"],
        "observed_probe_cited": observed,
        "expected_label_only": expected in summary and unexpected not in summary,
        "opening_label": opening_label(summary),
        "configuration_cited": any(items[ref.id]["source"] == "project_file" for ref in refs),
        "hypotheses": len(report.hypotheses) if report else None,
        "linked": len(report.bindings) if report else None,
        "summary_flags": len(claims["summary_flags"]) if claims else None,
        "operation_created": run["operation"] is not None,
    }


async def trial():
    base = load_settings()
    store = ModelConfigStore(base)
    profile = store.settings_for_version(store.active_version())
    if profile.base_url != "https://api.deepseek.com" or not profile.api_key:
        raise SystemExit("An active official DeepSeek profile is required")
    # Preserve each run's private audit ledger. No credentials are copied into the trial.
    root = base.local_dir.resolve() / "strategy-trials"
    root.mkdir(mode=0o700, exist_ok=True)
    ledger = CallLedger(base.app_db, profile)
    workspace = root / uuid.uuid4().hex
    try:
        cap = reserve_trial(ledger, workspace.name)
    except BudgetExceeded as exc:
        raise SystemExit(str(exc)) from None
    workspace.mkdir(mode=0o700)
    settings = profile.model_copy(
        update={
            "local_dir": workspace,
            "project_budget_cny": cap,
            "run_budget_cny": min(profile.run_budget_cny, 1),
            "active_seconds": min(profile.active_seconds, 150),
            "model_call_limit": min(8, profile.model_call_limit),
            "tool_call_limit": min(16, profile.tool_call_limit),
            "model_profile_version": None,
            "max_output_tokens": min(4096, profile.max_output_tokens),
        }
    )
    repo = Repository(settings.app_db)
    await repo.init()
    CallLedger(settings.app_db, settings)  # Include trials stopped before their first model call.
    results = {
        "scope": "Synthetic RouteLab, lexical, paid, one attempt per cell; no human grading",
        "model": settings.model,
        "reasoning": settings.reasoning,
        "rows": [],
    }
    try:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            config = target / CONFIG_FILE
            config.write_text(FIXED_CONFIG)
            with route_service(config) as url:
                prepare_project(settings, url, target, None)
                project = ProjectStore(workspace).get(PROJECT_ID)
                for fault in (True, False):
                    fixture = FAULTY_CONFIG if fault else FIXED_CONFIG
                    config.write_text(fixture)
                    for strategy in ("adaptive", "fixed", "agent"):
                        row = await measure(repo, settings, project, strategy, fault)
                        results["rows"].append(row)
                        (workspace / "results.json").write_text(
                            json.dumps(results, indent=2) + "\n"
                        )
                        if row["operation_created"] or config.read_text() != fixture:
                            raise RuntimeError("Read-only invariant broken")
                        if (
                            row["status"] == "FAILED"
                            and row["model_calls"]
                            and not row["known_cost_cny"]
                        ):
                            raise RuntimeError("Unreconciled provider failure. Stopping the trial.")
        print(json.dumps(results, indent=2))
    finally:
        await repo.close()
        settle_trial(ledger, workspace.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-paid", action="store_true", required=True)
    parser.parse_args()
    asyncio.run(trial())
