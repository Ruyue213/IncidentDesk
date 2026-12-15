"""Exercise the isolated interview app through its real HTTP, worker and probe boundaries."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from incident_desk.interview import InterviewHost
from incident_desk.projects import ProjectStore


@pytest_asyncio.fixture
async def demo(monkeypatch, tmp_path):
    private = tmp_path / "private"
    monkeypatch.setenv("INCIDENT_DESK_HOME", str(private))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "not-a-real-key")
    host = InterviewHost(lambda: None)
    async with (
        host.app.router.lifespan_context(host.app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=host.app), base_url="http://127.0.0.1"
        ) as client,
    ):
        assert not host.current.worker.settings.api_key
        assert (await client.get("/api/readiness")).json()["demo"] is True
        yield client, host
    assert not private.exists()


async def submit(client, session):
    end = datetime.now(UTC)
    request = {
        "mode": "live",
        "service_id": session["project_id"],
        "question": session["question"],
        "start": (end - timedelta(minutes=30)).isoformat(),
        "end": end.isoformat(),
    }
    return await client.post(
        "/api/runs",
        headers={"Idempotency-Key": f"demo-{session['session_id']}"},
        json=request,
    )


async def wait_status(client, path, status):
    async with asyncio.timeout(25):
        while True:
            run = (await client.get(path)).json()
            if run["status"] == status:
                return run
            assert run["status"] in {"QUEUED", "RUNNING", "WAITING_APPROVAL"}, run.get("error")
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_interview_decision_controls_file_and_business_probe(demo, decision):
    client, host = demo
    session = (await client.get("/api/demo")).json()
    assert session["health_status"] == 200
    assert not session["business_ok"] and session["distance"] == 1
    directory = host.current.worker.settings.local_dir
    project = ProjectStore(directory).get(session["project_id"])
    config = project.root / "route.json"
    response = await submit(client, session)
    assert response.status_code == 202
    path = "/api/runs/" + response.json()["id"]
    pending = await wait_status(client, path, "WAITING_APPROVAL")
    operation = pending["operation"]
    assert operation["kind"] == "service_action"
    assert operation["params"]["preview"]["path"] == "route.json"
    assert json.loads(config.read_text())["self_distance"] == 1
    assert (await client.post(path + "/verify-business", json={})).status_code == 409
    assert pending["action_receipt"] is None
    references = operation["params"]["request"]["references"]
    assert len(references) == 4
    for reference in references:
        item = (await client.get(f"{path}/evidence/{reference['id']}")).json()
        assert item["version"] == reference["version"] and reference["quote"] in item["content"]
    trace = (await client.get(path + "/retrieval")).json()
    assert trace[0]["effective_mode"] == "lexical"
    assert trace[0]["phase_counts"]["returned"] == 3
    body = {
        name: operation[name]
        for name in ("interrupt_id", "operation_id", "draft_version", "params_digest")
    }
    command = await client.post(path + "/resume", json={**body, "decision": decision})
    assert command.status_code == 202
    completed = await wait_status(client, path, "SUCCEEDED")
    assert completed["diagnosis"]["supporting_evidence"]
    assert completed["usage"]["known_cost_cny"] == 0
    approved = decision == "approve"
    if approved:
        assert completed["action_receipt"]["status"] == "SUCCEEDED"
    else:
        assert completed["action_receipt"] is None
    assert json.loads(config.read_text())["self_distance"] == (0 if approved else 1)
    assert (await client.get(path + "/verify-business")).json()["items"] == []
    observed = (await client.post(path + "/verify-business", json={})).json()
    assert observed["business_ok"] is approved
    saved = (await client.get(path + "/verify-business")).json()["items"]
    assert saved[0]["id"] == observed["items"][0]["id"]
    assert (await client.get("/api/demo")).json()["business_ok"] is approved


@pytest.mark.asyncio
async def test_reset_is_session_bound_and_retires_pending_event_stream(demo):
    client, host = demo
    session = (await client.get("/api/demo")).json()
    old_root = Path(host.current.worker.settings.local_dir).parent
    old = (await submit(client, session)).json()
    path = "/api/runs/" + old["id"]
    await wait_status(client, path, "WAITING_APPROVAL")
    frozen = asyncio.Event()

    async def watch_stream(scope, receive, send):
        async def observe(message):
            if b"operation.frozen" in message.get("body", b""):
                frozen.set()
            await send(message)

        await host.app(scope, receive, observe)

    async def read_stream():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=watch_stream), base_url=client.base_url
        ) as reader:
            return await reader.get(path + "/events/stream")

    stream = asyncio.create_task(read_stream())
    await asyncio.wait_for(frozen.wait(), timeout=5)
    reset = {"session_id": session["session_id"]}
    replies = await asyncio.gather(
        client.post("/api/demo/reset", json=reset), client.post("/api/demo/reset", json=reset)
    )
    assert sorted(reply.status_code for reply in replies) == [200, 409]
    events = await asyncio.wait_for(stream, timeout=5)
    assert events.status_code == 200 and "operation.frozen" in events.text
    current = (await client.get("/api/demo")).json()
    assert current["session_id"] != session["session_id"]
    assert not current["business_ok"] and current["distance"] == 1
    assert (await client.get("/api/runs")).json()["items"] == []
    assert (await submit(client, session)).status_code == 409
    assert (await client.get(path)).status_code == 404
    assert not old_root.exists()


@pytest.mark.asyncio
async def test_demo_blocks_non_scenario_writes_and_cross_origin_resets(demo):
    client, _ = demo
    session = (await client.get("/api/demo")).json()
    for path in ("/api/model-settings", "/api/projects/another-project"):
        assert (await client.put(path, json={})).status_code == 403
    assert (await client.post("/api/model-settings/test", json={})).status_code == 403
    assert (await submit(client, session | {"question": "请修改其他配置"})).status_code == 422
    assert (await submit(client, session | {"project_id": "other"})).status_code == 422
    result = await client.post(
        "/api/demo/reset",
        headers={"Origin": "https://example.org"},
        json={"session_id": session["session_id"]},
    )
    assert result.status_code == 403
    assert (await client.get("/api/demo")).json()["session_id"] == session["session_id"]
