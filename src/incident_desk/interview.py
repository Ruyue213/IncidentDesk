"""Disposable loopback installation for an operator-driven RouteLab investigation."""

import asyncio
import json
import re
import socket
import tempfile
import threading
import uuid
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
from fastapi import APIRouter, FastAPI, HTTPException

from incident_desk.agent.interview_model import (
    CONFIG_FILE,
    FAULTY_CONFIG,
    PROJECT_ID,
    QUESTION,
    RULE,
    make_interview_model,
)
from incident_desk.api.app import create_app
from incident_desk.knowledge.embeddings import LocalEmbeddings
from incident_desk.knowledge.project_store import ProjectKnowledgeStore
from incident_desk.knowledge.reranker import LocalCrossEncoder
from incident_desk.projects import ProjectStore
from incident_desk.runtime_status import read_runtime_status
from incident_desk.schemas import StrictModel
from incident_desk.settings import Settings
from incident_desk.worker.runtime import Worker

QUERY = {"type": "dist", "a": 1, "b": 1}
RUNBOOKS = {
    "self-distance": (
        f"# 同节点距离异常\n{RULE}。检查 route.json 的 self_distance。"
        "服务逐次读取配置。修改前核对原文件和审批摘要，写入后用同一请求复验。"
    ),
    "availability": (
        "# 可用性检查\n健康接口仅检查进程。即使 HTTP 200，也需检查最短距离的业务断言。"
    ),
    "timeout": (
        "# 查询超时排查\n检查队列和超时日志。若最短距离接口及时返回错误值，应核对业务规则。"
    ),
    "unreachable": "# 无法到达\n不同节点间不存在可达路径时，最短距离为 -1。",
    "recheck": "# 变更复验\n逐次保存配置修改回执和探针结果，记录仍有异常的业务请求。",
}


class SessionInput(StrictModel):
    session_id: str


class LocalService(ThreadingHTTPServer):
    def server_bind(self):
        # ThreadingHTTPServer would otherwise look up the host name via DNS.
        socket.socket.bind(self.socket, self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = self.server_address


@contextmanager
def route_service(config: Path):
    """A real disposable HTTP target. Its only state is the registered JSON file."""

    class Handler(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *_args):
            pass

        def respond(self, data):
            raw = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path != "/healthz":
                return self.send_error(404)
            self.respond({"status": "ok", "service": "RouteLab"})

        def do_POST(self):
            if self.path != "/query":
                return self.send_error(404)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 256 or json.loads(self.rfile.read(size)) != QUERY:
                    return self.send_error(400)
            except ValueError:
                return self.send_error(400)
            self.respond({"distance": json.loads(config.read_text())["self_distance"]})

    with LocalService(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def prepare_project(settings, url, project_dir, model_home):
    # Reuse only the two known, pinned model directories. The app never loads an
    # existing project/profile, .env, checkpoint, credential, cache DB or log.
    for model in (LocalEmbeddings, LocalCrossEncoder):
        if model_home is None:
            continue
        source = model(model_home)
        if source.status()["state"] == "ready":
            destination = model(settings.local_dir).path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.symlink_to(source.path.resolve(), target_is_directory=True)
    store = ProjectKnowledgeStore(settings.local_dir)
    dense = store.embeddings.status()["state"] == "ready"
    rerank = store.reranker.status()["state"] == "ready"
    docs = project_dir / "runbooks"
    docs.mkdir()
    for name, content in RUNBOOKS.items():
        (docs / f"{name}.md").write_text(content)
    project = ProjectStore(settings.local_dir).save(
        {
            "id": PROJECT_ID,
            "name": "RouteLab",
            "root": project_dir,
            "health_url": f"{url}/healthz",
            "history_enabled": False,
            "config_files": [CONFIG_FILE],
            "knowledge_paths": ["runbooks"],
            "retrieval_mode": "hybrid" if dense else "lexical",
            "retrieval_config": {
                "candidate_n": 5,
                "rerank_top_n": 5,
                "top_k": 3,
                "reranker": "cross_encoder" if rerank else "off",
            },
            "business_probe": {
                "method": "POST",
                "path": "/query",
                "body": QUERY,
                "expected_json": {"distance": 0},
            },
        }
    )
    store.ingest(project, embed=dense)


class InterviewSession:
    def __init__(self, host):
        self.host = host
        self.id = uuid.uuid4().hex
        self.router = APIRouter(prefix="/api/demo")
        self.router.add_api_route("", self.status, methods=["GET"])
        self.router.add_api_route("/reset", self.reset, methods=["POST"])
        self.router.add_api_route("/stop", self.stop, methods=["POST"])
        self.requests = 0
        self.retired = False
        self.resources = AsyncExitStack()

    async def start(self):
        root = Path(self.resources.enter_context(tempfile.TemporaryDirectory(prefix="routelab-")))
        project = root / "target"
        project.mkdir()
        config = project / CONFIG_FILE
        config.write_text(FAULTY_CONFIG)
        self.url = self.resources.enter_context(route_service(config))
        settings = Settings(
            _env_file=None,
            api_key=None,
            local_dir=root / "state",
            worker_concurrency=1,
            model="routelab-offline-script-v1",
        )
        await asyncio.to_thread(prepare_project, settings, self.url, project, self.host.model_home)
        self.app = create_app(settings, demo=self)
        await self.resources.enter_async_context(self.app.router.lifespan_context(self.app))
        self.worker = Worker(settings, model_factory=make_interview_model)
        self.task = asyncio.create_task(self.worker.run())
        self.resources.push_async_callback(self.stop_worker)
        async with asyncio.timeout(15):
            while read_runtime_status(settings)["status"] != "ready":
                if self.task.done():
                    await self.task
                    raise RuntimeError("The demo worker exited during startup")
                await asyncio.sleep(0.05)

    async def stop_worker(self):
        self.worker.request_stop()
        await self.task

    @staticmethod
    def allows_write(request):
        return request.method == "POST" and (
            request.url.path in {"/api/runs", "/api/demo/reset", "/api/demo/stop"}
            or re.fullmatch(
                r"/api/runs/[0-9a-f-]+/(resume|cancel|verify-business|outcome)", request.url.path
            )
        )

    def validate_submission(self, body, key):
        if self.retired or key != f"demo-{self.id}":
            raise HTTPException(409, "The interview session changed. Reload the workbench.")
        if (
            body.mode != "live"
            or body.service_id != PROJECT_ID
            or body.question != QUESTION
            or body.parent_run_id is not None
            or body.retrieval_mode is not None
            or body.action_scope == "read_only"
            or body.strategy != "agent"
            or body.use_memory
            or body.skill_id != "auto"
        ):
            raise HTTPException(422, "Submit the fixed RouteLab scenario")

    async def status(self):
        try:
            async with httpx.AsyncClient(base_url=self.url, timeout=2, trust_env=False) as client:
                health = await client.get("/healthz")
                probe = await client.post("/query", json=QUERY)
                distance = probe.json()["distance"]
        except (httpx.HTTPError, ValueError, KeyError) as error:
            raise HTTPException(503, "RouteLab is unavailable") from error
        return {
            "enabled": True,
            "session_id": self.id,
            "project_id": PROJECT_ID,
            "project_name": "RouteLab",
            "question": QUESTION,
            "health_status": health.status_code,
            "business_ok": probe.status_code == 200 and distance == 0,
            "expected_distance": 0,
            "distance": distance,
        }

    def check_session(self, body):
        if self.retired or self.host.current is not self or body.session_id != self.id:
            raise HTTPException(409, "The session has already changed. Reload the workbench.")

    async def reset(self, body: SessionInput):
        async with self.host.lock:
            self.check_session(body)
            return await self.host.replace()

    async def stop(self, body: SessionInput):
        async with self.host.lock:
            self.check_session(body)
            self.host.request_stop()
            return {"stopping": True}


class InterviewHost:
    """Switch complete installations atomically and retire old SSE clients on reset."""

    def __init__(self, request_stop, model_home=None):
        self.current = None
        self.lock = asyncio.Lock()
        self.request_stop = request_stop
        self.model_home = model_home
        self.app = FastAPI(lifespan=self.lifespan, docs_url=None, redoc_url=None, openapi_url=None)
        self.app.mount("/", self.dispatch)

    @asynccontextmanager
    async def lifespan(self, _app):
        await self.replace()
        try:
            yield
        finally:
            await self.current.resources.aclose()

    async def replace(self):
        session = InterviewSession(self)
        try:
            await session.start()
            status = await session.status()
            if status["health_status"] != 200 or status["distance"] != 1:
                raise RuntimeError("RouteLab did not start in the expected failure state")
        except BaseException:
            await session.resources.aclose()
            raise
        previous, self.current = self.current, session
        if previous is not None:
            previous.retired = True
            previous.worker.request_stop()
            # The old installation stays alive through the outgoing reset response
            # and any active requests. The final old request releases it in dispatch.
        return status

    async def dispatch(self, scope, receive, send):
        session = self.current
        session.requests += 1
        try:
            await session.app(scope, receive, send)
        finally:
            session.requests -= 1
            if session.retired and not session.requests:
                await session.resources.aclose()
