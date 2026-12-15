"""Loopback API, stdio MCP interoperability and payload-boundary checks. No worker or LLM."""

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import uvicorn

from incident_desk.api import create_app
from incident_desk.extensions.bridge import MAX_HTTP_BYTES, BridgeError, Options, Workspace
from incident_desk.knowledge.project_store import ProjectKnowledgeStore
from incident_desk.projects import ProjectStore
from incident_desk.settings import Settings


@pytest_asyncio.fixture
async def endpoint(tmp_path):
    settings = Settings(_env_file=None, api_key=None, local_dir=tmp_path / "state")
    root = tmp_path / "project"
    root.mkdir()
    (root / "guide.md").write_text("Check latency when pool unavailable. NEVER_FORWARD_ME")
    projects = ProjectStore(settings.local_dir)
    project = projects.save(
        {"id": "inventory", "name": "Private", "root": root, "knowledge_paths": ["guide.md"]}
    )
    ProjectKnowledgeStore(settings.local_dir).ingest(project, embed=False)
    app = create_app(settings)
    async with _listen(app) as port:
        yield port, app.state.repository, projects


@asynccontextmanager
async def _listen(app, *, lifespan="on"):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(
                app, interface="asgi3", log_level="warning", ws="none", lifespan=lifespan
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail("API failed to start")
                    await asyncio.sleep(0.025)
            yield sock.getsockname()[1]
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=5)


def test_operator_bindings_are_closed():
    for overrides in [
        {"project": "../foreign"},
        {"url": "http://localhost"},
        {"port": 1},
        {"metric": "arbitrary"},
        {"metrics_port": 2345},
        {"peer_port": 2345, "peer_tool": "probe"},
        {"peer_port": 2345, "peer_tool": "../shell", "peer_field": "fail"},
        {"allow_diagnosis": "pool"},
        {"allow_diagnosis": "auto", "project_version": 1, "end": datetime.now(UTC)},
        {"allow_diagnosis": "pool", "project_version": 1, "end": "2026-01-01T10:00:00"},
    ]:
        with pytest.raises(ValueError):
            Options.model_validate({"port": 18901, "project": "inventory"} | overrides)


@pytest.mark.asyncio
async def test_read_only_no_dynamic_targets_and_no_project_leaks(endpoint):
    port, repo, _ = endpoint
    view = Workspace(Options(project="inventory", port=port))
    assert (await view.call("status", {}))["index_available"]
    for tool, args in [
        ("status", {"url": "http://127.0.0.1:1234/other"}),
        ("knowledge", {"query": "x" * 201}),
        ("knowledge", {"query": "pool", "project": "other"}),
        ("run", {"run_id": "../service"}),
        ("run", {"run_id": str(uuid4())}),
        ("diagnose", {}),
        ("metric", {}),
        ("resume", {}),
    ]:
        with pytest.raises(BridgeError):
            await view.call(tool, args)
    assert await repo.list_runs() == []


@pytest.mark.asyncio
async def test_external_mcp_accepts_only_one_read_only_numeric_field():
    pytest.importorskip("mcp")
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    from incident_desk.extensions.protocol import call

    peer = Server("custom-observations")
    called = []

    @peer.list_tools()
    async def catalog():
        return [
            types.Tool(
                name=name,
                inputSchema={"type": "object", "properties": {}},
                annotations=types.ToolAnnotations(readOnlyHint=read_only),
            )
            for name, read_only in (("observe", True), ("restart", False))
        ]

    @peer.call_tool()
    async def read(name, arguments):
        called.append((name, arguments))
        return {"latency_ms": 34.5, "secret": "NEVER_FORWARD_ME"}

    manager = StreamableHTTPSessionManager(app=peer, json_response=True, stateless=True)
    async with manager.run(), _listen(manager.handle_request, lifespan="off") as port:
        config = dict(project="inventory", port=18888, peer_port=port, peer_field="latency_ms")
        options = Options(**config, peer_tool="observe")
        assert await call(options, "observation", {}) == {"value": 34.5}
        with pytest.raises(BridgeError):
            await Workspace(Options(**config, peer_tool="restart")).call("observation", {})
        assert called == [("observe", {})]


@pytest.mark.asyncio
async def test_explicit_diagnosis_is_idempotent_project_scoped_and_read_only(endpoint):
    port, repo, projects = endpoint
    view = Workspace(
        Options(
            project="inventory",
            port=port,
            allow_diagnosis="latency",
            end=datetime.now(UTC),
            project_version=1,
        )
    )
    with pytest.raises(BridgeError):
        await view.call("diagnose", {"action_scope": "propose"})
    approved = await view.call("diagnose", {})
    assert approved["status"] == "QUEUED"
    assert await view.call("diagnose", {}) == approved
    assert len(await repo.list_runs()) == 1
    run_id = approved["run_id"]
    bound = (await repo.get_run(run_id))["request"]
    assert bound["skill_id"] == "latency" and bound["strategy"] == "adaptive"
    assert bound["action_scope"] == "read_only" and bound["project_version"] == 1
    assert await view.call("run", {"run_id": run_id}) == approved
    other = Workspace(Options(project="other", port=port))
    with pytest.raises(BridgeError):
        await other.call("run", {"run_id": run_id})
    projects.save(projects.get("inventory"), expected_version=1)
    with pytest.raises(BridgeError, match="binding changed"):
        await view.call("diagnose", {})


@pytest.mark.asyncio
async def test_diagnosis_rewording_cannot_reauthorize_a_paid_task(endpoint, monkeypatch):
    from incident_desk.extensions import bridge

    port, repo, _ = endpoint
    end = datetime(2026, 12, 14, 12, tzinfo=UTC)
    settings = dict(project="inventory", port=port, allow_diagnosis="latency", project_version=1)
    approved = await Workspace(Options(**settings, end=end)).call("diagnose", {})
    same_window = Options(**settings, end=end.astimezone(timezone(timedelta(hours=8))))
    assert await Workspace(same_window).call("diagnose", {}) == approved

    original = bridge.select_skill("", "latency")
    updated = replace(original, title="响应耗时回归", goal="对照负载并检查排队情况。")
    monkeypatch.setattr(bridge, "select_skill", lambda *_: updated)
    with pytest.raises(BridgeError, match="refused"):
        await Workspace(same_window).call("diagnose", {})
    assert len(await repo.list_runs()) == 1

    later = Options(**settings, end=end + timedelta(minutes=30))
    second = await Workspace(later).call("diagnose", {})
    assert second["run_id"] != approved["run_id"]


@pytest.mark.asyncio
async def test_outbound_response_limits_fail_closed(monkeypatch):
    from incident_desk.extensions import bridge

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"# HELP private\n"
            yield b"x" * MAX_HTTP_BYTES

    attempts = []

    def respond(request):
        attempts.append(request.url)
        if len(attempts) == 1:
            return httpx.Response(302, headers={"location": "http://example.com"})
        if len(attempts) == 2:
            return httpx.Response(200, stream=Body())
        return httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Body())

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        bridge.httpx,
        "AsyncClient",
        lambda **kw: factory(transport=httpx.MockTransport(respond), **kw),
    )
    view = Workspace(
        Options(
            project="inventory",
            port=18888,
            metric="test_metric",
            metrics_port=18999,
        )
    )
    for _ in range(3):
        with pytest.raises(BridgeError):
            await view.call("metric", {})
    assert [str(url) for url in attempts] == ["http://127.0.0.1:18999/metrics"] * 3


@pytest.mark.asyncio
async def test_mcp_stdio_against_real_loopback_api(endpoint):
    pytest.importorskip("mcp")
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    from incident_desk.extensions.protocol import call, launch_params

    port, repo, _ = endpoint
    options = Options(
        project="inventory", port=port, metrics_port=port, metric="incidentdesk_queue_capacity"
    )
    status = await call(options, "status", {})
    assert status == {
        "worker_ready": False,
        "demo": False,
        "project_version": 1,
        "index_available": True,
    }
    async with (
        asyncio.timeout(20),
        stdio_client(launch_params(options)) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        tools = (await session.list_tools()).tools
        assert {tool.name for tool in tools} == {"status", "knowledge", "run", "metric"}
        assert all(tool.annotations.readOnlyHint for tool in tools)
        assert (await session.call_tool("diagnose", {})).isError
        assert (await session.call_tool("status", {"path": "/secrets"})).isError
        metric = await session.call_tool("metric", {})
        assert metric.structuredContent["min"] > 0 and metric.structuredContent["series"] == 1
        search = await session.call_tool("knowledge", {"query": "pool"})
        assert not search.isError and search.structuredContent["matches"]
        assert "NEVER_FORWARD_ME" not in json.dumps(search.model_dump())
    assert await repo.list_runs() == []
