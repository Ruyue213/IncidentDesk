"""Local, versioned investigation plans. Descriptions never grant tool access."""

import re
from dataclasses import dataclass

# The tokens are data, deliberately not import paths, prompts or arbitrary tool names.
_COLLECTORS = frozenset({"health", "process", "stats", "metrics", "logs", "changes"})


@dataclass(frozen=True, slots=True)
class Skill:
    id: str
    title: str
    goal: str
    terms: tuple[str, ...]
    workflow: tuple[str, ...]
    query: str
    version: str = "1"

    def steps(self, service_id: str) -> list[tuple[str, dict]]:
        """Build fresh arguments for the registered live tools, preserving their own bounds."""
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", service_id):
            raise ValueError("Invalid service scope")
        plan: list[tuple[str, dict]] = []
        for kind in self.workflow:
            if kind in _COLLECTORS:
                plan.append(("get_service_evidence", {"service_id": service_id, "source": kind}))
            elif kind == "history":
                plan.append(("get_metric_history", {}))
            elif kind == "probe":
                plan.append(("run_business_probe", {"attempts": 1}))
            elif kind == "guide":
                plan.append(("search_knowledge", {"query": self.query}))
            else:
                raise ValueError("Unregistered skill step")
        return plan


_SKILLS = (
    Skill(
        "pool",
        "连接池耗尽",
        "对比连接上限、等待队列和数据库延迟，区分连接不足与慢查询。",
        ("连接池", "获取连接", "connection pool", "pool_max", "pool timeout", "acquiretimeout"),
        ("metrics", "history", "logs", "changes", "probe", "guide"),
        "连接池上限 pool_max connection pool acquire timeout queue 慢查询",
    ),
    Skill(
        "cache",
        "缓存降级",
        "对比缓存命中率、回源负载及用户请求，区分主动绕过和缓存故障。",
        ("缓存", "cache", "redis", "命中率", "回源"),
        ("stats", "metrics", "history", "logs", "probe", "guide"),
        "缓存命中率 cache miss redis fallback 回源负载",
    ),
    Skill(
        "correctness",
        "业务结果异常",
        "对照登记的业务断言和健康接口，区分业务不符、请求失败与预期配置错误。",
        (
            "同一节点",
            "同节点",
            "距离",
            "业务断言",
            "结果错误",
            "查询异常",
            "wrong result",
            "distance",
        ),
        ("health", "probe", "changes", "logs", "guide"),
        "业务断言失败 查询异常 同一节点到自身的最短距离 self_distance 排查",
    ),
    Skill(
        "availability",
        "服务不可用",
        "分别确认进程、端口、健康和业务状态，保留无法判定退出原因的情况。",
        (
            "不可用",
            "离线",
            "宕机",
            "起不来",
            "连接拒绝",
            "拒绝连接",
            "unavailable",
            "refused",
            "503",
        ),
        ("health", "process", "probe", "logs", "guide"),
        "服务不可用 connection refused health 业务探针 进程异常退出",
    ),
    Skill(
        "deployment",
        "发布回归",
        "检查变更范围与异常时间线，并核对未受影响的请求，避免仅凭先后关系归因。",
        ("发布", "灰度", "上线", "部署", "deploy", "rollout", "release", "变更"),
        ("changes", "history", "metrics", "logs", "probe", "guide"),
        "发布回归 deployment change regression 灰度 实例 配置",
    ),
    Skill(
        "latency",
        "延迟回归",
        "用同负载历史和当前观测定位延迟来源，区分排队、重试和依赖变慢。",
        ("延迟", "超时", "变慢", "回归", "卡顿", "耗时", "慢", "p95", "p99", "latency", "timeout"),
        ("history", "metrics", "stats", "probe", "logs", "guide"),
        "延迟回归 latency p95 timeout queue retries downstream",
    ),
    Skill(
        "general",
        "综合排查",
        "核对健康接口、业务断言和错误范围，不把采集缺失解释为正常。",
        (),
        ("health", "probe", "metrics", "logs", "guide"),
        "服务故障排查 health 业务断言 错误率",
    ),
)


def select_skill(question: str, skill_id: str = "auto") -> Skill:
    """Prefer the specific symptom over generic terms such as timeout or deployment."""
    query = question.casefold()
    for skill in _SKILLS:
        if skill_id == skill.id or (
            skill_id == "auto" and (not skill.terms or any(term in query for term in skill.terms))
        ):
            return skill
    raise ValueError("Unknown investigation skill")


def skill_catalog() -> list[dict]:
    return [
        {
            "id": skill.id,
            "version": skill.version,
            "title": skill.title,
            "goal": skill.goal,
            "tools": [name for name, _ in skill.steps("project")],
            "workflow": list(skill.workflow),
        }
        for skill in _SKILLS
    ]
