"""Read-only investigation board and explicit, revocable case curation."""

import asyncio
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException
from pydantic import Field

from incident_desk.agent.case_memory import CaseMemory
from incident_desk.agent.investigation import diagnostic_branches, plan_for, review_claims
from incident_desk.agent.memory_review import CaseFields
from incident_desk.extensions.skills import skill_catalog
from incident_desk.projects import ProjectStore
from incident_desk.schemas import Diagnosis, RunInput, StrictModel

CaseToken = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
SourceId = Annotated[str, Field(min_length=1, max_length=100)]


class Feedback(StrictModel):
    source: SourceId
    token: CaseToken
    feedback: Literal["helpful", "irrelevant", "misleading", "outdated"]


class Relation(StrictModel):
    source: SourceId
    target: SourceId
    expected_relation: CaseToken | None = None
    source_token: CaseToken
    target_token: CaseToken
    kind: Literal["duplicate", "supersede", "complement", "conflict", "clear"]


class Review(StrictModel):
    fields: CaseFields | None = None
    expected_token: CaseToken | None = None
    note: str = Field(min_length=5, max_length=400)
    revision: int = Field(ge=1)
    days: int = Field(ge=1, le=90, default=30)


def create_investigations_router(settings, repository):
    router = APIRouter(tags=["investigations"])
    projects = ProjectStore(settings.local_dir)
    memory = CaseMemory(settings)

    @router.get("/api/skills")
    async def catalog():
        return {"items": skill_catalog()}

    @router.get("/api/runs/{run_id}/investigation")
    async def board(run_id: str):
        run = await repository.get_run(run_id)
        request = RunInput.model_validate(run["request"])
        items = await repository.list_evidence(run_id)
        snapshots = {item["id"]: item for item in items}
        report = Diagnosis.model_validate(run["diagnosis"]) if run["diagnosis"] else None
        review = review_claims(report, snapshots) if report else {"claims": [], "summary_flags": []}
        plan = plan_for(request, items)
        history = []
        cursor = 0
        while True:
            page = await repository.events(run_id, cursor, 200)
            history.extend(
                {"kind": row["kind"], **row["payload"]}
                for row in page
                if row["kind"].startswith("investigation.")
            )
            if len(page) < 200:
                break
            cursor = page[-1]["event_id"]
        latest = next(
            (row for row in reversed(history) if row["kind"] == "investigation.route"), None
        )
        return {
            **review,
            "plan": latest or plan,
            "events": history,
            "branches": diagnostic_branches(plan["signals"]) if request.mode == "live" else [],
            "strategy": request.strategy,
            "scope": request.action_scope,
        }

    def current_project(run):
        request = run["request"]
        if request["mode"] != "live":
            raise HTTPException(422, "Only registered services support memory")
        project = projects.get(request["service_id"])
        if project.version != request["project_version"]:
            raise HTTPException(409, "Project registration has changed")
        return project

    @router.get("/api/runs/{run_id}/memories")
    async def memories(run_id: str):
        project = current_project(await repository.get_run(run_id))
        return {"items": await asyncio.to_thread(memory.list_cases, project)}

    async def apply_change(func, *args, **kwargs):
        try:
            return await asyncio.to_thread(func, *args, **kwargs)
        except ValueError:
            raise HTTPException(
                409, "核对或案例状态已变更。请刷新并检查业务复验、案例版本与已有关系。"
            ) from None

    @router.get("/api/runs/{run_id}/memories/center")
    async def center(run_id: str):
        run = await repository.get_run(run_id)
        return await apply_change(memory.center, run, current_project(run))

    @router.post("/api/runs/{run_id}/memories/relation")
    async def relation(run_id: str, body: Relation):
        project = current_project(await repository.get_run(run_id))
        await apply_change(memory.relate, project, body)
        return {"saved": True}

    @router.post("/api/runs/{run_id}/memories/feedback")
    async def feedback(run_id: str, body: Feedback):
        project = current_project(await repository.get_run(run_id))
        await apply_change(memory.feedback, run_id, project, body)
        return {"saved": True}

    @router.post("/api/runs/{run_id}/memories")
    async def remember(run_id: str, body: Review):
        run = await repository.get_run(run_id)
        project = current_project(run)
        await apply_change(
            memory.approve,
            run,
            project,
            body.revision,
            body.note,
            body.days,
            fields=body.fields,
            expected_token=body.expected_token,
        )
        return {"items": await asyncio.to_thread(memory.list_cases, project)}

    @router.delete("/api/runs/{run_id}/memories")
    async def forget(run_id: str, token: CaseToken | None = None):
        await repository.get_run(run_id)
        await apply_change(memory.forget, run_id, token)
        return {"removed": True}

    return router
