"""Adaptive retrieval and resident inference contracts. No downloads or paid API calls."""

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from incident_desk.knowledge import resident
from incident_desk.knowledge.project_store import ProjectKnowledgeStore
from incident_desk.knowledge.reranker import REQUIRED_FILES, LocalCrossEncoder, RerankerUnavailable
from incident_desk.knowledge.retrieval_audit import RetrievalAudit
from incident_desk.knowledge.retrieval_config import (
    RERANKER_FINGERPRINT,
    RetrievalConfig,
)
from incident_desk.projects import ProjectProfile


class Dense:
    fingerprint = "opaque-test-vector"

    def status(self):
        return {"state": "ready"}

    def encode(self, texts, *, kind):
        return [[1.0, 0.0] for _ in texts]


class Scorer:
    fingerprint = RERANKER_FINGERPRINT

    def __init__(self):
        self.calls = []

    def status(self):
        return {"state": "ready"}

    def score(self, query, passages):
        self.calls.append((query, passages))
        return {"scores": [-9.0] * len(passages), "pair_count": len(passages)}


@pytest.fixture
def corpus(tmp_path):
    project = tmp_path / "examples"
    for service, contents in {
        "edge": ["Queue delay and retry", "Timeout in staging"],
        "edge2": ["Queue delay service_key", "Queue depth"],
    }.items():
        docs = project / "docs" / service
        docs.mkdir(parents=True)
        for index, content in enumerate(contents):
            (docs / f"note{index}.md").write_text(content)
    root = ProjectProfile(id="docs", name="Test", root=project, knowledge_paths=["docs"])
    store = ProjectKnowledgeStore(tmp_path / "state", embeddings=Dense(), reranker=Scorer())
    generation = store.ingest(root)["generation"]

    def search(query, mode="hybrid", **config):
        return store.search(
            root.id,
            generation,
            query,
            mode=mode,
            retrieval_config=RetrievalConfig(**config),
        )

    return search, store


def test_preserve_legacy_profile_digest_and_default_behavior(corpus):
    search, store = corpus
    original = dict(
        candidate_n=50,
        rerank_top_n=20,
        top_k=5,
        reranker="off",
        policy_version="retrieval-v2",
        reranker_fingerprint=RERANKER_FINGERPRINT,
    )
    assert RetrievalConfig.model_validate(original).model_dump() == original
    assert search("unrelated")["items"]
    assert not search("延迟", mode="lexical")["items"]
    assert not store.reranker.calls
    bound = RetrievalConfig(adaptive=True, path_prefix="docs/edge/")
    assert bound.policy_version == "retrieval-v3" and bound.path_prefix == "docs/edge"
    assert RetrievalConfig.model_validate_json(bound.model_dump_json()) == bound


@pytest.mark.parametrize(
    "invalid",
    [
        {"adaptive": "true"},
        {"path_prefix": "/tmp"},
        {"path_prefix": "../docs"},
        {"path_prefix": "docs//a"},
        {"path_prefix": "docs\\a"},
        {"path_prefix": "docs/\x00a"},
        {"min_evidence_coverage": -0.1},
        {"min_evidence_coverage": 1.1},
        {"min_evidence_coverage": float("nan")},
        {"min_evidence_coverage": True},
    ],
)
def test_adaptive_policy_rejects_invalid_input(invalid):
    with pytest.raises(ValidationError):
        RetrievalConfig(**invalid)


def test_path_filter_precedes_both_rankers_and_does_not_expand_into_sibling(corpus):
    search, _ = corpus
    bounded = search("queue", path_prefix="docs/edge")
    retrieval = bounded["retrieval"]
    assert retrieval["adaptive"]["filtered_chunks"] == 2
    assert retrieval["phase_counts"]["dense_scored"] == 2
    assert retrieval["phase_counts"]["lexical_matches"] == 1
    for rows in retrieval["candidates"].values():
        assert all(item["path"].startswith("docs/edge/") for item in rows)
    assert search("queue", path_prefix="docs/edge/note0.md")["items"]
    absent = search("queue", adaptive=True, path_prefix="docs/ed")
    assert absent["status"] == "complete" and absent["items"] == []
    assert absent["retrieval"]["adaptive"]["reason"] == "no_candidates"


def test_expansion_is_lexical_only_and_rerank_skips_clear_leader(corpus):
    search, store = corpus
    options = dict(adaptive=True, reranker="cross_encoder", path_prefix="docs/edge")
    result = search("延迟", mode="lexical", **options)
    assert result["items"][0]["content"] == "Queue delay and retry"
    assert result["retrieval"]["adaptive"]["rewritten"]
    assert result["retrieval"]["adaptive"]["rerank_reason"] == "single_candidate"
    result = search("延迟", **options)
    assert result["retrieval"]["adaptive"]["rerank_reason"] == "clear_leader"
    assert not store.reranker.calls
    result = search("延迟", adaptive=True, reranker="cross_encoder")
    assert result["retrieval"]["adaptive"]["rerank_reason"] == "ambiguous"
    assert len(store.reranker.calls) == 1
    assert store.reranker.calls[0][0] == "延迟"


def test_abstention_reasons_and_redacted_audit(corpus, tmp_path):
    search, _ = corpus
    for query, reason in [
        ("uniqueUnseenKeyword", "below_threshold"),
        ("如何排查", "no_query_terms"),
        ("queue delay unknown_keyword", "missing_identifier"),
    ]:
        batch = search(query, adaptive=True)
        retrieval = batch["retrieval"]
        assert batch["status"] == "complete" and not batch["items"] and not retrieval["hits"]
        assert retrieval["adaptive"]["abstained"] and retrieval["adaptive"]["reason"] == reason
        assert retrieval["candidates"]["before_rerank"]
        record = RetrievalAudit(tmp_path).record("question", query, batch)
        assert record["adaptive"] == retrieval["adaptive"]
        assert query not in json.dumps(record, ensure_ascii=False)
    query = "queue unrelated"
    assert search(query, adaptive=True, min_evidence_coverage=0.5)["items"]
    assert not search(query, adaptive=True, min_evidence_coverage=0.51)["items"]


def test_adaptive_fallback_rechecks_evidence_and_never_hides_degradation(corpus, monkeypatch):
    search, store = corpus

    def fail(*args):
        raise RerankerUnavailable("reranker_timeout", "Timeout")

    monkeypatch.setattr(store.reranker, "score", fail)
    fallback = search("queue", adaptive=True, reranker="cross_encoder")
    assert fallback["status"] == "degraded"
    assert fallback["items"] == search("queue", adaptive=True)["items"]
    weak = search("unrelated", adaptive=True, reranker="cross_encoder")
    assert weak["status"] == "degraded" and not weak["items"]
    assert weak["retrieval"]["adaptive"]["abstained"]
    assert weak["retrieval"]["reranker"]["error"]["code"] == "reranker_timeout"


# Framed local test worker, no torch or model weights required.
WORKER = """
import hashlib, json, os, sys, time
assert os.environ.get("HF_HUB_OFFLINE") == "1"
assert "DEEPSEEK_API_KEY" not in os.environ
for line in sys.stdin.buffer:
    body = json.loads(line)
    key = body["query"]
    if key == "block":
        time.sleep(30)
    if key == "die":
        sys.exit(1)
    if key == "huge":
        print("x" * 65537, flush=True)
        continue
    digest = hashlib.sha256(line[:-1]).hexdigest()
    scores = [float(len(key)) for text in body["passages"]]
    if key == "nan":
        scores = [float("nan")]
    result = dict(input_sha256=digest if key != "mismatch" else "", scores=scores)
    print(json.dumps(result), flush=True)
"""


@pytest.fixture
def process(tmp_path, monkeypatch):
    model = LocalCrossEncoder(tmp_path, timeout_seconds=2)
    model.path.mkdir(parents=True)
    for filename in (*REQUIRED_FILES, "incidentdesk-reranker.json"):
        (model.path / filename).write_text("fake")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(LocalCrossEncoder, "status", lambda self: {"state": "ready"})
    monkeypatch.setattr(LocalCrossEncoder, "_command", lambda self: [sys.executable, "-c", WORKER])
    # Ensure a specific test never acts on a real or another test's resident worker.
    service = resident.Resident()
    monkeypatch.setattr(resident, "resident", service)
    try:
        yield model, service
    finally:
        service.close()


def test_worker_reuse_across_instances_and_integrity_change(process):
    model, service = process
    assert not model.score_resident("one", ["abc"])["resident_reused"]
    original = service.process
    second = LocalCrossEncoder(model.local_dir, timeout_seconds=2)
    result = second.score_resident("two-two", ["xyz" * 1200] * 100)
    assert result["resident_reused"] and result["scores"] == [7.0] * 100
    assert service.process is original
    (model.path / REQUIRED_FILES[0]).write_text("changed")
    assert not model.score_resident("new", ["one"])["resident_reused"]
    assert original.poll() is not None and service.process is not original


@pytest.mark.parametrize(
    "query, code",
    [
        ("mismatch", "invalid_worker_output"),
        ("nan", "invalid_scores"),
        ("die", "worker_failed"),
        ("huge", "invalid_worker_output"),
        ("block", "reranker_timeout"),
    ],
)
def test_worker_is_discarded_and_later_recreated(process, query, code):
    model, service = process
    model.score_resident("ready", ["x"])
    old = service.process
    model.timeout_seconds = 0.25
    with pytest.raises(RerankerUnavailable) as exc:
        model.score_resident(query, ["x"])
    assert exc.value.code == code
    assert old.poll() is not None and service.process is None
    model.timeout_seconds = 2
    assert not model.score_resident("new", ["y"])["resident_reused"]


def test_bounded_queue_and_cancellation_do_not_cross_assign_results(process):
    model, service = process
    cancel = threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        blocked = pool.submit(model.score_resident, "block", ["p"], cancel_event=cancel)
        until = time.monotonic() + 1
        while service.process is None and time.monotonic() < until:
            time.sleep(0.01)
        assert service.process is not None
        waiting = pool.submit(model.score_resident, "good", ["q"])
        cancel.set()
        with pytest.raises(RerankerUnavailable) as exc:
            blocked.result(3)
        assert exc.value.code == "reranker_cancelled"
        assert waiting.result(3)["scores"] == [4.0]
    for _ in range(resident.MAX_PENDING):
        assert service.slots.acquire(blocking=False)
    with pytest.raises(RerankerUnavailable) as exc:
        model.score_resident("full", ["q"])
    assert exc.value.code == "reranker_busy"


def test_idle_timer_reaps_resident(process, monkeypatch):
    model, service = process
    monkeypatch.setattr(resident, "IDLE_SECONDS", 0.1)
    model.score_resident("ready", ["x"])
    worker = service.process
    service.timer.join(2)
    assert worker.poll() is not None and service.process is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_task", [True, False])
async def test_api_disconnect_signals_search_worker_and_waits_for_cleanup(
    tmp_path, monkeypatch, cancel_task
):
    import asyncio

    import httpx
    from fastapi import FastAPI, Request

    from incident_desk.api.knowledge import create_knowledge_router
    from incident_desk.projects import ProjectStore
    from incident_desk.settings import Settings

    async def disconnected(_request):
        return not cancel_task

    monkeypatch.setattr(Request, "is_disconnected", disconnected)
    settings = Settings(_env_file=None, api_key=None, local_dir=tmp_path / "state")
    projects = ProjectStore(settings.local_dir)
    projects.save({"id": "demo", "name": "test", "root": str(tmp_path)})
    store = ProjectKnowledgeStore(settings.local_dir)
    started, finished = threading.Event(), threading.Event()

    def search(*_, cancel_event, **kw):
        started.set()
        assert cancel_event.wait(timeout=3)
        finished.set()
        return {"items": []}

    monkeypatch.setattr(store, "search", search)
    app = FastAPI()
    app.include_router(create_knowledge_router(settings, projects, store))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.post(
                "/api/projects/demo/knowledge/search",
                json={"query": "queue", "generation": "0" * 64},
            )
        )
        assert await asyncio.to_thread(started.wait, 2)
        if cancel_task:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task).status_code == 499
        assert finished.is_set()


@pytest.mark.asyncio
async def test_adaptive_preview_exposes_only_admitted_text(tmp_path):
    import httpx
    from fastapi import FastAPI

    from incident_desk.api.knowledge import create_knowledge_router
    from incident_desk.projects import ProjectStore
    from incident_desk.settings import Settings

    (tmp_path / "note.md").write_text("Queue details. Sensitive candidate text.")
    settings = Settings(_env_file=None, api_key=None, local_dir=tmp_path / "state")
    projects = ProjectStore(settings.local_dir)
    project = projects.save(
        {
            "id": "test",
            "name": "Example",
            "root": str(tmp_path),
            "knowledge_paths": ["note.md"],
            "retrieval_config": {"adaptive": True},
        }
    )
    store = ProjectKnowledgeStore(settings.local_dir)
    store.ingest(project, embed=False)
    app = FastAPI()
    app.include_router(create_knowledge_router(settings, projects, store))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for query, abstain in (("queue charging downstream account", True), ("queue", False)):
            response = await client.post(
                "/api/projects/test/knowledge/search",
                json={"query": query, "mode": "lexical", "project_version": project.version},
            )
            assert response.status_code == 200
            data = response.json()
            assert data["retrieval"]["adaptive"]["abstained"] is abstain
            assert len(data["retrieval"]["candidates"]["before_rerank"]) == 1
            assert "Sensitive candidate text" not in json.dumps(data["retrieval"])
            assert response.text.count("Sensitive candidate text") == int(not abstain)


@pytest.mark.asyncio
async def test_no_answer_never_persists_or_exposes_candidate_text_to_model(tmp_path):
    from datetime import UTC, datetime, timedelta

    from incident_desk.agent.diagnostics import DiagnosticSession
    from incident_desk.projects import ProjectStore
    from incident_desk.schemas import RunInput
    from incident_desk.settings import Settings

    (tmp_path / "runbook.md").write_text("Queue details. Sensitive candidate text.")
    settings = Settings(_env_file=None, api_key=None, local_dir=tmp_path / "state")
    project = ProjectStore(settings.local_dir).save(
        {
            "id": "test",
            "name": "Example",
            "root": str(tmp_path),
            "knowledge_paths": ["runbook.md"],
            "retrieval_config": {"adaptive": True},
        }
    )
    generation = ProjectKnowledgeStore(settings.local_dir).ingest(project, embed=False)[
        "generation"
    ]
    now = datetime.now(UTC)
    request = RunInput(
        mode="live",
        service_id="test",
        project_version=project.version,
        knowledge_generation=generation,
        retrieval_mode="lexical",
        retrieval_config=project.retrieval_config,
        question="Which record explains this alert?",
        start=now - timedelta(minutes=3),
        end=now,
    )
    session = DiagnosticSession(settings, "test-abstain", request)
    tool = next(t for t in session.live_tools() if t.name == "search_knowledge")
    result = await tool.ainvoke({"query": "queue charging downstream account"})
    trace = RetrievalAudit(settings.local_dir).for_run("test-abstain")[0]
    assert trace["adaptive"]["abstained"]
    assert len(trace["candidates"]["before_rerank"]) == 1
    assert not result["items"] and not session.snapshots
    assert "candidates" not in result["retrieval"]
    assert "Sensitive candidate text" not in json.dumps([result, trace])
