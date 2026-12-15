"""Persistent request/command API. Model keys and graph objects are never exposed."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Literal

from anyio import CancelScope
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Gauge, generate_latest
from pydantic import Field

from incident_desk.api.contracts import EventPage, ResumeView, RunPage, RunView
from incident_desk.api.evaluations import create_evaluations_router
from incident_desk.api.investigations import create_investigations_router
from incident_desk.api.knowledge import create_knowledge_router
from incident_desk.api.model_settings import create_model_settings_router
from incident_desk.api.observations import create_observations_router
from incident_desk.api.outcomes import create_outcomes_router
from incident_desk.api.projects import create_projects_router
from incident_desk.knowledge.project_store import ProjectKnowledgeStore
from incident_desk.model_config import ModelConfigStore
from incident_desk.projects import ProjectStore
from incident_desk.runtime_paths import RESOURCE_ROOT
from incident_desk.schemas import RunInput, StrictModel
from incident_desk.settings import Settings
from incident_desk.storage import Conflict, NotFound, QueueFull, Repository
from incident_desk.storage.repository import TERMINAL
from incident_desk.verification import probe_instant


class ResumeInput(StrictModel):
    interrupt_id: str = Field(min_length=1, max_length=200)
    operation_id: str = Field(min_length=1, max_length=200)
    draft_version: int
    params_digest: str = Field(min_length=1, max_length=200)
    decision: Literal["approve", "reject"]


def create_app(settings: Settings, repository: Repository | None = None, *, demo=None) -> FastAPI:
    repo = repository or Repository(settings.app_db)
    models = ModelConfigStore(settings)
    projects = ProjectStore(settings.local_dir)
    knowledge = ProjectKnowledgeStore(settings.local_dir)

    @asynccontextmanager
    async def lifespan(_app):
        await repo.init()
        try:
            yield
        finally:
            await repo.close()

    app = FastAPI(title="IncidentDesk", version="0.5.0b1", lifespan=lifespan)
    app.state.repository = repo
    app.include_router(create_model_settings_router(settings, models))
    app.include_router(create_projects_router(settings, projects))
    app.include_router(create_knowledge_router(settings, projects, knowledge))
    app.include_router(create_observations_router(settings, projects))
    app.include_router(create_outcomes_router(settings, repo))
    app.include_router(create_evaluations_router(settings, repo))
    app.include_router(create_investigations_router(settings, repo))
    if demo is not None:
        app.include_router(demo.router)

    @app.middleware("http")
    async def local_boundary(request: Request, call_next):
        if request.url.hostname not in {"127.0.0.1", "localhost", "::1"}:
            return JSONResponse(
                status_code=403, content={"detail": "Only loopback hosts are allowed"}
            )
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
            return JSONResponse(
                status_code=403, content={"detail": "Cross-origin access is not allowed"}
            )
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse(
                status_code=403, content={"detail": "Cross-site access is not allowed"}
            )
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            if demo is not None and not demo.allows_write(request):
                return JSONResponse(
                    status_code=403, content={"detail": "This demo only accepts scenario actions"}
                )
            content_type = request.headers.get("content-type", "").split(";")[0]
            if (
                request.headers.get("content-length", "0") != "0"
                and content_type != "application/json"
            ):
                return JSONResponse(
                    status_code=415, content={"detail": "Writes require application/json"}
                )
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, error):
        # Pydantic's default `input`/`ctx` may contain a submitted API key.
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {"type": item["type"], "loc": item["loc"], "msg": "Invalid field value"}
                    for item in error.errors()
                ]
            },
        )

    def worker_state():
        from incident_desk.runtime_status import read_runtime_status

        return read_runtime_status(settings)

    @app.get("/api/runtime")
    async def runtime_status():
        return await asyncio.to_thread(worker_state)

    @app.get("/api/runs/{run_id}/retrieval")
    async def retrieval_trace(run_id: str):
        from incident_desk.knowledge.retrieval_audit import RetrievalAudit

        await repo.get_run(run_id)
        audit = await asyncio.to_thread(RetrievalAudit, settings.local_dir)
        return await asyncio.to_thread(audit.for_run, run_id)

    @app.get("/api/runs/{run_id}/cloud-audit")
    async def cloud_audit(run_id: str):
        from incident_desk.cloud_policy import CloudAudit

        await repo.get_run(run_id)
        audit = await asyncio.to_thread(CloudAudit, settings.local_dir)
        return await asyncio.to_thread(audit.for_run, run_id)

    @app.get("/api/runs/{run_id}/verify-business")
    async def business_verifications(run_id: str):
        items = await repo.list_evidence(run_id)
        checks = [
            item
            for item in items
            if item.get("provenance", {}).get("purpose") == "operator_outcome_verification"
        ]
        checks.sort(
            key=lambda item: probe_instant(item) or datetime.min.replace(tzinfo=UTC), reverse=True
        )
        return {"items": checks[:20]}

    @app.post("/api/runs/{run_id}/verify-business")
    async def verify_business(run_id: str):
        from incident_desk.cloud_policy import redact_snapshot
        from incident_desk.tools.business_probe import BusinessProbe

        run = await repo.get_run(run_id)
        body = RunInput.model_validate(run["request"])
        if body.mode != "live" or run["status"] not in TERMINAL:
            raise HTTPException(409, "Finish a real-project task before verifying its outcome")
        try:
            current = await asyncio.to_thread(projects.get, body.service_id)
            if current.version != body.project_version:
                raise HTTPException(409, "Project settings changed; verify from a new diagnosis")
            if not current.business_probe or not current.health_url:
                raise HTTPException(422, "Register a fixed business probe first")
            batch = await BusinessProbe(settings).run(current, 1)
        except ValueError:
            raise HTTPException(422, "No supported fixed business probe is configured") from None
        items = []
        for item in batch.get("items", []):
            item["provenance"]["purpose"] = "operator_outcome_verification"
            item["provenance"]["business_ok"] = batch["business_ok"]
            item = redact_snapshot(item, body.cloud_policy or current.cloud_policy)
            items.append(await repo.save_evidence(run_id, item))
        return {**batch, "items": items}

    @app.get("/api/readiness")
    async def readiness():
        public = models.public()
        try:
            sampler = json.loads((settings.local_dir / "sampler-status.json").read_text())
            age = max(
                0, (datetime.now(UTC) - datetime.fromisoformat(sampler["at"])).total_seconds()
            )
            sampler["age_seconds"] = age
            if age > 60 or worker_state()["status"] != "ready":
                sampler["status"] = "stale"
        except (OSError, ValueError, KeyError):
            sampler = {"status": "unavailable"}
        return {
            "api": "ready",
            **({"demo": True} if demo is not None else {}),
            "worker": worker_state(),
            "model": {
                "status": "configured"
                if (public.get("profile") or {}).get("has_credential")
                else "unconfigured",
                "active_version": public.get("active_version"),
                "note": "Configuration is not an online connection test",
            },
            "projects": len(projects.list_public()),
            "sampler": sampler,
        }

    @app.exception_handler(NotFound)
    async def not_found(_request, error):
        return JSONResponse(status_code=404, content={"detail": str(error)})

    @app.exception_handler(Conflict)
    async def conflict(_request, error):
        return JSONResponse(status_code=409, content={"detail": str(error)})

    @app.exception_handler(QueueFull)
    async def queue_full(_request, error):
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": "2"},
            content={"detail": str(error), "code": "queue_full"},
        )

    @app.get("/metrics", include_in_schema=False)
    async def metrics():
        try:
            counts = await repo.workload_counts()
        except Exception as error:
            raise HTTPException(503, "Queue metrics are unavailable") from error
        registry = CollectorRegistry()
        jobs = Gauge(
            "incidentdesk_runs",
            "Current number of tasks in each nonterminal state",
            ("state",),
            registry=registry,
        )
        for state, count in (
            ("queued", counts["queued_count"]),
            ("running", counts["running_count"]),
            ("waiting_approval", counts["waiting_approval_count"]),
        ):
            jobs.labels(state).set(count)
        Gauge(
            "incidentdesk_queue_capacity",
            "Configured admission limit on queued tasks",
            registry=registry,
        ).set(settings.max_queued_runs)
        Gauge(
            "incidentdesk_worker_ready",
            "Whether a fresh ready worker heartbeat exists",
            registry=registry,
        ).set(worker_state()["status"] == "ready")
        return Response(
            generate_latest(registry),
            headers={"Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store"},
        )

    @app.get("/health")
    async def health():
        try:
            await repo.ping()
        except Exception as error:
            raise HTTPException(503, "local application database unavailable") from error
        worker = worker_state()
        if worker["status"] == "unavailable":
            worker = {"status": "unavailable"}
        return JSONResponse(
            content={"status": "ok", "database": "ok", "worker": worker},
            headers={"X-IncidentDesk-PID": str(os.getpid())},
        )

    @app.get("/readyz")
    async def ready():
        worker = worker_state()
        try:
            await repo.ping()
            database = "ready"
        except Exception:
            database = "unavailable"
        available = database == "ready" and worker["status"] == "ready"
        return JSONResponse(
            status_code=200 if available else 503,
            content={
                "ready": available,
                "database": database,
                "worker": worker,
                "scope": (
                    "Application database and worker; not provider connectivity "
                    "or target-service health"
                ),
            },
        )

    @app.post("/api/runs", status_code=202, response_model=RunView)
    async def submit_run(
        body: RunInput,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=200)],
    ):
        if not idempotency_key.strip():
            raise HTTPException(422, "Idempotency-Key must not be blank")
        if demo is not None:
            demo.validate_submission(body, idempotency_key)
        if body.mode == "live":
            if body.action_scope is None:
                body = body.model_copy(
                    update={"action_scope": "propose" if demo is not None else "read_only"}
                )
            existing = await repo.find_by_key(idempotency_key)
            if existing:
                previous = RunInput.model_validate(existing["request"]).model_dump(mode="json")
                incoming = body.model_dump(mode="json")
                for field in (
                    "project_version",
                    "model_profile_version",
                    "knowledge_generation",
                    "retrieval_mode",
                    "retrieval_config",
                    "cloud_policy",
                ):
                    if incoming.get(field) is None:
                        incoming[field] = previous.get(field)
                if previous == incoming:
                    return existing
                raise Conflict("Idempotency-Key is already bound to different parameters")
            try:
                project = projects.get(body.service_id, body.project_version)
                model_version = body.model_profile_version or models.freeze()
                models.settings_for_version(model_version)
                if (
                    body.retrieval_config is not None
                    and body.retrieval_config != project.retrieval_config
                ):
                    raise ValueError("Retrieval settings must match the saved project")
                if body.cloud_policy is not None and body.cloud_policy != project.cloud_policy:
                    raise ValueError("Cloud settings must match the saved project")
                if project.cloud_policy.mode == "deny":
                    raise HTTPException(
                        422,
                        "Cloud diagnosis is disabled for this project; "
                        "local collection and knowledge checks remain available",
                    )
                generation = await asyncio.to_thread(
                    knowledge.active_generation, project.id, project.version
                )
                if (
                    body.knowledge_generation is not None
                    and body.knowledge_generation != generation
                ):
                    raise ValueError(
                        "Requested knowledge generation is not current for this project"
                    )
            except (ValueError, KeyError, FileNotFoundError) as error:
                raise HTTPException(
                    422, "Register a valid project and model profile before submitting"
                ) from error
            body = body.model_copy(
                update={
                    "project_version": project.version,
                    "model_profile_version": model_version,
                    "knowledge_generation": generation,
                    "retrieval_mode": body.retrieval_mode or project.retrieval_mode,
                    "retrieval_config": project.retrieval_config,
                    "cloud_policy": project.cloud_policy,
                }
            )
            if body.parent_run_id:
                parent = await repo.get_run(body.parent_run_id)
                if (
                    parent["status"] not in TERMINAL
                    or parent["request"]["service_id"] != body.service_id
                    or parent["request"]["mode"] != "live"
                    or parent["request"].get("project_version") != project.version
                ):
                    raise HTTPException(
                        422, "Follow-up requires a finished run of this project version"
                    )
        run, _created = await repo.create_run(
            body.model_dump(mode="json"), idempotency_key, max_queued=settings.max_queued_runs
        )
        return run

    @app.get("/api/incidents")
    async def development_incidents():
        # Explicitly allow only neutral development inputs. No acceptance material,
        # expected answer, label, or caller-supplied file path is exposed.
        items = []
        for path in sorted((RESOURCE_ROOT / "evals/dev").glob("*.json")):
            source = json.loads(path.read_text())
            body = RunInput.model_validate(
                {
                    "incident_id": source["incident_id"],
                    "service_id": source["service_id"],
                    "question": source["question"],
                    "start": source["window"]["start"],
                    "end": source["window"]["end"],
                }
            ).model_dump(mode="json")
            items.append(
                {
                    **{
                        key: body[key]
                        for key in ("incident_id", "service_id", "question", "start", "end")
                    },
                    "window": {"start": body["start"], "end": body["end"]},
                }
            )
        return {"items": items}

    @app.get("/api/runs", response_model=RunPage)
    async def list_runs(limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
        return {"items": await repo.list_runs(limit, offset), "limit": limit, "offset": offset}

    @app.get("/api/runs/{run_id}", response_model=RunView)
    async def get_run(run_id: str):
        return await repo.get_run(run_id)

    @app.get("/api/runs/{run_id}/evidence/{evidence_id}")
    async def get_evidence(run_id: str, evidence_id: str):
        return await repo.get_evidence(run_id, evidence_id)

    @app.post("/api/runs/{run_id}/resume", status_code=202, response_model=ResumeView)
    async def resume(run_id: str, body: ResumeInput):
        operation = await repo.decide(run_id, **body.model_dump())
        return {"accepted": True, "operation": operation}

    @app.post("/api/runs/{run_id}/cancel", status_code=202, response_model=RunView)
    async def cancel(run_id: str):
        return await repo.request_cancel(run_id)

    @app.get("/api/runs/{run_id}/events", response_model=EventPage)
    async def get_events(
        run_id: str, after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200)
    ):
        items = await repo.events(run_id, after, limit)
        return {"items": items, "next_cursor": items[-1]["event_id"] if items else after}

    @app.get("/api/runs/{run_id}/events/stream")
    async def stream_events(
        run_id: str,
        request: Request,
        cursor: int = Query(0, ge=0),
        last_event_id: Annotated[str | None, Header()] = None,
    ):
        await repo.get_run(run_id)
        try:
            header_position = int(last_event_id or 0)
        except ValueError as error:
            raise HTTPException(422, "Last-Event-ID must be a nonnegative integer") from error
        if header_position < 0:
            raise HTTPException(422, "Last-Event-ID must be a nonnegative integer")
        position = max(cursor, header_position)

        async def stream():
            nonlocal position
            while not await request.is_disconnected():
                if demo is not None and demo.retired:
                    return
                # A browser reload cancels the stream. Let the short sqlite read
                # release its connection first, without shielding network sends.
                with CancelScope(shield=True):
                    items = await repo.events(run_id, position, 100)
                for item in items:
                    position = item["event_id"]
                    data = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
                    yield f"id: {position}\nevent: {item['kind']}\ndata: {data}\n\n"
                if items:
                    # Requery the durable cursor even after a terminal event; a full batch
                    # must not truncate the backlog, and no in-memory wakeup is required.
                    continue
                with CancelScope(shield=True):
                    run = await repo.get_run(run_id)
                    if run["status"] in TERMINAL:
                        # Capture an event committed between the empty and terminal reads.
                        if await repo.events(run_id, position, 1):
                            continue
                        return
                yield ": keep-alive\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    frontend = RESOURCE_ROOT / "frontend/dist"
    if (frontend / "index.html").is_file():
        app.mount("/", StaticFiles(directory=frontend, html=True), name="workbench")
    return app
