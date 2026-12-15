"""Only a current reviewed business recovery may become an opt-in troubleshooting hint."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from incident_desk.agent.adaptive import prepare
from incident_desk.agent.case_memory import CaseMemory
from incident_desk.agent.diagnostics import DiagnosticSession
from incident_desk.api.investigations import create_investigations_router
from incident_desk.knowledge.embeddings import EmbeddingUnavailable
from incident_desk.outcomes import OutcomeInput, OutcomeStore
from incident_desk.projects import ProjectStore
from incident_desk.schemas import RunInput
from incident_desk.settings import Settings
from incident_desk.storage.repository import Repository

pytestmark = pytest.mark.asyncio
NOTE = "连接池超时 请检查队列"
QUERY = "本次连接池超时"
REQUEST = {
    "mode": "live",
    "question": QUERY,
    "service_id": "catalog",
    "project_version": 1,
    "start": "2026-11-01T01:00:00Z",
    "end": "2026-11-01T01:30:00Z",
}
CHECK = {
    "id": "probe-1",
    "version": "v1",
    "source": "business_probe",
    "content": "private-business-result",
    "collected_at": "2026-11-01T10:00:00+08:00",
    "provenance": {"purpose": "operator_outcome_verification", "business_ok": True},
}


@pytest_asyncio.fixture
async def desk(tmp_path):
    settings = Settings(_env_file=None, api_key=None, local_dir=tmp_path / "local")
    profiles = ProjectStore(settings.local_dir)
    project = profiles.save(
        {
            "id": "catalog",
            "name": "Catalog",
            "root": tmp_path,
            "retrieval_mode": "lexical",
            "cloud_policy": {"redact_literals": ["private-account"]},
        }
    )
    repo = Repository(settings.app_db)
    await repo.init()
    app = FastAPI()
    app.include_router(create_investigations_router(settings, repo))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            yield SimpleNamespace(
                settings=settings,
                profiles=profiles,
                project=project,
                repo=repo,
                memory=CaseMemory(settings),
                client=client,
            )
    finally:
        await repo.close()


async def finished(desk, key="first", request=None):
    run, _ = await desk.repo.create_run(request or REQUEST, key)
    await desk.repo.transition(run["id"], "SUCCEEDED", diagnosis={"summary": "private-diagnosis"})
    return await desk.repo.get_run(run["id"])


async def reviewed(desk, run, check=CHECK, revision=0, **changes):
    await desk.repo.save_evidence(run["id"], check)
    body = OutcomeInput.model_validate(
        {
            "expected_revision": revision,
            "diagnosis_assessment": "confirmed",
            "recovery_assessment": "verified",
            "diagnosis_reason": "private-review",
            "recovery_reason": "private-operator",
            "verification_references": [
                {"id": check["id"], "version": check["version"], "quote": check["content"]}
            ],
        }
        | changes
    )
    return await OutcomeStore(desk.settings.app_db).record(run["id"], body)


async def test_memory_requires_explicit_curation_and_per_run_opt_in(desk):
    run = await finished(desk)
    endpoint = f"/api/runs/{run['id']}/memories"
    payload = {"revision": 1, "note": NOTE + " private-account password=synthetic"}
    assert (await desk.client.post(endpoint, json=payload)).status_code == 409
    await reviewed(desk, run)
    assert (await desk.client.get(endpoint)).json()["items"] == []
    for changes in ({"days": 0}, {"days": 91}, {"note": "x" * 401}):
        assert (await desk.client.post(endpoint, json=payload | changes)).status_code == 422
    reply = await desk.client.post(endpoint, json=payload)
    assert reply.status_code == 200
    [item] = reply.json()["items"]
    expected = NOTE + " [REDACTED] password=[REDACTED]"
    assert item["note"] == expected
    assert set(item) == {"note", "revision", "run_id", "created_at", "expires_at"}
    with desk.memory.connection() as db:
        assert db.execute("SELECT note FROM reviewed_cases").fetchone()[0] == expected
    # Real preparation, with no model or service invocation. The new run controls consent.
    for opt_in in (False, True):
        fresh, _ = await desk.repo.create_run(REQUEST | {"use_memory": opt_in}, f"new-{opt_in}")
        session = DiagnosticSession(
            desk.settings, fresh["id"], RunInput.model_validate(fresh["request"])
        )
        await prepare(session, SimpleNamespace(repository=desk.repo, boundary=AsyncMock()))
        assert session.hints == ([expected] if opt_in else [])
        assert session.snapshots == {}
        assert "private-" not in str(await desk.repo.events(fresh["id"], 0, 100))
    assert (await desk.client.delete(endpoint)).status_code == 200
    assert desk.memory.recall(desk.project, QUERY) == []


@pytest.mark.parametrize(
    "check,changes",
    [
        (CHECK | {"provenance": {}}, {}),
        (CHECK | {"source": "health"}, {}),
        (CHECK | {"content": '{"outcome":"unavailable","http_status":null}'}, {}),
        (CHECK | {"content": '{"business_ok":false}'}, {}),
        (CHECK | {"collected_at": "missing"}, {}),
        (CHECK, {"diagnosis_assessment": "rejected"}),
        (CHECK, {"recovery_assessment": "not_attempted"}),
    ],
)
async def test_requires_a_positive_operator_business_check(desk, check, changes):
    run = await finished(desk)
    await reviewed(desk, run, check, **changes)
    with pytest.raises(ValueError, match="verification"):
        desk.memory.approve(run, desk.project, 1, NOTE, 30)


async def test_later_failed_or_uncited_recheck_and_new_revision_invalidate(desk):
    run = await finished(desk)
    await reviewed(desk, run)
    desk.memory.approve(run, desk.project, 1, NOTE, 30)
    assert desk.memory.recall(desk.project, QUERY) == [NOTE]
    # The newer UTC timestamp sorts before the original local timestamp as a string.
    bad = CHECK | {
        "id": "probe-2",
        "collected_at": "2026-11-01T02:01:00Z",
        "provenance": CHECK["provenance"] | {"business_ok": False},
    }
    await desk.repo.save_evidence(run["id"], bad)
    assert desk.memory.recall(desk.project, QUERY) == []
    fixed = CHECK | {"id": "probe-3", "collected_at": "2026-11-01T02:02:00Z"}
    await desk.repo.save_evidence(run["id"], fixed)
    with pytest.raises(ValueError, match="verification"):
        desk.memory.approve(run, desk.project, 1, NOTE, 30)
    updated = await reviewed(desk, run, fixed, 1)
    assert updated["revision"] == 2
    assert desk.memory.list_cases(desk.project) == []
    desk.memory.approve(run, desk.project, 2, NOTE, 30)
    assert desk.memory.recall(desk.project, QUERY) == [NOTE]
    await reviewed(desk, run, fixed, 2, diagnosis_assessment="rejected")
    assert desk.memory.recall(desk.project, QUERY) == []
    with pytest.raises(ValueError, match="verification"):
        desk.memory.approve(run, desk.project, 2, NOTE, 30)


async def test_project_ownership_is_checked_against_storage_and_current_profile(desk):
    run = await finished(desk)
    await reviewed(desk, run)
    other = desk.profiles.save(
        {
            "id": "inventory",
            "name": "Inventory",
            "root": desk.project.root,
            "retrieval_mode": "lexical",
        }
    )
    forged = run | {"request": run["request"] | {"service_id": other.id}}
    with pytest.raises(ValueError):
        desk.memory.approve(forged, other, 1, NOTE, 30)
    desk.memory.approve(run, desk.project, 1, NOTE, 30)
    assert desk.memory.recall(other, QUERY) == []
    next_profile = desk.profiles.save(desk.project, expected_version=1)
    for project in (next_profile, desk.project):
        assert desk.memory.recall(project, QUERY) == []
        with pytest.raises(ValueError):
            desk.memory.approve(run, project, 1, NOTE, 30)
    endpoint = f"/api/runs/{run['id']}/memories"
    assert (await desk.client.get(endpoint)).status_code == 409
    # The operator can still revoke an inaccessible note after re-registration.
    assert (await desk.client.delete(endpoint)).status_code == 200
    with desk.memory.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM reviewed_cases").fetchone()[0] == 0


async def test_distinct_hints_capped_and_expiry_honoured(desk):
    for index, suffix in enumerate(("a", "b", "c", "d", "d")):
        run = await finished(desk, key=f"case-{index}")
        await reviewed(desk, run)
        desk.memory.approve(run, desk.project, 1, NOTE + suffix, 30)
    hints = desk.memory.recall(desk.project, QUERY)
    assert len(set(hints)) == len(hints) == 3
    assert desk.memory.recall(desk.project, "unrelated question") == []
    with desk.memory.connection() as db:
        db.execute("UPDATE reviewed_cases SET expires_at='2000-01-01T00:00:00+00:00'")
    assert desk.memory.list_cases(desk.project) == []
    assert desk.memory.recall(desk.project, QUERY) == []


async def test_dense_fallback_and_revocation_during_inference(desk, monkeypatch):
    project = desk.profiles.save(desk.project.model_copy(update={"retrieval_mode": "hybrid"}))
    run = await finished(desk, request=REQUEST | {"project_version": project.version})
    await reviewed(desk, run)
    memory = desk.memory
    encoder = memory.encoder
    monkeypatch.setattr(encoder, "status", lambda: {"state": "ready"})
    monkeypatch.setattr(encoder, "encode", lambda texts, kind: [[1.0, 0.0]])
    memory.approve(run, project, 1, NOTE, 30)
    assert memory.recall(project, "connection pool") == [NOTE]
    with memory.connection() as db:
        db.execute("UPDATE reviewed_cases SET vector='[1]'")
    assert memory.recall(project, "connection pool") == []
    assert memory.recall(project, QUERY) == [NOTE]
    memory.approve(run, project, 1, NOTE, 30)

    def offline(texts, *, kind):
        raise EmbeddingUnavailable("optional model unavailable")

    monkeypatch.setattr(encoder, "encode", offline)
    assert memory.recall(project, QUERY) == [NOTE]

    def revoke(texts, *, kind):
        memory.forget(run["id"])
        return [[1.0, 0.0]]

    monkeypatch.setattr(encoder, "encode", revoke)
    assert memory.recall(project, QUERY) == []
