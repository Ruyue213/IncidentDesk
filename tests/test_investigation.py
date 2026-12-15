"""RouteLab on an isolated socket with the real API, Worker, database and tool graph."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from incident_desk.agent.budget import CallLedger
from incident_desk.agent.interview_model import (
    CONFIG_FILE,
    FAULTY_CONFIG,
    FIXED_CONFIG,
    PROJECT_ID,
    reference,
)
from incident_desk.agent.investigation import (
    binding_feedback,
    check_claim,
    observations,
    review_claims,
)
from incident_desk.agent.reliability_model import ReliabilityModel
from incident_desk.api import create_app
from incident_desk.interview import prepare_project, route_service
from incident_desk.model_config import ModelConfigStore
from incident_desk.schemas import Diagnosis
from incident_desk.settings import Settings
from incident_desk.worker.runtime import Worker


class ProbeModel(ReliabilityModel):
    def next_call(self, request, results):
        assert request["action_scope"] == "read_only"
        gathered = request["collected"]
        health = next(i for i in gathered if i["source"] == "health")
        refs = [reference(health, '"status": "ok"')]
        probe = next((i for i in gathered if i["source"] == "business_probe"), None)
        if probe:
            value = json.loads(probe["content"])["business_ok"]
            refs.append(reference(probe, '"business_ok": ' + str(value).lower()))
        if request["investigation"]["route"] == "investigate":
            repeat = "重复" in request["question"]
            if not results or (repeat and len(results) == 1):
                return "read_project_file", {"path": CONFIG_FILE}
            file = json.loads(results[0].content)["items"][0]
            refs.append(reference(file, '"self_distance": 1'))
        return "Diagnosis", {
            "summary": "本轮健康接口可访问。",
            "hypotheses": ["本轮健康检查可用，不足以说明全部业务正常。"],
            "supporting_evidence": refs,
            "contradicting_evidence": [],
            "bindings": [
                {
                    "hypothesis": 0,
                    "support": list(range(len(refs))),
                    "against": [],
                    "next_check": "复核业务探针",
                }
            ],
            "missing_information": ["其他业务请求未覆盖"],
            "recommended_checks": ["人工复核"],
            "needs_human": True,
        }


def model(settings, run_id):
    result = ProbeModel()
    result._run_id = run_id
    result._ledger = CallLedger(settings.app_db, settings)
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("strategy", "config", "repeat", "limit", "route", "calls"),
    [
        ("adaptive", FIXED_CONFIG, False, 12, "fast", 1),
        ("adaptive", FAULTY_CONFIG, False, 12, "investigate", 2),
        ("adaptive", FAULTY_CONFIG, True, 12, "investigate", 3),
        ("fixed", FAULTY_CONFIG, False, 12, "fast", 1),
        ("adaptive", FAULTY_CONFIG, False, 2, "insufficient", 1),
    ],
)
async def test_policy_worker(tmp_path, strategy, config, repeat, limit, route, calls):
    settings = Settings(
        _env_file=None, api_key=None, local_dir=tmp_path / "state", tool_call_limit=limit
    )
    target = tmp_path / "root"
    target.mkdir()
    path = target / CONFIG_FILE
    path.write_text(config)
    with route_service(path) as url:
        prepare_project(settings, url, target, None)
        ModelConfigStore(settings).save({"tool_call_limit": limit})
        app = create_app(settings)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
            ) as client,
        ):
            end = datetime.now(UTC)
            data = dict(
                mode="live",
                service_id=PROJECT_ID,
                strategy=strategy,
                start=(end - timedelta(minutes=5)).isoformat(),
                end=end.isoformat(),
                question=("重复" if repeat else "") + "请检查同节点距离是否正常",
            )
            headers = {"Idempotency-Key": "policy"}
            response = await client.post("/api/runs", json=data, headers=headers)
            assert response.status_code == 202, response.text
            run = response.json()
            assert run["request"]["action_scope"] == "read_only"
            assert (await client.post("/api/runs", json=data, headers=headers)).json()["id"] == run[
                "id"
            ]
            changed = await client.post(
                "/api/runs", json={**data, "use_memory": True}, headers=headers
            )
            assert changed.status_code == 409
            await Worker(settings, model_factory=model).run(once=True)
            uri = f"/api/runs/{run['id']}"
            current = (await client.get(uri)).json()
            assert current["status"] == "SUCCEEDED", current["error"]
            assert current["operation"] is None and path.read_text() == config
            board = (await client.get(uri + "/investigation")).json()
            assert board["plan"]["route"] == route
            assert board["claims"][0]["status"] == "supported"
            assert current["usage"]["model_calls"] == calls
            assert current["tool_calls"] <= limit
            if repeat:
                assert any(e.get("reason") == "repeated_tool" for e in board["events"])
            assert (await client.get(uri + "/memories")).json() == {"items": []}
            rejected = await client.post(
                uri + "/memories", json={"note": "未复验的处置不能作为经验", "revision": 1}
            )
            assert rejected.status_code == 409


def test_claims_compare_only_bound_quotes():
    assert check_claim("节点 1 在 08:02 发生 8ms 延迟", ["节点 10 08:01 18ms"]) == [
        "节点 1",
        "08:02",
        "8ms",
    ]
    assert not check_claim("p95 延迟 8 ms", ["p95=8ms"])
    assert observations([{"source": "health", "collection": {"error": None}}]) == {}
    assert (
        observations(
            [
                {
                    "source": "business_probe",
                    "content": '{"business_ok": true}',
                    "provenance": {"purpose": "operator_outcome_verification"},
                }
            ]
        )
        == {}
    )
    report = Diagnosis.model_validate(
        dict(
            summary="延迟升至 8ms",
            hypotheses=["节点 1 延迟 8ms"],
            supporting_evidence=[
                dict(id="a", version="v1", quote="节点 1 延迟 18ms"),
                dict(id="b", version="v1", quote="节点 2 延迟 8ms"),
            ],
            contradicting_evidence=[],
            missing_information=[],
            recommended_checks=["核对延迟"],
            needs_human=True,
            bindings=[dict(hypothesis=0, support=[0], against=[], next_check="核对时间")],
        )
    )
    review = review_claims(report, {"a": {"source": "metrics"}})
    assert review["claims"][0]["flags"] == ["8ms"]
    feedback = binding_feedback({"structured_response": report}, {}, strict=True)
    assert "hypotheses[0]" in feedback and "8ms" in feedback
    report.bindings[0].against.append(1)
    feedback = binding_feedback({"structured_response": report}, {}, strict=True)
    assert "bindings[0].against" in feedback
    with pytest.raises(ValueError, match="reference index"):
        review_claims(report, {})


def test_conflicts_history_and_action_scope():
    from incident_desk.agent.investigation import action_observation, plan_for
    from incident_desk.schemas import RunInput

    now = datetime.now(UTC)
    question = RunInput(
        mode="live",
        service_id="example",
        strategy="adaptive",
        start=now - timedelta(minutes=30),
        end=now,
        question="检查服务是否可用",
    )
    health = {
        "source": "health",
        "provenance": {"http_status": 200},
        "observed_at": now.isoformat(),
    }
    probe = {"source": "business_probe", "content": '{"business_ok":true}'}
    fail = {"source": "business_probe", "content": '{"business_ok":false}'}
    unknown = {
        "source": "business_probe",
        "content": '{"business_ok":false,"outcome":"unavailable"}',
    }
    assert plan_for(question, [health, probe])["route"] == "fast"
    for description in [
        "请检查配置是否正确",
        "请调查其他异常",
        "最近日志为何报错",
        "同节点查询的日志有故障吗",
    ]:
        broader = question.model_copy(update={"question": description})
        assert plan_for(broader, [health, probe])["route"] == "investigate"
    for other in [fail, unknown]:
        for batch in [[probe, other], [other, probe]]:
            assert plan_for(question, [health, *batch])["reason"] == "conflicting_observations"
    previous = question.model_copy(update={"end": now - timedelta(minutes=10)})
    assert plan_for(previous, [health, probe])["route"] == "investigate"
    assert not action_observation(unknown)
    assert not action_observation({"source": "project_file", "content": "plain text"})
    assert not action_observation(
        {"source": "metric_history", "content": '{"coverage":{"samples_returned":0}}'}
    )
    assert action_observation(
        {
            "source": "metric_history",
            "content": '{"coverage":{"samples_returned":3},"metric_summaries":[{}]}',
        }
    )


@pytest.mark.asyncio
async def test_restart_before_graph_reuses_preflight_and_refuses_old_project_context(tmp_path):
    from incident_desk.agent.adaptive import prepare
    from incident_desk.agent.diagnostics import DiagnosticSession
    from incident_desk.projects import ProjectStore
    from incident_desk.schemas import RunInput
    from incident_desk.storage import Repository
    from incident_desk.worker.runtime import RuntimeGuard

    settings = Settings(_env_file=None, api_key=None, local_dir=tmp_path / "db", tool_call_limit=3)
    root = tmp_path / "route"
    root.mkdir()
    path = root / CONFIG_FILE
    path.write_text(FIXED_CONFIG)
    with route_service(path) as url:
        prepare_project(settings, url, root, None)
        projects = ProjectStore(settings.local_dir)
        project = projects.get(PROJECT_ID)
        repo = Repository(settings.app_db)
        await repo.init()
        try:
            now = datetime.now(UTC)
            request = RunInput(
                mode="live",
                service_id=PROJECT_ID,
                strategy="adaptive",
                action_scope="read_only",
                project_version=project.version,
                start=now - timedelta(minutes=10),
                end=now,
                question="请检查同节点距离是否正常",
            )
            run, _ = await repo.create_run(request.model_dump(mode="json"), "recovered")
            run_id = run["id"]

            async def save(item):
                await repo.save_evidence(run_id, item)

            session = DiagnosticSession(settings, run_id, request, save_snapshot=save)
            await prepare(session, RuntimeGuard(repo, run_id, settings))
            assert (await repo.get_run(run_id))["tool_calls"] == 2
            assert len(await repo.list_evidence(run_id)) == 2
            # Discard the session like a worker exiting before its initial checkpoint.
            await Worker(settings, model_factory=model).run(once=True)
            result = await repo.get_run(run_id)
            assert result["status"] == "SUCCEEDED", result["error"]
            assert result["tool_calls"] == 3
            assert len(await repo.list_evidence(run_id)) == 2
            empty_claims = dict(
                result["diagnosis"],
                hypotheses=[],
                bindings=[],
                missing_information=[],
                needs_human=False,
            )
            with pytest.raises(ValueError, match="human review"):
                session.validate({"structured_response": empty_claims})
            new = projects.save(project)
            follow = request.model_copy(
                update={"project_version": new.version, "parent_run_id": run_id}
            )
            app = create_app(settings)
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
                ) as client,
            ):
                rejected = await client.post(
                    "/api/runs",
                    json=follow.model_dump(mode="json"),
                    headers={"Idempotency-Key": "after-change"},
                )
                assert rejected.status_code == 422
                assert "project version" in rejected.text
            child, _ = await repo.create_run(follow.model_dump(mode="json"), "bypass")
            await Worker(settings, model_factory=model).run(once=True)
            failed = await repo.get_run(child["id"])
            assert failed["status"] == "FAILED" and failed["usage"]["model_calls"] == 0
        finally:
            await repo.close()


def test_transport_success_cannot_mask_refused_or_degraded_tools():
    from langchain_core.messages import ToolMessage

    from incident_desk.worker.runtime import observation_status

    for status in ("unavailable", "partial", "degraded", "refused", "complete"):
        message = ToolMessage(content=json.dumps({"status": status}), tool_call_id="t")
        assert observation_status(message) == status
        assert observation_status(message.model_copy(update={"status": "error"})) == "error"
    text = ToolMessage(content='{"status":"secret from source"}', tool_call_id="t")
    assert observation_status(text) == "success"
