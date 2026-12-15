"""Opt-in, deterministic query expansion and runbook evidence screening.

Keep the original semantic query intact. Alias groups only expand BM25 and count
as ONE query concept, so adding a synonym cannot inflate the coverage score.
"""

import re
import unicodedata

from incident_desk.knowledge.embeddings import FINGERPRINT
from incident_desk.knowledge.retrieval_config import ADAPTIVE_VERSION, RERANKER_FINGERPRINT
from incident_desk.knowledge.store import tokenize

# Conservative operational vocabulary. No model calls, document text or learned
# production terms are used for expansion. Changes require a new policy revision.
_GROUPS = (
    ("latency", "delay", "延迟", "时延", "耗时"),
    ("slow", "slowness", "变慢", "缓慢"),
    ("timeout", "timeouts", "超时"),
    ("retries", "retry", "重试"),
    ("queue", "排队", "队列"),
    ("backlog", "积压"),
    ("saturation", "饱和"),
    ("pool", "连接池"),
    ("connection", "connections", "连接"),
    ("availability", "可用性"),
    ("health", "健康", "探活"),
    ("memory", "内存"),
    ("cache", "缓存"),
    ("disk", "磁盘"),
    ("quota", "配额"),
    ("configuration", "config", "配置"),
    ("release", "deployment", "部署", "发布"),
    ("certificate", "证书"),
    ("downstream", "下游"),
    ("dependency", "依赖"),
    ("database", "数据库"),
    ("distance", "距离"),
    ("node", "节点"),
    ("leak", "泄漏", "泄露"),
)
_ALIASES = {term: group for group in _GROUPS for term in group}
_STOP = frozenset(
    "and are as at before by for from how in is it of on or should that the this to what "
    "when where which why with without incident service request requests check evidence "
    "an be can do does has have our their was would 请 检查 核对 诊断 如何 是 什么 问题 异常 "
    "证据 服务 请求 请问 排查 这个 支持 需要 是否 原因 为什么 哪些 当前".split()
)
_IDENTIFIER = re.compile(r"(?<![a-z0-9_])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![a-z0-9_])")
# Secondary semantic anchors for multilingual queries with little word overlap.
# These are version-specific heuristics, not probabilities or guarantees of relevance.
MIN_E5 = 0.84
MIN_LOGIT = -4.0


def _normalized(text):
    return unicodedata.normalize("NFKC", text).lower()


class QueryPlan:
    def __init__(self, query, config, filtered_chunks):
        self.active = config.policy_version == ADAPTIVE_VERSION and config.adaptive
        self.query = query
        self.groups = []
        self.identifiers = set()
        self.trace = {
            "enabled": self.active,
            "policy": config.policy_version,
            "filtered_chunks": filtered_chunks,
            "rewritten": False,
            "rerank_reason": "disabled",
            "coverage": 0.0,
            "threshold": config.min_evidence_coverage,
            "abstained": False,
            "reason": "disabled",
        }
        if not self.active:
            return
        original = tokenize(query)[:64]
        self.identifiers = set(_IDENTIFIER.findall(_normalized(query)))
        self.groups = list(
            dict.fromkeys(
                _ALIASES.get(term, (term,))
                for term in original
                if len(term) > 1 and term not in _STOP
            )
        )
        added = [term for group in self.groups for term in group if term not in original][
            : min(12, 64 - len(original))
        ]
        if added:
            self.trace["rewritten"] = True
            self.query = " ".join([query, *added])

    def _coverage(self, chunk):
        # Terms in path metadata can aid recall but cannot substantiate an answer.
        terms = set(tokenize(chunk["content"]))
        count = sum(not terms.isdisjoint(group) for group in self.groups)
        return count / max(1, len(self.groups))

    def should_rerank(self, ranked, lookup):
        if not self.active:
            return bool(ranked)
        if not self.groups:
            reason = "no_query_terms"
        elif not ranked:
            reason = "no_candidates"
        elif len(ranked) == 1:
            reason = "single_candidate"
        elif self._coverage(lookup[ranked[0][0]]) == 1 and all(
            self._coverage(lookup[identity]) <= 0.5 for identity, _ in ranked[1:]
        ):
            reason = "clear_leader"
        else:
            reason = "ambiguous"
        self.trace["rerank_reason"] = reason
        return reason == "ambiguous"

    def admit(self, selected, lookup, scores, model_fingerprint, rerank_fingerprint):
        if not self.active:
            return True
        coverage = max((self._coverage(lookup[key]) for key in selected), default=0.0)
        self.trace["coverage"] = round(coverage, 6)
        # Match identifiers literally in the text even if a semantically related
        # chunk has a high score. Do not guess that e.g. two error codes are aliases.
        found = {
            identifier
            for key in selected
            for identifier in _IDENTIFIER.findall(_normalized(lookup[key]["content"]))
        }
        if not self.groups:
            reason = "no_query_terms"
        elif not selected:
            reason = "no_candidates"
        elif self.identifiers - found:
            reason = "missing_identifier"
        elif coverage >= self.trace["threshold"]:
            reason = "lexical_support"
        elif any(
            (model_fingerprint == FINGERPRINT and scores[key].get("dense", -1) >= MIN_E5)
            or (
                rerank_fingerprint == RERANKER_FINGERPRINT
                and scores[key].get("cross_encoder", -float("inf")) >= MIN_LOGIT
            )
            for key in selected
        ):
            reason = "semantic_support"
        else:
            reason = "below_threshold"
        accepted = reason in {"lexical_support", "semantic_support"}
        self.trace.update(reason=reason, abstained=not accepted)
        return accepted
