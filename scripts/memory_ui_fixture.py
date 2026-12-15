"""Private, temporary FastAPI instance for memory_ui_check.mjs. No worker or provider."""

import asyncio
import json
import socket
import sys
import tempfile
from pathlib import Path

import uvicorn
from fastapi import Request
from fastapi.responses import JSONResponse

from incident_desk.agent.case_memory import CaseMemory
from incident_desk.api.app import create_app
from incident_desk.projects import ProjectStore
from incident_desk.schemas import Diagnosis, RunInput
from incident_desk.settings import Settings


async def seed(repo, settings, project, *, reuse):
    question = "目录查询延迟升高，缓存命中率下降"
    request = RunInput(
        question=question,
        service_id=project.id,
        project_version=project.version,
        mode="live",
        use_memory=reuse,
        start="2026-11-01T01:00:00Z",
        end="2026-11-01T01:30:00Z",
    )
    run, _ = await repo.create_run(request.model_dump(mode="json"), f"acceptance-{reuse}")
    run_id = run["id"]
    if reuse:
        hints = CaseMemory(settings).recall(project, question, run_id=run_id)
        if len(hints) != 1:
            raise RuntimeError("Expected one previously reviewed note")
    observation = {
        "id": "cache-sample",
        "source": "metrics",
        "version": "1",
        "content": "cache_hit_ratio=0.12",
    }
    await repo.save_evidence(run_id, observation)
    report = Diagnosis(
        summary="目录查询延迟升高，缓存命中率降至 12%。",
        hypotheses=["缓存容量不足"],
        supporting_evidence=[
            {k: observation[k] for k in ("id", "version")} | {"quote": observation["content"]}
        ],
        contradicting_evidence=[],
        recommended_checks=["核对当前可用容量"],
        missing_information=[],
        needs_human=False,
    )
    await repo.transition(run_id, "SUCCEEDED", diagnosis=report.model_dump(mode="json"))
    await repo.save_evidence(
        run_id,
        {
            "id": "probe",
            "source": "business_probe",
            "version": "1",
            "content": '{"http_status":200,"business_ok":true}',
            "collected_at": "2026-11-01T01:31:00Z",
            "provenance": {"purpose": "operator_outcome_verification", "business_ok": True},
        },
    )
    return run_id


async def serve(root):
    settings = Settings(_env_file=None, api_key=None, local_dir=root / "state")
    if settings.local_dir != root / "state" or settings.api_key is not None:
        raise RuntimeError("Fixture isolation failed")
    target = root / "catalog"
    target.mkdir()
    project = ProjectStore(settings.local_dir).save(
        {"id": "catalog", "name": "Catalog Lab", "root": target, "retrieval_mode": "lexical"}
    )
    app = create_app(settings)

    @app.middleware("http")
    async def fixture_boundary(request: Request, call_next):
        if request.method != "GET" and not (
            request.url.path.startswith("/api/runs/")
            and request.url.path.endswith(("/outcome", "/memories", "/relation", "/feedback"))
        ):
            return JSONResponse({"detail": "Read-only test fixture"}, status_code=403)
        return await call_next(request)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        config = uvicorn.Config(app, access_log=False, log_level="warning")
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Local server did not start")
                await asyncio.sleep(0.02)
            for reuse in (False, True):
                run_id = await seed(app.state.repository, settings, project, reuse=reuse)
                print(json.dumps({"id": run_id, "port": port}), flush=True)
                command = await asyncio.to_thread(sys.stdin.readline)
                if command.strip() != "next":
                    break
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="incidentdesk-memory-") as folder:
        asyncio.run(serve(Path(folder).resolve()))
