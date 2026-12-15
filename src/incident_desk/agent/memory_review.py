"""Local-only draft extraction, reviewed relations and derived experience views."""

from collections import defaultdict
from typing import Annotated

from pydantic import Field, StringConstraints

from incident_desk.agent.memory_rank import normalized, suggest_relation
from incident_desk.cloud_policy import scrub_text
from incident_desk.extensions.skills import select_skill
from incident_desk.schemas import StrictModel

Required = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class CaseFields(StrictModel):
    symptoms: Required
    cause: Required
    signals: str = Field(default="", max_length=300)
    counter_evidence: str = Field(default="", max_length=300)
    resolution: str = Field(default="", max_length=300)
    verification: str = Field(default="", max_length=300)
    scope: Required


def cleaned(fields, project):
    values = CaseFields.model_validate(fields).model_dump()
    return CaseFields.model_validate(
        {name: scrub_text(value.strip(), project.cloud_policy) for name, value in values.items()}
    ).model_dump()


def draft_case(run, project, revision):
    """Extract local suggestions without a network call, quotes or private operator notes."""
    diagnosis = run["diagnosis"]
    hypotheses = diagnosis.get("hypotheses") or []
    summary = diagnosis.get("summary") or ""

    def short(value):
        return scrub_text(" ".join(value.split()), project.cloud_policy)[:300]

    cause = short(hypotheses[0] if hypotheses else summary)
    symptoms = short(run["request"]["question"])
    if not cause or not symptoms:
        return None
    receipt = run.get("action_receipt") or {}
    operation = run.get("operation") or {}
    action = (operation.get("params") or {}).get("request", {}).get("action")
    resolution = (
        {"restart_service": "审批后重启服务", "update_config": "审批后更新配置"}.get(action, "")
        if receipt.get("status") == "SUCCEEDED"
        else ""
    )
    fields = CaseFields(
        symptoms=symptoms,
        cause=cause,
        signals=short(summary),
        counter_evidence=(
            "报告存在反证，请核对后补充" if diagnosis.get("contradicting_evidence") else ""
        ),
        resolution=resolution,
        verification="已引用最新通过的业务复验，请在同一环境重新核查",
        scope=short(f"{project.id} / v{project.version}"),
    )
    note = f"现象：{symptoms[:105]}。排查方向：{cause[:150]}。{fields.verification}。"
    return dict(fields=fields.model_dump(), note=note, revision=revision)


_REASONS = {
    "duplicate": "合并展示，保留两份来源，仅召回首条",
    "complement": "补充核查线索，分别保留",
    "conflict": "暂停双方召回，待人工核对",
    "supersede": "由首条取代第二条",
}


def link(source, target, kind):
    return dict(source=source, target=target, kind=kind, reason=_REASONS[kind])


def derive(items, relations):
    """Only human-confirmed edges change eligibility. Eliminate all-pairs scans."""
    related = {frozenset((r["source"], r["target"])) for r in relations}
    by_key = defaultdict(list)
    patterns = defaultdict(list)
    suggestions = []
    for item in items:
        fields = item["fields"]
        if fields and item["state"] == "active":
            key = (normalized(fields["scope"]), normalized(fields["cause"]))
            patterns[key].append(item)
        if len(suggestions) >= 20 or item["state"] != "active":
            continue
        keys = [("note", normalized(item["note"]))]
        if fields:
            scope = normalized(fields["scope"])
            for name in ("cause", "symptoms"):
                keys.append((name, scope, normalized(fields[name])))
        candidates = {}
        for key in keys:
            for other in by_key[key][-8:]:
                candidates[other["run_id"]] = other
            by_key[key].append(item)
        for source, other in candidates.items():
            if frozenset((source, item["run_id"])) in related:
                continue
            kind = suggest_relation(other, item)
            if kind:
                suggestions.append(link(source, item["run_id"], kind))
                break
    groups = [
        dict(
            cause=group[0]["fields"]["cause"],
            scope=group[0]["fields"]["scope"],
            sources=[entry["run_id"] for entry in group],
            skill=select_skill(
                group[0]["fields"]["cause"] + " " + group[0]["fields"]["symptoms"]
            ).title,
        )
        for group in patterns.values()
        if len(group) > 1
    ]
    return groups, suggestions
