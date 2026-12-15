"""Offline, bounded tool sequence for the disposable RouteLab investigation."""

import json

from incident_desk.agent.budget import CallLedger
from incident_desk.agent.reliability_model import ReliabilityModel

PROJECT_ID = "route-demo"
QUESTION = (
    "RouteLab 健康检查正常，但同一节点到自身的距离查询异常。"
    "请核对业务探针、配置与排障手册，提出修复方案并等待我批准。"
)
CONFIG_FILE = "route.json"
FIXED_CONFIG = json.dumps({"self_distance": 0}, indent=2) + "\n"
FAULTY_CONFIG = json.dumps({"self_distance": 1}, indent=2) + "\n"
RULE = "同一节点到自身的最短距离必须为 0"


def reference(item, quote):
    if quote not in item["content"]:
        raise ValueError("The expected RouteLab observation was not collected")
    return {"id": item["id"], "version": item["version"], "quote": quote}


class InterviewModel(ReliabilityModel):
    """Request real tools, then cite only their captured outputs."""

    model_name: str = "routelab-offline-script-v1"

    def next_call(self, request, results):
        if request["service_id"] != PROJECT_ID or request["question"] != QUESTION:
            raise ValueError("The interview model handles a single isolated scenario")
        sequence = [
            ("get_service_evidence", {"service_id": PROJECT_ID, "source": "health"}),
            ("run_business_probe", {"attempts": 1}),
            ("read_project_file", {"path": CONFIG_FILE}),
            ("search_knowledge", {"query": "同一节点到自身的最短距离异常 self_distance 排查"}),
        ]
        if len(results) < len(sequence):
            return sequence[len(results)]

        health, probe, config, guide = [json.loads(message.content) for message in results[:4]]
        health_item = health["items"][0]
        probe_item = probe["items"][0]
        config_item = config["items"][0]
        rule = next((item for item in guide["items"] if RULE in item["content"]), None)
        if (
            health_item["provenance"].get("http_status") != 200
            or probe.get("business_ok") is not False
            or not config.get("editable")
            or config_item["content"] != FAULTY_CONFIG
            or rule is None
        ):
            raise ValueError("The isolated scenario did not match the required evidence")
        supporting = [
            reference(probe_item, '"distance": 1'),
            reference(config_item, '"self_distance": 1'),
            reference(rule, RULE),
        ]
        health_ref = reference(health_item, '"status": "ok"')
        if len(results) == len(sequence):
            return "propose_service_action", {
                "action": "update_config",
                "reason": (
                    "健康接口返回 200，但同一节点的距离实测为 1。"
                    "排障手册要求返回 0，建议将 RouteLab 的 self_distance 从 1 改为 0。"
                    "服务逐次读取配置，写入后须用相同请求复验。"
                ),
                "path": CONFIG_FILE,
                "expected_sha256": config_item["provenance"]["file_sha256"],
                "content": FIXED_CONFIG,
                "references": [*supporting, health_ref],
            }
        return "Diagnosis", {
            "summary": (
                "诊断时 RouteLab 健康检查显示正常，但同一节点到自身的距离实测为 1，"
                "与手册规定的 0 冲突。采集到的 self_distance 配置值为 1。"
            ),
            "hypotheses": [
                "自距离配置偏离手册约定，导致同节点查询返回错误结果。",
                "服务整体不可用可能导致查询异常，但健康检查结果削弱了这一解释。",
            ],
            "supporting_evidence": supporting,
            "contradicting_evidence": [health_ref],
            "bindings": [
                {
                    "hypothesis": 0,
                    "support": [0, 1, 2],
                    "against": [],
                    "next_check": "写入配置后重新执行相同查询，并对比距离。",
                },
                {
                    "hypothesis": 1,
                    "support": [],
                    "against": [0],
                    "next_check": "核对其他请求，区分业务结果错误和整体不可用。",
                },
            ],
            "missing_information": ["当前探针仅覆盖节点 1 的自距离，其他路径需要单独验证。"],
            "recommended_checks": ["核对操作回执，重新运行只读业务探针，确认距离是否恢复为 0。"],
            "needs_human": True,
            "ticket_draft": None,
        }


def make_interview_model(settings, run_id):
    model = InterviewModel()
    model._run_id = run_id
    model._ledger = CallLedger(settings.app_db, settings)
    return model
