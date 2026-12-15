"""Versioned, deterministic case retrieval. Only approved notes can leave this layer."""

import math
import re
import unicodedata
from collections import Counter
from datetime import UTC, datetime
from itertools import batched

from incident_desk.knowledge.vectors import exact_scores

RANK_VERSION = "case-v1"
LIMIT = 3


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def terms(value):
    text = normalized(value)
    tokens = set(re.findall(r"[a-z0-9_]{2,}", text))
    for phrase in re.findall(r"[\u4e00-\u9fff]+", text):
        tokens.update(phrase[i : i + 2] for i in range(len(phrase) - 1))
    return tokens


def _vectors(rows, query):
    if not query:
        return {}
    result = {}
    for batch in batched((r for r in rows if r.get("vector")), 256):
        vectors = {r["run_id"]: r["vector"] for r in batch}
        try:
            result.update(exact_scores(vectors, query)[0])
        except (ValueError, TypeError, OverflowError):
            # Quarantine a malformed optional vector, not a whole batch.
            for key, value in vectors.items():
                try:
                    result.update(exact_scores({key: value}, query)[0])
                except (ValueError, TypeError, OverflowError):
                    continue
    return result


def _adjustment(row, now):
    """A bounded experimental prior. Neither impressions nor a click are approval."""
    age = max(0, (now - datetime.fromisoformat(row["created_at"])).total_seconds() / 86400)
    good, bad = row.get("helpful", 0), row.get("harmful", 0)
    # Shrink sparse feedback towards neutral. No score can change eligibility.
    return 0.12 * (good - bad) / (4 + good + bad) - 0.04 * (1 - 2 ** (-age / 45))


def rank_cases(question, rows, *, experimental=False, now=None, query_vector=None):
    """Score all eligible cases; rank ties reproducibly. No age-based candidate cap."""
    rows = [r for r in rows if r.get("state", "active") == "active"]
    q = terms(question)
    now = now or datetime.now(UTC)
    dense = _vectors(rows, query_vector)
    frequency = Counter()
    corpus = []
    for row in rows:
        fields = row.get("fields") or {}
        symptoms = terms(fields.get("symptoms", ""))
        doc = (
            terms(row["note"])
            | terms(" ".join(fields.get(k, "") for k in ("cause", "scope", "signals")))
            | symptoms
        )
        frequency.update(doc & q)
        corpus.append((row, doc, symptoms))
    weights = {t: 1 + math.log((len(rows) + 1) / (1 + frequency[t])) for t in q}
    total = sum(weights.values()) or 1

    def relevance(doc):
        overlap = doc & q
        if not overlap:
            return 0.0
        coverage = sum(weights[t] for t in sorted(overlap)) / total
        precision = len(overlap) / len(doc)
        return math.sqrt(coverage * precision)

    ranked = []
    for row, doc, symptoms in corpus:
        lexical = max(relevance(doc), relevance(symptoms))
        cosine = dense.get(row["run_id"])
        semantic = min(1.0, max(0.0, ((cosine or 0) - 0.82) / 0.18))
        if lexical < 0.18 and semantic < 0.45:
            continue
        base = lexical + (1 - lexical) * semantic
        delta = _adjustment(row, now) if experimental else 0.0
        ranked.append(
            dict(
                run_id=row["run_id"],
                note=row["note"],
                lexical=round(lexical, 6),
                dense=cosine,
                adjustment=round(delta, 6),
                score=round(base * (1 + delta), 6),
            )
        )
    ranked.sort(key=lambda r: (-r["score"], r["run_id"]))
    result = []
    seen = set()
    for item in ranked:
        key = normalized(item["note"])
        if key not in seen:
            seen.add(key)
            result.append(item)
        if len(result) == LIMIT:
            break
    return result


def _similar(a, b):
    x, y = terms(a), terms(b)
    return len(x & y) / max(1, len(x | y))


def _opposite(a, b):
    """Conservative hints for opposing assertions about the same named setting."""
    pair = r"([a-zA-Z_][\w.-]*)\s*(?:=|:)\s*(\d+(?:\.\d+)?|true|false|on|off|enabled|disabled)\b"
    x, y = dict(re.findall(pair, a)), dict(re.findall(pair, b))
    if any(x[k] != y[k] for k in x.keys() & y.keys()):
        return True
    for yes, no in (
        ("启用", "禁用"),
        ("开启", "关闭"),
        ("提高", "降低"),
        ("增大", "减小"),
        ("正常", "异常"),
        ("enabled", "disabled"),
        ("enable", "disable"),
        ("increase", "decrease"),
        ("high", "low"),
        ("true", "false"),
    ):
        for first, second in ((a, b), (b, a)):
            if yes in first and no in second and first.replace(yes, no) == second:
                return True
    return False


def suggest_relation(left, right):
    """Human review only. Similar symptoms by themselves never imply a conflict."""
    a, b = left.get("fields") or {}, right.get("fields") or {}
    if not a or not b:
        return "duplicate" if normalized(left["note"]) == normalized(right["note"]) else None
    if not a.get("scope") or normalized(a["scope"]) != normalized(b.get("scope", "")):
        return None
    symptom = _similar(a.get("symptoms", ""), b.get("symptoms", ""))
    ca, cb = (normalized(f.get("cause", "")) for f in (a, b))
    ra, rb = (normalized(f.get("resolution", "")) for f in (a, b))
    same = bool(ca and ca == cb)
    if (symptom >= 0.5 and _opposite(ca, cb)) or (same and _opposite(ra, rb)):
        return "conflict"
    if same and symptom >= 0.6 and ra == rb:
        return "duplicate"
    if same or symptom >= 0.65:
        return "complement"
    return None
