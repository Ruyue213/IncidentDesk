"""The skill catalog can only construct supported, bounded live read inputs."""

from datetime import UTC, datetime, timedelta

import pytest

from incident_desk.agent.diagnostics import DiagnosticSession
from incident_desk.extensions.skills import select_skill, skill_catalog
from incident_desk.projects import ProjectStore
from incident_desk.schemas import RunInput
from incident_desk.settings import Settings


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("health 200 但同节点距离为 1", "correctness"),
        ("发布后 connection pool timeout", "pool"),
        ("redis read timeout", "cache"),
        ("启动异常，服务不可用", "availability"),
        ("灰度期间延迟上升", "deployment"),
        ("p95 response latency increased", "latency"),
        ("please investigate", "general"),
    ],
)
def test_automatic_and_explicit_skill_selection(query, expected):
    assert select_skill(query).id == expected
    assert select_skill(query, "general").id == "general"
    with pytest.raises(ValueError, match="Unknown"):
        select_skill(query, "restart_service")
    with pytest.raises(ValueError, match="scope"):
        select_skill(query).steps("../../other")


def test_plan_inputs_match_live_tools_and_are_copied(tmp_path):
    settings = Settings(_env_file=None, api_key=None, local_dir=tmp_path / "state")
    project = ProjectStore(settings.local_dir).save(
        {"id": "one", "name": "Example", "root": tmp_path}
    )
    end = datetime.now(UTC)
    request = RunInput(
        mode="live",
        service_id=project.id,
        project_version=project.version,
        question="Please check",
        start=end - timedelta(minutes=5),
        end=end,
    )
    session = DiagnosticSession(settings, "run", request)
    tools = {tool.name: tool for tool in session.live_tools()}
    catalog = skill_catalog()
    assert len({s["id"] for s in catalog}) == len(catalog) == 7
    for item in catalog:
        skill = select_skill("", item["id"])
        plan = skill.steps(project.id)
        assert 1 <= len(plan) <= 6
        assert item["tools"] == [name for name, _ in plan]
        for name, kwargs in plan:
            assert name in {
                "get_service_evidence",
                "get_metric_history",
                "search_knowledge",
                "run_business_probe",
            }
            tools[name].args_schema.model_validate(kwargs)
            assert kwargs.get("service_id", "one") == "one"
        plan[0][1]["anything"] = True
        assert "anything" not in skill.steps(project.id)[0][1]
