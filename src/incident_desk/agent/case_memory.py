"""Evidence-gated, project-scoped case memory. The model sees only reviewed short notes."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from incident_desk.agent.memory_rank import RANK_VERSION, rank_cases
from incident_desk.agent.memory_review import cleaned, derive, draft_case
from incident_desk.agent.memory_store import (
    audit,
    decision_token,
    ensure_schema,
    snapshot,
    token,
    verified,
)
from incident_desk.cloud_policy import scrub_text
from incident_desk.extensions.skills import skill_catalog
from incident_desk.knowledge.embeddings import EmbeddingUnavailable, LocalEmbeddings
from incident_desk.knowledge.vectors import pack_vector
from incident_desk.outcomes import TERMINAL, OutcomeStore
from incident_desk.projects import ProjectNotFound, ProjectStore
from incident_desk.verification import latest_probe

_UNSET = object()


class CaseMemory:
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
        with OutcomeStore(self.db)._connect() as db:
            ensure_schema(db)
            yield db

    @staticmethod
    def _verified(db, run_id, revision, project):
        row = db.execute(
            """SELECT o.revision,o.payload_json FROM outcomes o JOIN runs r ON o.run_id=r.id
                WHERE o.run_id=? AND r.status='SUCCEEDED' AND r.diagnosis_json IS NOT NULL
                AND json_extract(r.request_json, '$.mode')='live'
                AND json_extract(r.request_json, '$.service_id')=?
                AND json_extract(r.request_json, '$.project_version')=?
                ORDER BY o.revision DESC LIMIT 1""",
            (run_id, project.id, project.version),
        ).fetchone()
        if not row or row["revision"] != revision:
            return False
        probes = db.execute(
            """SELECT snapshot_json FROM evidence_snapshots WHERE run_id=?
                AND json_extract(snapshot_json, '$.source')='business_probe'
                AND json_extract(snapshot_json, '$.provenance.purpose')=
                    'operator_outcome_verification' ORDER BY rowid""",
            (run_id,),
        )
        return verified(
            json.loads(row["payload_json"]), latest_probe(json.loads(p[0]) for p in probes)
        )

    def _encode(self, text, kind):
        if self.encoder.status()["state"] == "ready":
            try:
                return self.encoder.encode([text], kind=kind)[0]
            except EmbeddingUnavailable:
                pass
        return None

    def approve(self, run, project, revision, note, days, *, fields=None, expected_token=_UNSET):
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
        structured = cleaned(fields, project) if fields is not None else None
        vector = self._encode(note, "passage") if project.retrieval_mode != "lexical" else None
        encoded = pack_vector(vector) if vector else None
        run_id = run["id"]
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._current(project) or not self._verified(db, run_id, revision, project):
                raise ValueError("Review and cite the latest successful business verification")
            now = datetime.now(UTC)
            old = db.execute(
                """SELECT * FROM reviewed_cases WHERE run_id=? AND expires_at>?
                           AND revision=?""",
                (run_id, now.isoformat(), revision),
            ).fetchone()
            if expected_token is not _UNSET and (token(old) if old else None) != expected_token:
                raise ValueError("Case changed")
            # Cascades remove structured fields and decisions tied to the previous note.
            db.execute("DELETE FROM reviewed_cases WHERE run_id=?", (run_id,))
            db.execute(
                """INSERT INTO reviewed_cases VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    run_id,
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
            if structured:
                row = db.execute(
                    "SELECT * FROM reviewed_cases WHERE run_id=?", (run_id,)
                ).fetchone()
                db.execute(
                    "INSERT INTO case_fields VALUES(?,?,?)",
                    (run_id, token(row), json.dumps(structured, ensure_ascii=False)),
                )

    def forget(self, run_id, expected_token=None):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM reviewed_cases WHERE run_id=?", (run_id,)).fetchone()
            if expected_token and row and token(row) != expected_token:
                raise ValueError("Case changed")
            db.execute("DELETE FROM reviewed_cases WHERE run_id=?", (run_id,))

    def list_cases(self, project):
        if not self._current(project):
            return []
        with self.connection() as db:
            db.execute("BEGIN")
            items, _ = snapshot(db, project, feedback=False)
            return [
                {k: r[k] for k in ("run_id", "note", "revision", "expires_at", "created_at")}
                for r in items.values()
                if r["state"] == "active"
            ]

    def center(self, run, project):
        with self.connection() as db:
            db.execute("BEGIN")
            if not self._current(project):
                raise ValueError("Project changed")
            items, links = snapshot(db, project)
            run_id = run["id"]
            revision = db.execute(
                "SELECT max(revision) FROM outcomes WHERE run_id=?", (run_id,)
            ).fetchone()[0]
            draft = None
            if revision and self._verified(db, run_id, revision, project):
                draft = draft_case(run, project, revision)
            hits = audit(db, run_id, items)
            receipt = db.execute(
                """SELECT engine,experimental,candidates,created_at FROM case_recall
                               WHERE consumer=?""",
                (run_id,),
            ).fetchone()
            working = db.execute(
                "SELECT COUNT(*) FROM evidence_snapshots WHERE run_id=?", (run_id,)
            ).fetchone()[0]
        request = run["request"]
        mode = (
            "experimental"
            if request.get("memory_experimental")
            else "standard"
            if request.get("use_memory")
            else "off"
        )
        rows = list(items.values())
        patterns, suggestions = derive(rows, links)
        return dict(
            items=rows,
            draft=draft,
            relations=links,
            suggestions=suggestions,
            audit=hits,
            receipt=dict(receipt) if receipt else None,
            mode=mode,
            layers=dict(
                working=working,
                episodes=len(rows),
                patterns=patterns,
                skills=[r["title"] for r in skill_catalog()],
                procedures=[
                    {k: r[k] for k in ("id", "title", "goal", "workflow", "version")}
                    for r in skill_catalog()
                ],
            ),
        )

    def relate(self, project, decision):
        source, target = decision.source, decision.target
        if source == target:
            raise ValueError("Different sources required")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._current(project):
                raise ValueError("Project changed")
            items, links = snapshot(db, project, feedback=False)
            if (
                items.get(source, {}).get("token") != decision.source_token
                or items.get(target, {}).get("token") != decision.target_token
            ):
                raise ValueError("Case changed")
            pair = json.dumps(sorted((source, target)))
            previous = next(
                (e for e in links if {e["source"], e["target"]} == {source, target}), None
            )
            expected = previous["decision_token"] if previous else None
            if expected != decision.expected_relation or (
                not previous and decision.kind == "clear"
            ):
                raise ValueError("Relationship changed")
            if previous:
                db.execute("DELETE FROM case_holds WHERE decision_token=?", (expected,))
                db.execute("DELETE FROM case_relations WHERE pair=?", (pair,))
            if decision.kind == "clear":
                return
            # Never hide a source that already represents another reviewed case.
            if decision.kind in {"duplicate", "supersede"}:
                if db.execute(
                    "SELECT 1 FROM case_holds WHERE run_id IN (?,?)", (source, target)
                ).fetchone():
                    raise ValueError("Release the current hold before merging")
                if db.execute(
                    """SELECT 1 FROM case_relations WHERE source=?
                      AND kind IN ('duplicate','supersede')""",
                    (target,),
                ).fetchone():
                    raise ValueError("Clear existing merge first")
            stamp = datetime.now(UTC).isoformat()
            db.execute(
                "INSERT INTO case_relations VALUES(?,?,?,?,?,?,?)",
                (
                    pair,
                    source,
                    target,
                    decision.source_token,
                    decision.target_token,
                    decision.kind,
                    stamp,
                ),
            )
            if decision.kind == "complement":
                return
            states = {"supersede": "superseded", "conflict": "conflict", "duplicate": "merged"}
            for key in [source, target] if decision.kind == "conflict" else [target]:
                db.execute(
                    "INSERT INTO case_holds VALUES(?,?,?,?)",
                    (key, items[key]["token"], decision_token(pair, stamp), states[decision.kind]),
                )

    def feedback(self, run_id, project, decision):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status,request_json FROM runs WHERE id=?", (run_id,)
            ).fetchone()
            if not row or row["status"] not in TERMINAL or not self._current(project):
                raise ValueError("Requires a finished task")
            items, _ = snapshot(db, project, feedback=False)
            item = items.get(decision.source)
            if not item or item["state"] != "active" or item["token"] != decision.token:
                raise ValueError("Case changed")
            updated = db.execute(
                """UPDATE case_hits SET feedback=?,reviewed_at=?
                WHERE consumer=? AND source=? AND token=?""",
                (
                    decision.feedback,
                    datetime.now(UTC).isoformat(),
                    run_id,
                    decision.source,
                    decision.token,
                ),
            )
            if not updated.rowcount:
                raise ValueError("Case was not recalled")

    def _replay(self, db, run_id, project):
        # Only the original selected lifetimes may be replayed, including after a
        # checkpoint resume. Do not let a new, similar case replace a revoked one.
        results = []
        for row in db.execute(
            """SELECT c.*,h.token AS selected_token FROM case_hits h
                  JOIN reviewed_cases c ON c.run_id=h.source WHERE h.consumer=?
                  AND c.project=? AND c.project_version=? AND c.expires_at>?
                  AND NOT EXISTS(SELECT 1 FROM case_holds b WHERE b.run_id=c.run_id
                     AND b.token=h.token) ORDER BY h.rank""",
            (run_id, project.id, project.version, datetime.now(UTC).isoformat()),
        ):
            if token(row) == row["selected_token"] and self._verified(
                db, row["run_id"], row["revision"], project
            ):
                results.append(row["note"])
        return results

    def recall(self, project, question, *, run_id=None, experimental=False, replay_only=False):
        if not self._current(project):
            return []
        with self.connection() as db:
            db.execute("BEGIN")
            if run_id:
                task = db.execute("SELECT request_json FROM runs WHERE id=?", (run_id,)).fetchone()
                req = json.loads(task[0]) if task else {}
                if (
                    req.get("mode") != "live"
                    or not req.get("use_memory")
                    or req.get("service_id") != project.id
                    or req.get("project_version") != project.version
                    or req.get("question") != question
                    or req.get("memory_experimental", False) != experimental
                ):
                    return []
                if db.execute("SELECT 1 FROM case_recall WHERE consumer=?", (run_id,)).fetchone():
                    return self._replay(db, run_id, project)
            if replay_only:
                return []
            items, _ = snapshot(db, project, vectors=True, feedback=experimental)
        rows = []
        dense = False
        for item in items.values():
            if item["state"] != "active" or item["run_id"] == run_id:
                continue
            if item.pop("fingerprint") != self.encoder.fingerprint:
                item.pop("vector")
            dense |= bool(item.get("vector"))
            rows.append(item)
        query = self._encode(question, "query") if dense else None
        ranked = rank_cases(question, rows, experimental=experimental, query_vector=query)
        # Encode outside the transaction. Recheck revocation, latest probe and relations
        # before committing a payload-free receipt, including a deliberate empty result.
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE" if run_id else "BEGIN")
            if not self._current(project):
                return []
            if run_id:
                if db.execute("SELECT 1 FROM case_recall WHERE consumer=?", (run_id,)).fetchone():
                    return self._replay(db, run_id, project)
                db.execute(
                    "INSERT INTO case_recall VALUES(?,?,?,?,?)",
                    (run_id, RANK_VERSION, experimental, len(rows), datetime.now(UTC).isoformat()),
                )
            hints = []
            for hit in ranked:
                key = hit["run_id"]
                original = items[key]
                row = db.execute(
                    """SELECT * FROM reviewed_cases c WHERE run_id=?
                    AND project=? AND project_version=? AND expires_at>?
                    AND NOT EXISTS(SELECT 1 FROM case_holds WHERE run_id=c.run_id AND token=?)""",
                    (
                        key,
                        project.id,
                        project.version,
                        datetime.now(UTC).isoformat(),
                        original["token"],
                    ),
                ).fetchone()
                if (
                    not row
                    or original["token"] != token(row)
                    or not self._verified(db, key, row["revision"], project)
                ):
                    continue
                hints.append(row["note"])
                if run_id:
                    db.execute(
                        """INSERT INTO case_hits
                        (consumer,source,token,rank,score,lexical,dense,adjustment)
                        VALUES(?,?,?,?,?,?,?,?)""",
                        (
                            run_id,
                            key,
                            original["token"],
                            len(hints),
                            hit["score"],
                            hit["lexical"],
                            hit["dense"],
                            hit["adjustment"],
                        ),
                    )
            return hints
