"""Reviewed case hints, scoped by project registration and current outcome revision."""

import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from incident_desk.cloud_policy import scrub_text
from incident_desk.knowledge.embeddings import EmbeddingUnavailable, LocalEmbeddings
from incident_desk.knowledge.vectors import pack_vector, unpack_vector
from incident_desk.outcomes import OutcomeStore
from incident_desk.projects import ProjectNotFound, ProjectStore
from incident_desk.verification import latest_probe, probe_result


def _terms(text):
    words = set(re.findall(r"[a-z0-9_]{2,}", text.casefold()))
    for phrase in re.findall(r"[\u4e00-\u9fff]+", text):
        words.update(phrase[i : i + 2] for i in range(len(phrase) - 1))
    return words


class CaseMemory:
    """Only the reviewed short note enters a future model context, never a previous quote."""

    def __init__(self, settings):
        self.db = settings.app_db
        self.encoder = LocalEmbeddings(settings.local_dir)
        self.projects = ProjectStore(settings.local_dir)

    def _current(self, project):
        try:
            return self.projects.get(project.id).digest == project.digest
        except ProjectNotFound:
            return False

    @contextmanager
    def connection(self):
        if self.db.is_symlink():
            raise ValueError("private database required")
        # OutcomeStore owns its table schema even before the first annotation.
        with OutcomeStore(self.db)._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS reviewed_cases (
                run_id TEXT PRIMARY KEY REFERENCES runs(id), project TEXT NOT NULL,
                project_version INTEGER NOT NULL, revision INTEGER NOT NULL, note TEXT NOT NULL,
                expires_at TEXT NOT NULL, created_at TEXT NOT NULL,
                vector BLOB, fingerprint TEXT)""")
            db.execute("""CREATE INDEX IF NOT EXISTS reviewed_cases_by_project
                          ON reviewed_cases(project, project_version, created_at DESC)""")
            yield db

    @staticmethod
    def _fresh(db, run_id):
        rows = db.execute(
            """SELECT snapshot_json FROM evidence_snapshots WHERE run_id=?
                AND json_extract(snapshot_json, '$.source')='business_probe'
                AND json_extract(snapshot_json, '$.provenance.purpose')=
                    'operator_outcome_verification' ORDER BY rowid""",
            (run_id,),
        )
        return latest_probe(json.loads(row[0]) for row in rows)

    def _verified(self, db, run_id, revision, project):
        row = db.execute(
            """SELECT o.revision,o.payload_json FROM outcomes o JOIN runs r ON o.run_id=r.id
                WHERE o.run_id=? AND r.status='SUCCEEDED' AND r.diagnosis_json IS NOT NULL
                AND json_extract(r.request_json, '$.mode')='live'
                AND json_extract(r.request_json, '$.service_id')=?
                AND json_extract(r.request_json, '$.project_version')=?
                ORDER BY o.revision DESC LIMIT 1""",
            (run_id, project.id, project.version),
        ).fetchone()
        if not row or revision != row["revision"]:
            return False
        data = json.loads(row["payload_json"])
        probe = self._fresh(db, run_id)
        return bool(
            data["diagnosis_assessment"] == "confirmed"
            and data["recovery_assessment"] == "verified"
            and probe
            and probe["provenance"].get("business_ok") is True
            and probe_result(probe) is True
            and any(
                ref["id"] == probe["id"] and str(probe["version"]) == ref["version"]
                for ref in data["verification_references"]
            )
        )

    def _encode(self, text, kind):
        if self.encoder.status()["state"] == "ready":
            try:
                return self.encoder.encode([text], kind=kind)[0]
            except EmbeddingUnavailable:
                pass
        return None

    def approve(self, run, project, revision, note, days):
        request = run["request"]
        if (
            not self._current(project)
            or run["status"] != "SUCCEEDED"
            or request["mode"] != "live"
            or (request["service_id"], request.get("project_version"))
            != (project.id, project.version)
        ):
            raise ValueError("Project or run changed")
        note = scrub_text(note.strip(), project.cloud_policy)
        if not 5 <= len(note) <= 400 or not 1 <= days <= 90:
            raise ValueError("Invalid case note")
        vector = self._encode(note, "passage") if project.retrieval_mode != "lexical" else None
        encoded = pack_vector(vector) if vector else None
        now = datetime.now(UTC)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._current(project) or not self._verified(db, run["id"], revision, project):
                raise ValueError("Review and cite the latest successful business verification")
            db.execute(
                """INSERT INTO reviewed_cases VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(run_id) DO UPDATE SET revision=excluded.revision,note=excluded.note,
                expires_at=excluded.expires_at,created_at=excluded.created_at,
                vector=excluded.vector,fingerprint=excluded.fingerprint""",
                (
                    run["id"],
                    project.id,
                    project.version,
                    revision,
                    note,
                    (now + timedelta(days=days)).isoformat(),
                    now.isoformat(),
                    encoded,
                    self.encoder.fingerprint if vector else None,
                ),
            )

    def forget(self, run_id):
        with self.connection() as db:
            db.execute("DELETE FROM reviewed_cases WHERE run_id=?", (run_id,))

    def _active(self, project):
        if not self._current(project):
            return []
        with self.connection() as db:
            db.execute("BEGIN")
            now = datetime.now(UTC).isoformat()
            rows = db.execute(
                "SELECT * FROM reviewed_cases WHERE project=? AND project_version=? "
                "AND expires_at>? ORDER BY created_at DESC LIMIT 100",
                (project.id, project.version, now),
            ).fetchall()
            return [
                dict(row)
                for row in rows
                if self._verified(db, row["run_id"], row["revision"], project)
            ]

    def list_cases(self, project):
        return [
            {k: row[k] for k in ("run_id", "note", "revision", "expires_at", "created_at")}
            for row in self._active(project)
        ]

    def recall(self, project, question):
        rows = self._active(project)
        dense = any(r["fingerprint"] == self.encoder.fingerprint for r in rows)
        query = self._encode(question, "query") if dense else None
        terms = _terms(question)
        matches = []
        for row in rows:
            other = _terms(row["note"])
            score = len(terms & other) / max(1, len(terms | other))
            if query and row["fingerprint"] == self.encoder.fingerprint:
                try:
                    vector = unpack_vector(row["vector"], len(query))
                except ValueError:
                    # A corrupt optional embedding must not suppress lexical evidence.
                    pass
                else:
                    cosine = sum(x * y for x, y in zip(query, vector, strict=True))
                    score += max(0, cosine - 0.82)
            if score >= 0.08:
                matches.append((score, row))
        ranked = sorted(matches, key=lambda pair: pair[0], reverse=True)
        # Recheck revocation after potentially slow local inference.
        current = {r["run_id"]: r for r in self._active(project)} if ranked else {}
        hints = []
        for _, row in ranked:
            if current.get(row["run_id"]) != row or row["note"] in hints:
                continue
            hints.append(row["note"])
            if len(hints) == 3:
                break
        return hints
