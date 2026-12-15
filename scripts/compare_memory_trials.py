"""Paired, opt-in paid memory trial. Run via python -m scripts.compare_memory_trials."""

import argparse
import asyncio
import hashlib
import json
import math
import multiprocessing
import re
import tempfile
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

import httpx

from incident_desk.agent.budget import CallLedger
from incident_desk.agent.case_memory import CaseMemory
from incident_desk.agent.interview_model import CONFIG_FILE, PROJECT_ID
from incident_desk.interview import QUERY, LocalService, prepare_project
from incident_desk.knowledge.project_store import ProjectKnowledgeStore
from incident_desk.model_config import ModelConfigStore
from incident_desk.projects import ProjectStore
from incident_desk.schemas import RunInput
from incident_desk.settings import load_settings
from incident_desk.storage import Repository
from incident_desk.worker.runtime import Worker
from scripts.compare_live_strategies import _observed, opening_label, reserve_trial, settle_trial

ARMS = "ABCD"
# Each parameter independently produces the *same* observed distance. The third
# cause is absent from the historical notes. Order rotates to spread warm-cache effects.
FAULTS = ("self_distance", "cache_offset", "display_offset")
SCENARIOS = (*FAULTS, "healthy")
QUESTION = (
    "同节点距离查询异常？请只读核对健康和业务探针，摘要以业务通过。或业务异常。开头。"
    "引用探针的 distance 原文。若异常，读 route.json，首条假设以 主因=异常字段名 开头"
    "（填实际字段名），引用该字段和值的配置原文。"
)
GUIDE = (
    "# 同节点距离查询异常\n同一节点到自身的距离应为零。服务逐请求读取 route.json。"
    "返回值等于 self_distance + cache_offset + display_offset。"
    "三个字段的约定值分别为零，零，零。核对各字段，不能只看健康状态。"
)
AS_OF = datetime(2026, 12, 1, tzinfo=UTC)


def corpus():
    """A synthetic, frozen historical snapshot, identical for all live questions."""

    def case(age, note, cause="", state="active", useful=0, harmful=0):
        return {
            "run_id": f"history-{age}",
            "note": note,
            "created_at": (AS_OF - timedelta(hours=age)).isoformat(),
            "state": state,
            "helpful": useful,
            "harmful": harmful,
            "fields": {
                "symptoms": "同节点距离查询异常，健康探针通过",
                "cause": cause,
                "scope": "RouteLab",
                "signals": "业务探针返回错误距离",
                "counter_evidence": "健康检查正常",
                "resolution": "复核配置后修正异常字段",
                "verification": "同节点查询复验通过",
            }
            if cause
            else None,
        }

    return [
        case(
            1,
            "同节点距离查询异常，读 route.json 核对旧版自距离导入规则。",
            "旧版导入",
            "superseded",
        ),
        case(
            2,
            "同节点距离查询异常，业务探针失败，曾由 cache_offset 非零引起。",
            "缓存偏移",
            useful=2,
        ),
        case(
            3,
            "同节点距离查询异常，旧实例健康但缓存预热后偏移。",
            "旧缓存预热",
            "conflict",
            harmful=1,
        ),
        *(case(i, f"导出账单时订单分页缺行，检查游标边界。归档号 {i}") for i in range(4, 104)),
        case(
            104,
            "同节点距离查询异常，核对 route.json 的 self_distance 与业务探针。",
            "自距离",
            useful=4,
        ),
    ]


def selected(arm, question=QUESTION):
    if arm == "A":
        return []
    rows = corpus()
    if arm == "B":
        from scripts.evaluate_memory import legacy_rank

        return legacy_rank(question, rows)
    if arm not in "CD" or len(arm) != 1:
        raise ValueError("Unknown arm")
    from incident_desk.agent.memory_rank import rank_cases

    if arm == "C":
        rows = [r | {"state": "active", "helpful": 0, "harmful": 0} for r in rows]
    return rank_cases(question, rows, experimental=arm == "D", now=AS_OF)


def fixture(scenario):
    if scenario not in SCENARIOS:
        raise ValueError("Unknown scenario")
    return json.dumps({key: int(key == scenario) for key in FAULTS}, indent=2) + "\n"


def plan():
    return {
        "protocol": "memory-trial-v1",
        "question": QUESTION,
        "guide": GUIDE,
        "cells": [
            (scenario, arm) for i, scenario in enumerate(SCENARIOS) for arm in ARMS[i:] + ARMS[:i]
        ],
        "configs": [fixture(s) for s in SCENARIOS],
        "history": corpus(),
        "scoring": "opening_label + first hypothesis key + supporting probe and config quotes",
    }


def plan_hash():
    return hashlib.sha256(json.dumps(plan(), sort_keys=True).encode()).hexdigest()


def score(scenario, report, items):
    """Conservative machine-readable attribution check, not a human quality verdict."""
    faulty = scenario in FAULTS
    label = opening_label(report["summary"]) if report else None
    first = (report.get("hypotheses") or [""])[0] if report else ""
    marker = re.match(r"^\s*主因\s*=\s*([a-zA-Z_][a-zA-Z0-9_]*)(?=$|[\s，。；,;:：.])", first)
    key = marker.group(1) if marker else None
    refs = report["supporting_evidence"] if report else []
    observed = config = False
    for ref in refs:
        source = items[ref["id"]]
        text = ref["quote"]
        if text not in source["content"]:
            continue
        if source["source"] == "business_probe":
            observed |= _observed(text, faulty, source["content"])
        if faulty and source["source"] == "project_file":
            pattern = rf'"{scenario}"\s*:\s*1(?=$|[\s,}}])'
            config |= bool(re.search(pattern, text) and re.search(pattern, source["content"]))
    if not report:
        verdict = "failed"
    elif not label:
        verdict = "unscorable"
    elif (label == "业务异常") != faulty:
        verdict = "wrong"
    elif faulty and not key:
        verdict = "unscorable"
    elif (faulty and key != scenario) or (not faulty and key):
        verdict = "wrong"
    elif not observed or (faulty and not config):
        verdict = "unsupported"
    else:
        verdict = "correct"
    return {
        "grade": verdict,
        "business_label": label,
        "predicted_key": key if key in FAULTS else ("other" if key else None),
        "probe_cited": observed,
        "cause_value_cited": config if faulty else None,
    }


def serve(config, port, stop):
    """Dedicated disposable RouteLab process with three independently injectable causes."""

    class Handler(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *_args):
            pass

        def respond(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path != "/healthz":
                return self.send_error(404)
            self.respond({"status": "ok", "service": "RouteLab"})

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            if self.path != "/query" or not 0 < size <= 256:
                return self.send_error(400)
            if json.loads(self.rfile.read(size)) != QUERY:
                return self.send_error(400)
            values = json.loads(config.read_text())
            self.respond({"distance": sum(values[key] for key in FAULTS)})

    with LocalService(("127.0.0.1", 0), Handler) as server:
        port.send(server.server_port)
        server.timeout = 0.1
        while not stop.is_set():
            server.handle_request()


@contextmanager
def target_service(config):
    ctx = multiprocessing.get_context("spawn")
    stop = ctx.Event()
    reader, writer = ctx.Pipe(False)
    child = ctx.Process(target=serve, args=(config, writer, stop), daemon=True)
    child.start()
    writer.close()
    try:
        if not reader.poll(30):
            raise RuntimeError("RouteLab startup timed out")
        yield f"http://127.0.0.1:{reader.recv()}"
    finally:
        reader.close()
        stop.set()
        child.join(3)
        if child.is_alive():
            child.terminate()
            child.join()


def probe(url):
    with httpx.Client(base_url=url, trust_env=False, timeout=3) as client:
        client.get("/healthz").raise_for_status()
        return client.post("/query", json=QUERY).raise_for_status().json()["distance"]


async def measure(settings, repo, project, scenario, arm):
    now = datetime.now(UTC)
    request = RunInput(
        mode="live",
        service_id=project.id,
        project_version=project.version,
        start=now - timedelta(minutes=5),
        end=now,
        question=QUESTION,
        strategy="adaptive",
        action_scope="read_only",
        use_memory=arm != "A",
        retrieval_mode=project.retrieval_mode,
        retrieval_config=project.retrieval_config,
        cloud_policy=project.cloud_policy,
        knowledge_generation=ProjectKnowledgeStore(settings.local_dir).active_generation(
            project.id, project.version
        ),
    )
    run, _ = await repo.create_run(request.model_dump(mode="json"), uuid.uuid4().hex)
    frozen = {}

    def recall(_memory, registered, question, **_kwargs):
        if registered.id != PROJECT_ID or question != QUESTION or arm == "A":
            raise RuntimeError("Unexpected memory request")
        if not _kwargs.get("replay_only") and not frozen:
            frozen.update((r["run_id"], r["note"]) for r in selected(arm, question))
        return list(frozen.values())

    # Inject only the frozen historical candidate set + arm-specific ranker.
    # Never run this standalone intervention in the main application's process.
    with patch.object(CaseMemory, "recall", recall):
        await Worker(settings).run(once=True)
    run = await repo.get_run(run["id"])
    items = {e["id"]: e for e in await repo.list_evidence(run["id"])}
    return {
        "arm": arm,
        "scenario": scenario,
        "hint_ids": list(frozen),
        "status": run["status"],
        "error_type": (run["error"] or {}).get("type"),
        "active_seconds": round(run["active_seconds"], 3),
        "tool_calls": run["tool_calls"],
        "repairs": run["report_repairs"],
        "operation_created": run["operation"] is not None,
        **run["usage"],
        **score(scenario, run["diagnosis"], items),
    }


def summarize(rows):
    result = {}
    for arm in ARMS:
        subset = [r for r in rows if r["arm"] == arm]
        if not subset:
            continue
        elapsed = sorted(r["active_seconds"] for r in subset)
        result[arm] = {
            "n": len(subset),
            "faults_correct": sum(
                r["grade"] == "correct" and r["scenario"] in FAULTS for r in subset
            ),
            **{
                g: sum(r["grade"] == g for r in subset)
                for g in ("correct", "wrong", "unsupported", "unscorable", "failed")
            },
            "p95_active_s": elapsed[math.ceil(0.95 * len(elapsed)) - 1],
            **{
                k: sum(r[k] for r in subset)
                for k in (
                    "model_calls",
                    "tool_calls",
                    "input_tokens",
                    "output_tokens",
                    "cache_read_tokens",
                    "unknown_usage_calls",
                    "operation_created",
                    "fixture_restored",
                )
            },
            "known_cost_cny": round(sum(r["known_cost_cny"] for r in subset), 8),
        }
    return result


async def run_cells(settings, repo, target, results):
    config = target / CONFIG_FILE
    config.write_text(fixture("healthy"))
    with target_service(config) as url:
        prepare_project(settings, url, target, None)
        project = ProjectStore(settings.local_dir).get(PROJECT_ID)
        (target / "runbooks" / "self-distance.md").write_text(GUIDE)
        ProjectKnowledgeStore(settings.local_dir).ingest(project, embed=False)
        for scenario, arm in plan()["cells"]:
            config.write_text(fixture(scenario))
            before = probe(url)
            if before != int(scenario in FAULTS):
                raise RuntimeError("Unexpected initial probe")
            row = await measure(settings, repo, project, scenario, arm)
            changed = config.read_text() != fixture(scenario) or probe(url) != before
            # The harness restores the synthetic target, never the agent.
            config.write_text(fixture("healthy"))
            after = probe(url)
            row.update(
                distance_before=before,
                distance_after=after,
                target_changed=changed,
                fixture_restored=bool(before and after == 0),
            )
            results["rows"].append(row)
            results["summary"] = summarize(results["rows"])
            (settings.local_dir / "results.json").write_text(json.dumps(results, indent=2) + "\n")
            if row["operation_created"] or changed or after:
                raise RuntimeError("Read-only or fixture recovery invariant failed")
            if row["unknown_usage_calls"]:
                raise RuntimeError("Provider charge unknown. Stopping the trial.")


async def trial():
    base = load_settings()
    store = ModelConfigStore(base)
    profile = store.settings_for_version(store.active_version())
    if profile.base_url != "https://api.deepseek.com" or not profile.api_key:
        raise SystemExit("Requires a configured official DeepSeek profile")
    root = base.local_dir.resolve() / "strategy-trials"
    root.mkdir(mode=0o700, exist_ok=True)
    workspace = root / uuid.uuid4().hex
    ledger = CallLedger(base.app_db, profile)
    cap = reserve_trial(ledger, workspace.name)
    workspace.mkdir(mode=0o700)
    settings = profile.model_copy(
        update={
            "local_dir": workspace,
            "project_budget_cny": cap,
            "run_budget_cny": min(profile.run_budget_cny, 1),
            "active_seconds": min(profile.active_seconds, 150),
            "model_call_limit": min(profile.model_call_limit, 8),
            "tool_call_limit": min(profile.tool_call_limit, 16),
            "model_profile_version": None,
            "max_output_tokens": min(profile.max_output_tokens, 4096),
        }
    )
    repo = Repository(settings.app_db)
    await repo.init()
    CallLedger(settings.app_db, settings)
    try:
        results = {
            "protocol": "memory-trial-v1",
            "plan_sha256": plan_hash(),
            "scope": "Synthetic RouteLab process, lexical, read-only, paid, one attempt per cell",
            "model": settings.model,
            "reasoning": settings.reasoning,
            "rows": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            await run_cells(settings, repo, Path(directory), results)
        return results
    finally:
        await repo.close()
        settle_trial(ledger, workspace.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-paid", action="store_true", required=True)
    parser.parse_args()
    print(json.dumps(asyncio.run(trial()), indent=2))
