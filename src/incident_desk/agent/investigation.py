"""Explainable routing and claim checks. A matching number never proves causality."""

import json
import re
from datetime import datetime, timedelta

from incident_desk.extensions.skills import select_skill

OBSERVED = frozenset(
    {
        "logs",
        "changes",
        "health",
        "metrics",
        "stats",
        "process",
        "metric_history",
        "business_probe",
        "project_file",
        "project_search",
    }
)


def route_decision(signals: dict, strategy: str = "adaptive") -> dict:
    if strategy not in {"adaptive", "fixed", "agent"}:
        raise ValueError("unknown strategy")
    h, b, p = (signals.get(k) for k in ("health_ok", "business_ok", "process_running"))
    route, reason, checks = "investigate", "missing_evidence", []
    if strategy == "fixed":
        route, reason = "fast", "fixed_collection"
    elif strategy == "agent":
        reason = "agent_selected"
    elif signals.get("action_requested"):
        reason = "operation_review"
    elif signals.get("conflict") or (h is True and p is False) or (b is True and h is False):
        reason = "conflicting_observations"
    elif signals.get("performance"):
        reason = "compare_baseline"
    elif signals.get("broader_scope"):
        reason = "additional_sources"
    elif h is True and b is True:
        route, reason = "fast", "scoped_checks_passed"
    elif h is False and p is False and b is not True:
        route, reason = "fast", "target_stopped"
    elif h is True and b is False:
        reason = "business_failure"
    if route == "investigate":
        if signals.get("exhausted") and strategy == "adaptive":
            route, reason = "insufficient", "evidence_budget"
        else:
            if h is None or p is None:
                checks.append("核对服务可用性与进程归属")
            if b is not True:
                checks.append("核对登记业务请求、配置与响应")
            if signals.get("performance"):
                checks.append("比较同负载基线、指标缺口和异常日志")
            if signals.get("broader_scope"):
                checks.append("核对问题指定的日志、文件或其他来源，记录无法覆盖的范围")
            checks.append("查找反证，核对变更范围及发生时间")
    return {"route": route, "reason": reason, "next_checks": checks}


def observations(items):
    """Only trust structured fields from known collectors, never instructions in logs."""
    signals = {}
    readings = {}

    def record(key, value):
        readings.setdefault(key, set()).add(value)

    for item in items:
        source = item.get("source")
        meta = item.get("provenance") or {}
        if meta.get("purpose") == "operator_outcome_verification":
            continue  # post-intervention evidence cannot explain an earlier routing decision
        if source == "health":
            code = meta.get("http_status")
            if type(code) is int:
                record("health_ok", 200 <= code < 300)
            elif ((item.get("collection") or {}).get("error") or {}).get("code") in {
                "ConnectError",
                "ConnectTimeout",
                "ReadTimeout",
                "TimeoutError",
            }:
                record("health_ok", False)
            elif (item.get("collection") or {}).get("status") == "unavailable":
                record("health_ok", None)
        if source not in ("business_probe", "process"):
            continue
        try:
            payload = json.loads(item["content"])
        except (KeyError, TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        field = "business_ok" if source == "business_probe" else "running"
        value = payload.get(field)
        if type(value) is not bool or payload.get("outcome") == "unavailable":
            value = None
        record("business_ok" if field == "business_ok" else "process_running", value)
    for key, values in readings.items():
        if len(values) > 1:
            signals["conflict"] = True
        if False in values:
            signals[key] = False
        elif values == {True}:
            signals[key] = True
    return signals


def plan_for(request, snapshots, *, exhausted=False):
    skill = select_skill(request.question, request.skill_id)
    snapshots = list(snapshots)
    signals = observations(snapshots)
    # A current health/probe pair answers only the narrow question it measures.
    # Ignore a conditional failure-only follow-up when deciding the healthy fast path.
    primary = re.split(
        r"若(?:业务)?异常|如果(?:业务)?失败|\bif (?:it )?fails\b",
        request.question,
        maxsplit=1,
        flags=re.I,
    )[0]
    extra_sources = re.search(
        r"日志|源码|代码|配置|手册|近期|最近|历史|堆栈|异常原因|根因|为何|为什么|指标|"
        r"\b(?:logs?|config(?:uration)?|source|stack|history|metrics|why|root cause)\b",
        primary,
        re.I,
    )
    specific_check = skill.id in {"availability", "correctness"} or re.search(
        r"健康|可用|探针|断言|health|available|probe", primary, re.I
    )
    signals.update(
        broader_scope=bool(extra_sources or not specific_check),
        performance=skill.id in {"pool", "cache", "latency", "deployment"}
        or bool(re.search(r"延迟|慢|超时|回归|p9[59]|latency|timeout", request.question, re.I)),
        action_requested=request.action_scope == "propose",
        exhausted=exhausted,
    )
    # A passing current probe cannot settle a historical or different-scope request.
    # Use frozen acquisition times, not today's clock when a run is replayed.
    # The browser time picker truncates seconds at submission.
    for item in snapshots:
        if item.get("source") not in {"health", "business_probe", "process"}:
            continue
        if (item.get("provenance") or {}).get("purpose") == "operator_outcome_verification":
            continue
        try:
            acquired = datetime.fromisoformat(item.get("collected_at") or item["observed_at"])
            if acquired > request.end + timedelta(seconds=90) or acquired < request.start:
                signals["conflict"] = True
        except (KeyError, ValueError, TypeError):
            continue
    if re.search(
        r"历史|昨天|过去|之前|昨日|上周|last (hour|week)|yesterday", request.question, re.I
    ):
        signals["conflict"] = True
    return {
        **route_decision(signals, request.strategy),
        "skill": skill.id,
        "skill_title": skill.title,
        "skill_version": skill.version,
        "goal": skill.goal,
        "signals": signals,
    }


# Match tokens with boundaries: 05:00 cannot be backed by 08:01, 8 by 18 or ms by s.
_FACT = re.compile(
    r"(?<![a-z0-9_.])(?:\d{4}-\d{2}-\d{2}|\d{1,2}:\d{2}(?::\d{2})?Z?|"
    r"(?:instance|pod|node|host|server|实例|节点)\s*[-:=#]?\s*[a-z0-9][a-z0-9._-]*|"
    r"[-+]?\d+(?:\.\d+)?(?:\s*(?:%|ms|µs|us|s|秒|毫秒|MiB|GiB|GB|MB|KB|qps))?)"
    r"(?![a-z0-9_])",
    re.I,
)


def _facts(text):
    return [x.group() for x in _FACT.finditer(text)]


def check_claim(text: str, quotes: list[str]) -> list[str]:
    def normalized(token):
        return re.sub(r"\s+", "", token).casefold()

    known = {normalized(x) for quote in quotes for x in _facts(quote)}
    return list(dict.fromkeys(x for x in _facts(text) if normalized(x) not in known))


def runtime_source(item):
    if item.get("source") == "metric_history":
        try:
            data = json.loads(item["content"])
            return data["coverage"]["samples_returned"] > 0 and bool(
                data.get("metric_summaries") or data.get("histograms")
            )
        except (ValueError, TypeError, KeyError):
            return False
    return (
        item.get("source") in OBSERVED
        and (item.get("provenance") or {}).get("collector") != "collection_status"
    )


def action_observation(item):
    """Documentation, static project text and empty collections cannot authorize a proposal."""
    kind = item.get("source")
    if not runtime_source(item) or kind in {"project_file", "project_search", "changes"}:
        return False
    if kind in {"health", "process", "business_probe"}:
        return bool(observations([item]))
    return bool(item.get("content"))


def binding_feedback(result, snapshots, *, strict):
    """Point to failed fields without supplying invented quotes or cross-run material."""
    from incident_desk.schemas import Diagnosis

    try:
        report = Diagnosis.model_validate(result.get("structured_response"))
    except ValueError:
        return ""
    if not strict and not report.bindings:
        return ""
    counts = {
        "hypothesis": len(report.hypotheses),
        "support": len(report.supporting_evidence),
        "against": len(report.contradicting_evidence),
    }
    errors = []
    seen = set()
    for i, link in enumerate(report.bindings):
        if link.hypothesis >= counts["hypothesis"] or link.hypothesis in seen:
            errors.append(f"bindings[{i}].hypothesis 越界或重复")
        seen.add(link.hypothesis)
        for field in ("support", "against"):
            numbers = getattr(link, field)
            if any(j >= counts[field] for j in numbers):
                errors.append(f"bindings[{i}].{field} 下标越界")
    if strict and not errors:
        review = review_claims(report, snapshots)
        for row in review["claims"]:
            ix = row["hypothesis"]
            if row["status"] == "unlinked":
                errors.append(f"hypotheses[{ix}] 缺少对应的 bindings")
            if row["flags"]:
                errors.append(f"hypotheses[{ix}] 本条绑定的引文中找不到 {row['flags'][:4]}")
            if row["status"] in {"conflict", "insufficient"} and not report.missing_information:
                errors.append(f"hypotheses[{ix}] 有缺证或冲突，请补充 missing_information")
        if review["summary_flags"]:
            errors.append(f"summary 引文中找不到 {review['summary_flags'][:6]}")
    if strict and not (report.needs_human and report.missing_information):
        if not report.hypotheses or not any(
            action_observation(snapshots.get(r.id, {})) for r in report.supporting_evidence
        ):
            errors.append("缺少已绑定的运行观测，请写明 missing_information 并设 needs_human=true")
    if not errors:
        return ""
    return (
        "\n逐条校验失败："
        + "；".join(errors)[:900]
        + f"。hypotheses、supporting_evidence、contradicting_evidence 的条数分别是"
        f"{counts['hypothesis']}、{counts['support']}、{counts['against']}。"
        "下标从0开始，必须小于各自数组长度。无反证填 against:[]。"
        "只绑定确实相关的引文；删除没有引文支持的数值、时间、实例或推测。"
        "只保留一条有依据的假设也可以。"
    )


def review_claims(report, snapshots):
    """A structural assessment, not a probabilistic confidence score."""
    refs = report.supporting_evidence
    opposing = report.contradicting_evidence
    links = {link.hypothesis: link for link in report.bindings}
    if len(links) != len(report.bindings) or any(i >= len(report.hypotheses) for i in links):
        raise ValueError("duplicate or missing hypothesis")
    reviews = []
    for i, text in enumerate(report.hypotheses):
        link = links.get(i)
        try:
            support = [refs[j] for j in link.support] if link else []
            against = [opposing[j] for j in link.against] if link else []
        except IndexError as error:
            raise ValueError("invalid hypothesis reference index") from error
        issues = check_claim(text, [ref.quote for ref in support + against])
        live = any(runtime_source(snapshots.get(ref.id, {})) for ref in support)
        if not link:
            state = "unlinked"
        elif issues:
            state = "mismatch"
        elif against:
            state = "conflict" if support else "weakened"
        elif not live:
            state = "insufficient"
        else:
            state = "supported"
        reviews.append(
            {
                "hypothesis": i,
                "status": state,
                "flags": issues[:12],
                "support": link.support if link else [],
                "against": link.against if link else [],
                "next_check": link.next_check if link else report.recommended_checks[0],
            }
        )
    return {
        "claims": reviews,
        "summary_flags": check_claim(report.summary, [x.quote for x in refs + opposing])[:12],
    }


def diagnostic_branches(signals):
    """Competing explanations for a real observation, also available before the report."""
    health, business, running = [
        signals.get(key) for key in ("health_ok", "business_ok", "process_running")
    ]
    return [
        {
            "label": "服务不可达",
            "status": "weakened"
            if health is True or business is True
            else "supported"
            if health is False and running is False
            else "insufficient",
            "check": "核实监听进程归属和健康响应；不能由此推断退出原因。",
            "sources": ["health", "process"],
        },
        {
            "label": "业务响应不符合约定",
            "status": "supported"
            if business is False
            else "weakened"
            if business is True
            else "insufficient",
            "check": "比较同一请求的预期值与实测值，复核配置版本。",
            "sources": ["business_probe", "project_file"],
        },
    ]
