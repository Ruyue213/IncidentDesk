"""Bound model-visible tool results without mutating checkpointed evidence."""

import copy
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from incident_desk.agent.context import compact_messages, pack, size
from incident_desk.agent.diagnostics import DiagnosticSession
from incident_desk.projects import ProjectStore
from incident_desk.schemas import Reference, RunInput, validate_references
from incident_desk.settings import Settings

LOG = {
    "id": "logs-1",
    "version": "v5",
    "source": "logs",
    "observed_at": "2026-11-01T00:00:00Z",
    "content": "初始" + "前" * 2200 + "ERROR 超时 181ms" + "后" * 2000 + "连接正常",
    "collection": {"status": "partial"},
    "provenance": {"http_status": 503, "private": "not in context"},
}
PROBE = {"id": "business-1", "version": "v1", "source": "business_probe", "content": "业务正常"}


def test_pack_keeps_counterevidence_distinct_and_excerpts_quotable():
    other = LOG | {"id": "logs-2", "observed_at": "2026-11-01T00:01:00Z"}
    updated = LOG | {"id": "logs-3", "version": "v6"}
    conflict = LOG | {"id": "logs-4", "provenance": {"http_status": 200}}
    items = [LOG, LOG | {"id": "duplicate"}, other, updated, conflict, PROBE]
    original = copy.deepcopy(items)
    view = pack(items, 24000)
    assert items == original
    assert [v["id"] for v in view] == ["logs-1", "logs-2", "logs-3", "logs-4", "business-1"]
    assert view[0]["collection_status"] == "partial"
    assert view[0]["http_status_metadata"] == 503
    assert "not in context" not in str(view)
    assert view[0]["clipped"] and "content" not in view[0]
    fragments = view[0]["excerpts"]
    assert all(piece in LOG["content"] for piece in fragments)
    assert any("超时 181ms" in piece for piece in fragments)
    assert any("连接正常" in piece for piece in fragments)
    assert view[-1]["content"] == PROBE["content"]


def test_pack_is_byte_bounded_even_for_multibyte_control_text_and_reserves_ids():
    snapshots = [LOG, PROBE, PROBE | {"id": "stats", "content": {"z": 1, "a": "中文"}}]
    for budget in (2, 60, 146, 180, 280, 500, 1024, 4096, 65536):
        view = pack([None, {}, *snapshots], budget)
        assert size(view) <= budget
        if budget >= 280:
            assert [entry["id"] for entry in view] == ["logs-1", "business-1", "stats"]
    assert pack(snapshots, 65536)[-1]["content"] == '{"a": "中文", "z": 1}'


@pytest.mark.parametrize("budget", [60, 250, 512, 2000, 24000])
def test_tool_budget_preserves_ids_order_and_receipts_without_changing_checkpoints(budget):
    batch = json.dumps(
        {"status": "ok", "business_ok": False, "items": [LOG, PROBE]}, ensure_ascii=False
    )
    receipt = '{"items": [], "status": "APPROVED", "op": "frozen"}'
    messages = [
        HumanMessage(content="why"),
        AIMessage(content="checking"),
        ToolMessage(content=batch, name="get_service_evidence", tool_call_id="a"),
        ToolMessage(content=receipt, name="propose_service_action", tool_call_id="b"),
        ToolMessage(content=("\0🔥\\\n" * 4096), name="custom", tool_call_id="c"),
        ToolMessage(content=batch, name="run_business_probe", tool_call_id="d"),
    ]
    original = copy.deepcopy(messages)
    trimmed, before, after = compact_messages(messages, budget)
    assert messages == original
    assert before > after
    assert after == sum(len(m.content.encode()) for m in trimmed[2:])
    assert after <= budget
    assert trimmed[:2] == messages[:2]
    assert [m.tool_call_id for m in trimmed[2:]] == ["a", "b", "c", "d"]
    assert trimmed[3].content == receipt
    for m in trimmed[2:]:
        json.loads(m.content)
    if budget >= 2000:
        view = json.loads(trimmed[-1].content)
        assert view["business_ok"] is False
        assert [v["id"] for v in view["items"]] == ["logs-1", "business-1"]


def test_intact_receipt_has_priority_when_receipt_alone_exceeds_budget():
    frozen = ToolMessage(
        content='{"receipt": "unabridged"}', name="create_ticket", tool_call_id="a"
    )
    data = ToolMessage(content="oversized", name="lookup", tool_call_id="b")
    result, before, after = compact_messages([frozen, data], 4)
    assert result[0] is frozen and not result[1].content
    assert before == len(frozen.content + data.content)
    assert after == len(frozen.content)
    assert compact_messages([frozen], before) == ([frozen], after, after)


@pytest.mark.asyncio
async def test_readback_is_exact_redacted_bounded_and_scoped_to_the_current_session(tmp_path):
    settings = Settings(_env_file=None, api_key=None, local_dir=tmp_path / "local")
    project = ProjectStore(settings.local_dir).save(
        {
            "id": "catalog",
            "name": "Catalog",
            "root": tmp_path,
            "cloud_policy": {"redact_literals": ["internal-value"]},
        }
    )
    request = RunInput(
        mode="live",
        service_id=project.id,
        project_version=project.version,
        strategy="adaptive",
        action_scope="read_only",
        question="连接池是否超时",
        start="2026-11-01T00:00:00Z",
        end="2026-11-01T01:00:00Z",
    )
    session = DiagnosticSession(settings, "run-a", request)
    other = DiagnosticSession(settings, "run-b", request)
    tools = {tool.name: tool for tool in session.live_tools()}
    await session.remember([LOG | {"content": LOG["content"] + " internal-value"}])
    [clipped] = pack(session.snapshots.values(), 500)
    assert clipped["clipped"]
    read = tools["recall_snapshot"]
    cursor = 0
    parts = []
    while True:
        reply = await read.ainvoke({"evidence_id": clipped["id"], "offset": cursor, "limit": 251})
        assert reply["status"] == "ok"
        [part] = reply["items"]
        assert part["version"] == clipped["version"] and part["offset"] == cursor
        assert 1 <= len(part["content"]) <= 251
        validate_references(
            [Reference(id=part["id"], version=part["version"], quote=part["content"])],
            session.snapshots,
        )
        parts.append(part["content"])
        if not part["truncated"]:
            break
        cursor += len(part["content"])
    assert "".join(parts) == LOG["content"] + " [REDACTED]"
    for invalid in ({"offset": -1}, {"limit": 0}, {"limit": 3001}, {"evidence_id": "forged"}):
        assert (await read.ainvoke({"evidence_id": clipped["id"]} | invalid))["status"] == "refused"
    read_other = next(t for t in other.live_tools() if t.name == "recall_snapshot")
    assert (await read_other.ainvoke({"evidence_id": "logs-1"}))["status"] == "refused"
