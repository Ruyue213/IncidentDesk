"""Adaptive RouteLab approval across worker restarts, using no model credentials."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio

from incident_desk.agent.budget import CallLedger
from incident_desk.agent.interview_model import (
    CONFIG_FILE,
    FAULTY_CONFIG,
    FIXED_CONFIG,
    PROJECT_ID,
    QUESTION,
    reference,
)
from incident_desk.agent.reliability_model import ReliabilityModel
from incident_desk.api import create_app
from incident_desk.interview import prepare_project, route_service
from incident_desk.model_config import ModelConfigStore
from incident_desk.projects import ProjectStore
from incident_desk.settings import Settings
from incident_desk.worker.runtime import Worker

OTHER_FILE = "other.json"
pytestmark = pytest.mark.asyncio


class ApprovalModel(ReliabilityModel):
    """Use the worker's precollected probe, then read a real registered configuration."""

    scenario: str

    def next_call(self, request, results):
        assert request["strategy"] == "adaptive"
        assert request["investigation"]["route"] == "investigate"
        probe = next(i for i in request["collected"] if i.get("source") == "business_probe")
        assert json.loads(probe["content"])["business_ok"] is False
        observed = reference(probe, '"distance": 1')
        if not results:
            path = OTHER_FILE if self.scenario == "wrong_file" else CONFIG_FILE
            return "read_project_file", {"path": path}
        config = json.loads(results[0].content)
        assert config["editable"]
        item = config["items"][0]
        setting = reference(item, '"self_distance": 1')
        if len(results) == 1:
            # Even in read-only mode, deliberately emit an unadvertised action.
            refs = [setting] if self.scenario == "static_only" else [observed, setting]
            return "propose_service_action", {
                "action": "update_config",
                "reason": "同一节点距离错误，申请修改已注册配置。",
                "path": CONFIG_FILE,
                "content": FIXED_CONFIG,
                "expected_sha256": config["file_sha256"],
                "references": refs,
            }
        if self.scenario == "read_only":
            assert results[-1].status == "error"
        return "Diagnosis", {
            "summary": "诊断时业务查询返回异常距离。",
            "hypotheses": ["同节点距离异常与配置值一致。"],
            "supporting_evidence": [observed, setting],
            "contradicting_evidence": [],
            "bindings": [
                {"hypothesis": 0, "support": [0, 1], "against": [], "next_check": "复验业务查询"}
            ],
            "missing_information": ["仍需重新核对业务返回值。"],
            "recommended_checks": ["复验业务查询"],
            "needs_human": True,
        }


@pytest_asyncio.fixture
async def routelab(tmp_path):
    settings = Settings(_env_file=None, api_key=None, local_dir=tmp_path / "state")
    root = tmp_path / "target"
    root.mkdir()
    path = root / CONFIG_FILE
    path.write_text(FAULTY_CONFIG)
    # Both paths are registered and have identical bytes. A correct digest alone
    # must never allow a proposal referencing the wrong configuration.
    (root / OTHER_FILE).write_text(FAULTY_CONFIG)
    with route_service(path) as url:
        prepare_project(settings, url, root, None)
        profiles = ProjectStore(settings.local_dir)
        project = profiles.get(PROJECT_ID)
        profiles.save(project.model_copy(update={"config_files": [CONFIG_FILE, OTHER_FILE]}))
        ModelConfigStore(settings).save({"tool_call_limit": 14})
        app = create_app(settings)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
            ) as client,
        ):
            yield client, settings, path


async def start(routelab, scenario):
    client, settings, _ = routelab
    end = datetime.now(UTC)
    scope = "read_only" if scenario == "read_only" else "propose"
    response = await client.post(
        "/api/runs",
        headers={"Idempotency-Key": scenario},
        json={
            "mode": "live",
            "service_id": PROJECT_ID,
            "strategy": "adaptive",
            "action_scope": scope,
            "question": QUESTION,
            "start": (end - timedelta(minutes=5)).isoformat(),
            "end": end.isoformat(),
        },
    )
    assert response.status_code == 202, response.text
    assert response.json()["request"]["action_scope"] == scope
    uri = "/api/runs/" + response.json()["id"]

    def factory(profile, run_id):
        model = ApprovalModel(scenario=scenario)
        model._run_id = run_id
        model._ledger = CallLedger(profile.app_db, profile)
        return model

    async def restart():
        # A fresh Worker has no in-memory session. Resume from the persisted graph.
        await Worker(settings, model_factory=factory).run(once=True)
        return (await client.get(uri)).json()

    return uri, restart


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_adaptive_resume_once_then_verify_business(routelab, decision):
    client, settings, path = routelab
    uri, restart = await start(routelab, "normal")
    pending = await restart()
    assert pending["status"] == "WAITING_APPROVAL", pending["error"]
    operation = pending["operation"]
    assert operation["kind"] == "service_action"
    assert operation["params"]["preview"]["path"] == CONFIG_FILE
    assert pending["usage"]["model_calls"] == 2
    assert (await client.post(uri + "/verify-business", json={})).status_code == 409
    recovered = await restart()
    assert recovered["operation"] == operation
    assert recovered["tool_calls"] == pending["tool_calls"]
    assert recovered["action_receipt"] is None and path.read_text() == FAULTY_CONFIG

    frozen = {
        key: operation[key]
        for key in ("operation_id", "interrupt_id", "draft_version", "params_digest")
    }
    body = frozen | {"decision": decision}
    stale = await client.post(uri + "/resume", json=body | {"params_digest": "0" * 64})
    assert stale.status_code == 409
    for _ in range(2):
        assert (await client.post(uri + "/resume", json=body)).status_code == 202
    assert path.read_text() == FAULTY_CONFIG
    finished = await restart()
    assert finished["status"] == "SUCCEEDED", finished["error"]
    assert finished["usage"]["model_calls"] == 3
    assert finished["usage"]["known_cost_cny"] == 0
    assert finished["diagnosis"]["bindings"][0]["support"] == [0, 1]
    approved = decision == "approve"
    if approved:
        assert finished["action_receipt"]["status"] == "SUCCEEDED"
    else:
        assert finished["action_receipt"] is None
    assert path.read_text() == (FIXED_CONFIG if approved else FAULTY_CONFIG)
    assert path.with_name(OTHER_FILE).read_text() == FAULTY_CONFIG

    assert (await client.get(uri + "/verify-business")).json()["items"] == []
    verified = await client.post(uri + "/verify-business", json={})
    assert verified.status_code == 200
    assert verified.json()["business_ok"] is approved
    proof = (await client.get(uri + "/evaluation")).json()["evidence"]
    assert proof == {"checks": 1, "business_ok": approved, "references": 2, "matched": 2}

    assert (await client.post(uri + "/resume", json=body)).status_code == 202
    assert (await restart())["action_receipt"] == finished["action_receipt"]
    events = (await client.get(uri + "/events")).json()["items"]
    kinds = [e["kind"] for e in events]
    assert kinds.count("operation.frozen") == kinds.count("operation.decided") == 1
    assert kinds.count("action.finished") == int(approved)
    assert len(list((settings.local_dir / "backups").glob("*.bak"))) == int(approved)
    assert (
        sum(
            e["kind"] == "tool.started" and e["payload"].get("tool") == "run_business_probe"
            for e in events
        )
        == 1
    )


@pytest.mark.parametrize("scenario", ["static_only", "wrong_file", "read_only"])
async def test_adaptive_refuses_unavailable_or_unsubstantiated_action(routelab, scenario):
    client, settings, path = routelab
    uri, restart = await start(routelab, scenario)
    result = await restart()
    if scenario == "read_only":
        # The model sees an error for its invented tool and can still diagnose.
        assert result["status"] == "SUCCEEDED", result["error"]
        assert result["usage"]["model_calls"] == 3
    else:
        assert result["status"] == "FAILED", result["status"]
        assert result["error"]["type"] == "InvalidModelOutput"
        assert result["usage"]["model_calls"] == 2
    assert result["operation"] is None and result["action_receipt"] is None
    assert path.read_text() == path.with_name(OTHER_FILE).read_text() == FAULTY_CONFIG
    assert not (settings.local_dir / "backups").exists()
    events = (await client.get(uri + "/events")).json()["items"]
    assert not any(e["kind"] in {"operation.frozen", "action.started"} for e in events)
