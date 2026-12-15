"""Additive SQLite schema for case review, rank receipts and operator feedback."""

import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime

from incident_desk.agent.memory_review import link
from incident_desk.verification import latest_probe, probe_result


def ensure_schema(db):
    # Keep the original nine-column table readable by previous local installations.
    db.execute("""CREATE TABLE IF NOT EXISTS reviewed_cases (
         run_id TEXT PRIMARY KEY REFERENCES runs(id), project TEXT NOT NULL,
         project_version INTEGER NOT NULL, revision INTEGER NOT NULL, note TEXT NOT NULL,
         expires_at TEXT NOT NULL, created_at TEXT NOT NULL,
         vector BLOB, fingerprint TEXT)""")
    db.execute("""CREATE INDEX IF NOT EXISTS reviewed_cases_by_project
        ON reviewed_cases(project, project_version, created_at DESC)""")
    db.execute("""CREATE TABLE IF NOT EXISTS case_fields(
        run_id TEXT PRIMARY KEY REFERENCES reviewed_cases(run_id) ON DELETE CASCADE,
        token TEXT NOT NULL, fields TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS case_relations(
        pair TEXT PRIMARY KEY, source TEXT NOT NULL REFERENCES reviewed_cases(run_id)
            ON DELETE CASCADE, target TEXT NOT NULL REFERENCES reviewed_cases(run_id)
            ON DELETE CASCADE, source_token TEXT NOT NULL, target_token TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('duplicate','complement','conflict','supersede')),
        decided_at TEXT NOT NULL)""")
    # A peer's expiry or deletion must never lift a confirmed quarantine.
    db.execute("""CREATE TABLE IF NOT EXISTS case_holds(
        run_id TEXT NOT NULL REFERENCES reviewed_cases(run_id) ON DELETE CASCADE,
        token TEXT NOT NULL, decision_token TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('conflict','merged','superseded')),
        PRIMARY KEY(run_id,decision_token))""")
    db.execute("""CREATE TABLE IF NOT EXISTS case_recall(
        consumer TEXT PRIMARY KEY REFERENCES runs(id), engine TEXT NOT NULL,
        experimental INTEGER NOT NULL, candidates INTEGER NOT NULL, created_at TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS case_hits(
        consumer TEXT NOT NULL REFERENCES case_recall(consumer),
        source TEXT NOT NULL REFERENCES runs(id), token TEXT NOT NULL, rank INTEGER NOT NULL,
        score REAL NOT NULL, lexical REAL NOT NULL, dense REAL, adjustment REAL NOT NULL,
        feedback TEXT CHECK(feedback IN ('helpful','irrelevant','misleading','outdated')),
        reviewed_at TEXT, PRIMARY KEY(consumer,source), UNIQUE(consumer,rank))""")
    db.execute("CREATE INDEX IF NOT EXISTS case_hit_feedback ON case_hits(source,token,feedback)")


def decision_token(pair, stamp):
    return hashlib.sha256((pair + stamp).encode()).hexdigest()


def token(row):
    # Re-approval of identical text creates a new lifetime; stale feedback cannot carry over.
    return hashlib.sha256(
        json.dumps([row[k] for k in ("run_id", "revision", "created_at", "note")]).encode()
    ).hexdigest()


def verified(payload, probe):
    return bool(
        payload["diagnosis_assessment"] == "confirmed"
        and payload["recovery_assessment"] == "verified"
        and probe
        and probe["provenance"].get("business_ok") is True
        and probe_result(probe) is True
        and any(
            ref["id"] == probe["id"] and str(probe["version"]) == ref["version"]
            for ref in payload["verification_references"]
        )
    )


def snapshot(db, project, *, vectors=False, feedback=True):
    """Read eligibility in one snapshot. Never issue one statement per case/probe."""
    params = (project.id, project.version, datetime.now(UTC).isoformat())
    probes = defaultdict(list)
    for row in db.execute(
        """SELECT c.run_id, e.snapshot_json FROM reviewed_cases c
        JOIN evidence_snapshots e ON e.run_id=c.run_id
        WHERE c.project=? AND c.project_version=? AND c.expires_at>?
        AND json_extract(e.snapshot_json,'$.source')='business_probe'
        AND json_extract(e.snapshot_json,'$.provenance.purpose')='operator_outcome_verification'
        ORDER BY e.rowid""",
        params,
    ):
        probes[row["run_id"]].append(json.loads(row["snapshot_json"]))
    cols = ",c.vector,c.fingerprint" if vectors else ""
    sql = f"""SELECT c.run_id,c.note,c.revision,c.created_at,c.expires_at,
        f.fields,f.token AS field_token,o.payload_json {cols}
        FROM reviewed_cases c JOIN runs r ON r.id=c.run_id
        JOIN outcomes o ON o.run_id=c.run_id AND o.revision=c.revision
        LEFT JOIN case_fields f ON f.run_id=c.run_id
        WHERE c.project=? AND c.project_version=? AND c.expires_at>?
        AND r.status='SUCCEEDED' AND r.diagnosis_json IS NOT NULL
        AND json_extract(r.request_json,'$.mode')='live'
        AND json_extract(r.request_json,'$.service_id')=c.project
        AND json_extract(r.request_json,'$.project_version')=c.project_version
        AND NOT EXISTS (SELECT 1 FROM outcomes newer WHERE newer.run_id=o.run_id
            AND newer.revision>o.revision)
        ORDER BY c.created_at DESC, c.run_id"""
    items = {}
    for record in db.execute(sql, params):
        row = dict(record)
        key = row["run_id"]
        if not verified(json.loads(row.pop("payload_json")), latest_probe(probes[key])):
            continue
        case_token = token(row)
        fields = row.pop("fields")
        row.update(
            token=case_token,
            state="active",
            helpful=0,
            harmful=0,
            fields=json.loads(fields) if row.pop("field_token") == case_token else None,
        )
        items[key] = row
    relations = []
    for edge in db.execute(
        """SELECT e.* FROM case_relations e
        JOIN reviewed_cases c ON c.run_id=e.source
        WHERE c.project=? AND c.project_version=? ORDER BY e.decided_at""",
        params[:2],
    ):
        source, target, kind = edge["source"], edge["target"], edge["kind"]
        if not all(
            items.get(name, {}).get("token") == edge[key]
            for name, key in ((source, "source_token"), (target, "target_token"))
        ):
            continue
        relations.append(
            link(source, target, kind)
            | {"decision_token": decision_token(edge["pair"], edge["decided_at"])}
        )
    for hold in db.execute(
        """SELECT h.* FROM case_holds h JOIN reviewed_cases c
        ON c.run_id=h.run_id WHERE c.project=? AND c.project_version=?""",
        params[:2],
    ):
        item = items.get(hold["run_id"])
        if item and item["token"] == hold["token"] and item["state"] != "conflict":
            item["state"] = hold["state"]
    if feedback:
        for row in db.execute(
            """SELECT h.source,h.token, SUM(h.feedback='helpful') AS good,
            SUM(h.feedback IN ('misleading','outdated')) AS bad FROM case_hits h
            JOIN reviewed_cases c ON c.run_id=h.source
            WHERE c.project=? AND c.project_version=? AND h.feedback IS NOT NULL
            GROUP BY h.source,h.token""",
            params[:2],
        ):
            item = items.get(row["source"])
            if item and item["token"] == row["token"]:
                item.update(helpful=row["good"], harmful=row["bad"])
    return items, relations


def audit(db, consumer, items):
    hits = db.execute(
        """SELECT source,token,rank,score,lexical,dense,adjustment,feedback
                       FROM case_hits WHERE consumer=? ORDER BY rank""",
        (consumer,),
    )
    result = []
    for row in hits:
        item = items.get(row["source"])
        available = bool(item and item["token"] == row["token"] and item["state"] == "active")
        result.append(dict(row) | {"available": available})
    return result
