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


def base(run):
    return f"/api/runs/{run['id']}/memories"


async def center(desk, run):
    reply = await desk.client.get(base(run) + "/center")
    assert reply.status_code == 200, reply.text
    return reply.json()


async def save_structured(desk, key, note=NOTE):
    run = await finished(desk, key)
    assert (await center(desk, run))["draft"] is None
    await reviewed(desk, run)
    body = (await center(desk, run))["draft"]
    body["note"] = note
    body["fields"]["cause"] = "容量耗尽"
    body["fields"]["signals"] = "private-account"
    assert (await desk.client.post(base(run), json=body)).status_code == 200
    return run


async def test_center_local_extraction_cas_and_provenance(desk):
    run = await save_structured(desk, "one")
    data = await center(desk, run)
    assert data["mode"] == "off" and not data["audit"]
    assert data["layers"]["working"] == 1 and data["layers"]["episodes"] == 1
    assert len(data["layers"]["skills"]) == 7
    [item] = data["items"]
    assert item["fields"]["signals"] == "[REDACTED]"
    assert item["fields"]["symptoms"] == QUERY and item["note"] == NOTE
    for private in (
        "private-account",
        "private-review",
        "private-operator",
        "private-business-result",
    ):
        assert private not in str(data)
    body = {"note": "更新后的案例笔记", "revision": 1}
    assert (await desk.client.post(base(run), json=body)).status_code == 409
    body["expected_token"] = item["token"]
    assert (await desk.client.post(base(run), json=body)).status_code == 200
    assert (await desk.client.post(base(run), json=body)).status_code == 409
    assert (await desk.client.delete(base(run), params={"token": item["token"]})).status_code == 409
    assert (await center(desk, run))["items"][0]["note"] == body["note"]


def edge(left, right, kind):
    return dict(
        source=left["run_id"],
        target=right["run_id"],
        source_token=left["token"],
        target_token=right["token"],
        kind=kind,
    )


@pytest.mark.parametrize(
    ("kind", "state"),
    [("conflict", "conflict"), ("supersede", "superseded"), ("duplicate", "merged")],
)
async def test_relationship_cas_clear_and_no_implicit_reactivation(desk, kind, state):
    b = await save_structured(desk, "b", NOTE + " 乙")
    a = await save_structured(desk, "a", NOTE + " 甲")
    url = base(a) + "/relation"
    data = await center(desk, a)
    assert len(data["layers"]["patterns"]) == 1 and data["suggestions"]
    left, right = data["items"]
    assert left["run_id"] == a["id"]
    body = edge(left, right, kind)
    assert (await desk.client.post(url, json=body)).status_code == 200
    data = await center(desk, a)
    assert data["items"][1]["state"] == state
    assert desk.memory.recall(desk.project, QUERY) == ([] if kind == "conflict" else [NOTE + " 甲"])
    for edit in ("clear", "complement"):
        assert (await desk.client.post(url, json=body | {"kind": edit})).status_code == 409
    release = body | {"kind": "clear", "expected_relation": data["relations"][0]["decision_token"]}
    assert (await desk.client.post(url, json=release)).status_code == 200
    assert len(desk.memory.recall(desk.project, QUERY)) == 2
    assert (await desk.client.post(url, json=body)).status_code == 200
    assert (await desk.client.post(url, json=release)).status_code == 409
    assert (await desk.client.delete(base(a))).status_code == 200
    assert not desk.memory.recall(desk.project, QUERY)
    assert (await center(desk, b))["items"][0]["state"] == state
    assert (
        await desk.client.post(
            base(b), json={"revision": 1, "expected_token": right["token"], "note": NOTE}
        )
    ).status_code == 200
    assert desk.memory.recall(desk.project, QUERY) == [NOTE]


async def test_recall_feedback_and_consent_bound_to_frozen_hit(desk):
    old = await save_structured(desk, "source")
    with pytest.raises(ValueError, match="explicit"):
        RunInput.model_validate(REQUEST | {"memory_experimental": True})
    run, _ = await desk.repo.create_run(REQUEST | {"use_memory": True}, "consumer")
    get = desk.memory.recall
    assert get(desk.project, QUERY, run_id=run["id"], experimental=True) == []
    assert get(desk.project, QUERY, run_id=run["id"]) == [NOTE]
    data = await center(desk, run)
    [hit] = data["audit"]
    assert hit["adjustment"] == 0 and hit["source"] == old["id"]
    url = base(run) + "/feedback"
    body = {k: hit[k] for k in ("source", "token")} | {"feedback": "helpful"}
    assert (await desk.client.post(url, json=body)).status_code == 409
    await desk.repo.transition(run["id"], "SUCCEEDED", diagnosis={"summary": "checked"})
    assert (await desk.client.post(base(old) + "/feedback", json=body)).status_code == 409
    for verdict in ("misleading", "helpful", "helpful"):
        assert (await desk.client.post(url, json=body | {"feedback": verdict})).status_code == 200
    [item] = (await center(desk, run))["items"]
    assert (item["helpful"], item["harmful"]) == (1, 0)
    newer = await finished(
        desk, "experimental", REQUEST | {"use_memory": True, "memory_experimental": True}
    )
    assert get(desk.project, QUERY, run_id=newer["id"], experimental=True) == [NOTE]
    assert (await center(desk, newer))["audit"][0]["adjustment"] > 0
    desk.memory.forget(old["id"])
    await save_structured(desk, "identical")
    assert get(desk.project, QUERY, run_id=run["id"]) == []
    assert not (await center(desk, run))["audit"][0]["available"]
    assert (await desk.client.post(url, json=body)).status_code == 409
    with desk.memory.connection() as db:
        assert NOTE not in str([tuple(r) for r in db.execute("SELECT * FROM case_hits")])


async def test_revocation_during_approval_rechecks_actual_graph_input(desk):
    import json

    from incident_desk.worker.runtime import Worker
    from tests.test_live_runtime import LiveActionModel

    calls = []

    class Inspect(LiveActionModel):
        async def _agenerate(self, messages, **kwargs):
            human = next(m for m in messages if m.type == "human")
            calls.append(json.loads(human.content).get("case_hints", []))
            reply = await super()._agenerate(messages, **kwargs)
            tool = reply.generations[0].message.tool_calls[0]
            if tool["name"] == "propose_service_action":
                tool["args"]["references"].append(
                    {"id": "metric", "version": "1", "quote": "queue full"}
                )
            return reply

    (desk.project.root / "server.conf").write_text("queue=8\n")
    project = desk.profiles.save(desk.project.model_copy(update={"config_files": ["server.conf"]}))
    request = REQUEST | {"project_version": project.version}
    old = await finished(desk, "old", request)
    await reviewed(desk, old)
    desk.memory.approve(old, project, 1, NOTE, 30)
    run, _ = await desk.repo.create_run(
        request | {"action_scope": "propose", "use_memory": True}, "real"
    )
    await desk.repo.save_evidence(
        run["id"], {"id": "metric", "version": "1", "source": "metrics", "content": "queue full"}
    )
    await Worker(desk.settings, model_factory=lambda *_: Inspect()).run(once=True)
    waiting = await desk.repo.get_run(run["id"])
    assert waiting["status"] == "WAITING_APPROVAL", waiting["error"]
    assert calls == [[NOTE], [NOTE]]
    desk.memory.forget(old["id"])
    op = waiting["operation"]
    await desk.repo.decide(
        run["id"], op["interrupt_id"], op["id"], op["draft_version"], op["params_digest"], "reject"
    )
    await Worker(desk.settings, model_factory=lambda *_: Inspect()).run(once=True)
    assert (await desk.repo.get_run(run["id"]))["status"] == "SUCCEEDED"
    assert calls[2:] == [[]]


async def test_upgrade_legacy_table_over_100_with_bounded_read_count(desk):
    """Exercise a real nine-column installation without an export or a backfill."""
    from incident_desk.agent.memory_store import snapshot

    first = await finished(desk)
    await reviewed(desk, first)
    with OutcomeStore(desk.settings.app_db)._connect() as db:
        db.execute("""CREATE TABLE reviewed_cases (
          run_id TEXT PRIMARY KEY REFERENCES runs(id),project TEXT NOT NULL,
          project_version INTEGER NOT NULL,revision INTEGER NOT NULL,note TEXT NOT NULL,
          expires_at TEXT NOT NULL,created_at TEXT NOT NULL,vector BLOB,fingerprint TEXT)""")
        db.execute(
            """INSERT INTO reviewed_cases VALUES(?,?,?,?,?,
              '2999-01-01T00:00:00+00:00','2020-01-01T00:00:00+00:00',NULL,NULL)""",
            (first["id"], desk.project.id, desk.project.version, 1, NOTE),
        )
    for n in range(100):
        newer = await finished(desk, str(n))
        await reviewed(desk, newer)
        desk.memory.approve(newer, desk.project, 1, f"unrelated migration #{n}", 30)
    with desk.memory.connection() as db:
        sql = []
        db.set_trace_callback(sql.append)
        items, _ = snapshot(db, desk.project)
        db.set_trace_callback(None)
    assert len(items) == 101 and items[first["id"]]["fields"] is None
    assert len(sql) <= 6
    assert desk.memory.recall(desk.project, QUERY) == [NOTE]
    await reviewed(desk, first, revision=1, diagnosis_assessment="rejected")
    assert desk.memory.recall(desk.project, QUERY) == []


async def test_concurrent_relation_review_and_latest_probe_failure(desk):
    import asyncio

    first = await save_structured(desk, "source")
    second = await save_structured(desk, "other", NOTE + " 更多")
    a, b = (await center(desk, second))["items"]
    endpoint = base(second) + "/relation"
    results = await asyncio.gather(
        *(desk.client.post(endpoint, json=edge(a, b, kind)) for kind in ("conflict", "supersede"))
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    await desk.repo.save_evidence(
        second["id"],
        CHECK
        | {
            "id": "newest",
            "collected_at": "2026-11-01T02:03:00Z",
            "provenance": {"purpose": "operator_outcome_verification", "business_ok": False},
        },
    )
    data = await center(desk, first)
    assert len(data["items"]) == 1 and not data["relations"]
    assert not desk.memory.recall(desk.project, QUERY)
    assert (await center(desk, second))["draft"] is None
