"""Order operator probes by absolute time and distinguish outages from failed assertions."""

import json
from datetime import datetime


def probe_instant(item):
    try:
        stamp = datetime.fromisoformat(item.get("collected_at") or item.get("observed_at"))
    except (ValueError, TypeError):
        return None
    return stamp if stamp.tzinfo else None


def probe_result(item):
    body = item.get("content")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (ValueError, RecursionError):
            body = None
    if not isinstance(body, dict):
        body = {}
    if body.get("outcome") == "unavailable" or (
        "http_status" in body and body["http_status"] is None
    ):
        return None
    ok = (item.get("provenance") or {}).get("business_ok")
    if ok is None:
        ok = body.get("business_ok")
    elif type(body.get("business_ok")) is bool and ok is not body["business_ok"]:
        return None
    return ok if type(ok) is bool else None


def latest_probe(probes):
    """A tie with conflicting results or a missing time cannot establish recovery."""
    instant, selected = None, None
    for item in probes:
        stamp = probe_instant(item)
        if stamp is None:
            return None
        if instant is None or stamp > instant:
            instant, selected = stamp, item
        elif stamp == instant and selected and probe_result(item) is not probe_result(selected):
            selected = None
    return selected
