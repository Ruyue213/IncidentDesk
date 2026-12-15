"""Bounded prompt views. Checkpoints and original snapshots remain intact."""

import json
import re

from langchain_core.messages import ToolMessage

IMPORTANT = re.compile(
    r"timeout|error|fail|warn|exception|reset|refus|denied|unavailable|false|"
    r"healthy|normal|baseline|正常|失败|超时|拒绝|缺失|反证|异常",
    re.I,
)


def size(value):
    return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))


def excerpts(text, limit):
    """Select complete excerpts, not a synthetic merged quote."""
    if len(text) <= limit:
        return [text]
    regions = [(0, limit // 3)]
    for match in IMPORTANT.finditer(text):
        if match.start() > regions[-1][1]:
            regions.append((max(regions[-1][1], match.start() - 30), match.end() + 80))
            if len(regions) >= 4:
                break
    regions.append((max(regions[-1][1], len(text) - limit // 4), len(text)))
    result = []
    for start, end in regions:
        piece = text[start:end][:limit]
        if piece and piece not in result:
            result.append(piece)
            limit -= len(piece)
    return result


def pack(items, budget):
    """Reserve readback IDs before spending the remaining UTF-8 bytes on quotes."""
    packed, pending, seen = [], [], set()
    remaining = budget
    for item in items:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        text = item.get("content", "")
        if not isinstance(text, str):
            # Use the same representation as recall_snapshot and validate_references.
            text = json.dumps(text, ensure_ascii=False, sort_keys=True)
        metadata = {
            k: item[k]
            for k in ("version", "source", "observed_at", "truncated", "offset")
            if k in item
        }
        collection = item.get("collection")
        if isinstance(collection, dict) and collection:
            metadata["collection_status"] = collection.get("status")
        provenance = item.get("provenance")
        if isinstance(provenance, dict) and "http_status" in provenance:
            metadata["http_status_metadata"] = provenance["http_status"]
        key = (json.dumps(metadata, sort_keys=True, default=str), text)
        if key in seen:
            continue
        view = {"id": item["id"], **metadata}
        clipped = {k: view[k] for k in ("id", "version") if k in view}
        clipped["clipped"] = True
        if size(clipped) + 2 > remaining:
            continue
        seen.add(key)
        remaining -= size(clipped) + 2
        packed.append(clipped)
        pending.append((view, text))

    # Preserve short probe results first, then spend the rest in priority order.
    for index in sorted(range(len(pending)), key=lambda i: len(pending[i][1]) > 200):
        view, text = pending[index]
        allowance = remaining + size(packed[index])
        if len(text) <= 1800 and size(whole := {**view, "content": text}) <= allowance:
            packed[index] = whole
            remaining = allowance - size(whole)
            continue
        # Keep each fragment independently quotable, with no invented bridge text.
        limit = min(1800, len(text) - 1, allowance)
        while limit >= 40:
            part = {**view, "excerpts": excerpts(text, limit), "clipped": True}
            if size(part) <= allowance:
                packed[index] = part
                remaining = allowance - size(part)
                break
            limit //= 2
        else:
            part = {**view, "clipped": True}
            if size(part) <= allowance:
                packed[index] = part
                remaining = allowance - size(part)
    return packed


def _condense(raw, cap):
    """Prefer valid JSON. Omit the body if receipts leave less than two bytes."""
    if len(raw.encode()) <= cap:
        return raw
    if cap < size({"condensed": True}):
        return "{}" if cap >= 2 else ""
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    view = {"condensed": True}
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        view["items"] = []
        for key in (
            "status",
            "business_ok",
            "editable",
            "registered_config_file",
            "file_sha256",
            "error",
            "coverage",
        ):
            if key in data and size({**view, key: data[key]}) <= cap // 2:
                view[key] = data[key]
        if size(view) > cap:
            del view["items"]
        else:
            view["items"] = pack(data["items"], cap - size(view) + 2)
    else:
        # JSON escaping can consume six bytes per character, beyond plain UTF-8.
        room = cap - size({**view, "excerpt": ""})
        if room >= 6:
            view["excerpt"] = raw[: room // 6]
    return json.dumps(view, ensure_ascii=False)


def compact_messages(messages, byte_budget):
    """Budget tool content only. Preserve complete action receipts even on overflow."""
    result = list(messages)
    indexes = [
        i
        for i, m in enumerate(messages)
        if isinstance(m, ToolMessage) and isinstance(m.content, str)
    ]
    lengths = {i: len(messages[i].content.encode()) for i in indexes}
    before = sum(lengths.values())
    if before <= byte_budget:
        return result, before, before
    mutable = [
        i for i in indexes if messages[i].name not in ("propose_service_action", "create_ticket")
    ]
    remaining = max(0, byte_budget - before + sum(lengths[i] for i in mutable))
    # Keep small replies intact. Reserve any spare bytes for more recent observations.
    for left, i in enumerate(sorted(mutable, key=lengths.get)):
        original = messages[i]
        cap = remaining // (len(mutable) - left)
        raw = _condense(original.content, cap)
        if raw != original.content:
            result[i] = original.model_copy(update={"content": raw})
        remaining -= len(raw.encode())
    return result, before, sum(len(result[i].content.encode()) for i in indexes)
