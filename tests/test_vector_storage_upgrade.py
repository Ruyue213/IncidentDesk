"""Exercise the vector storage upgrade through persisted generations and public retrieval."""

import hashlib
import json
import math
import sqlite3
import struct
from contextlib import contextmanager

import pytest

from incident_desk.knowledge.embeddings import DIMENSIONS
from incident_desk.knowledge.project_store import ProjectKnowledgeStore
from incident_desk.projects import ProjectProfile


def unit(x):
    return [x, math.sqrt(1.0 - x**2), *([0.0] * (DIMENSIONS - 2))]


class FixtureEmbeddings:
    fingerprint = "vector-upgrade-fixture-v1"

    def __init__(self):
        self.passages_encoded = []

    def status(self):
        return {"state": "ready", "dimensions": DIMENSIONS}

    def encode(self, texts, *, kind):
        if kind == "query":
            return [unit(1.0) for _ in texts]
        self.passages_encoded.extend(texts)
        return [
            unit(0.5000002 if "slightly higher" in text else 0.25 if "lower" in text else 0.5)
            for text in texts
        ]


def register(root, identity, files):
    root.mkdir()
    for name, content in files.items():
        (root / name).write_text(content)
    return ProjectProfile(id=identity, name=identity, root=root, knowledge_paths=["."])


def dense_ids(result):
    return [row["id"] for row in result["retrieval"]["candidates"]["dense"]]


def seed_v1_database(state, fingerprint):
    """Write the pre-upgrade SQLite format without using a new-code writer."""
    state.mkdir()
    project_id = "historical"
    generation = "2" * 64
    contents = {
        "a-old-note": ("queue lower old snapshot", 0.25),
        "z-old-note": ("queue old snapshot", 0.5),
    }
    with sqlite3.connect(state / "project-knowledge.db") as connection:
        connection.executescript("""
            CREATE TABLE generations (
                project_id TEXT NOT NULL, generation TEXT NOT NULL, manifest_json TEXT NOT NULL,
                created_at TEXT NOT NULL, PRIMARY KEY(project_id,generation));
            CREATE TABLE active (project_id TEXT PRIMARY KEY,generation TEXT NOT NULL);
            CREATE TABLE chunks (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL, payload_json TEXT NOT NULL);
            CREATE TABLE generation_chunks (
                project_id TEXT NOT NULL,generation TEXT NOT NULL,chunk_id TEXT NOT NULL,
                PRIMARY KEY(project_id,generation,chunk_id));
            CREATE TABLE embedding_cache (
                fingerprint TEXT NOT NULL,text_hash TEXT NOT NULL,vector_json TEXT NOT NULL,
                PRIMARY KEY(fingerprint,text_hash));
        """)
        connection.execute(
            "INSERT INTO generations VALUES (?,?,?,?)",
            (
                project_id,
                generation,
                json.dumps(
                    {
                        "schema": 1,
                        "project_id": project_id,
                        "project_version": 1,
                        "chunker": "heading-lines-320-v1",
                        "chunk_ids": list(contents),
                        "documents": [],
                        "embedding": {
                            "indexed": True,
                            "fingerprint": fingerprint,
                            "state": "ready",
                        },
                    }
                ),
                "2026-11-18T00:00:00+00:00",
            ),
        )
        connection.execute("INSERT INTO active VALUES (?,?)", (project_id, generation))
        for row_id, (content, first_component) in contents.items():
            hash_value = hashlib.sha256(content.encode()).hexdigest()
            connection.execute(
                "INSERT INTO chunks VALUES (?,?,?)",
                (
                    row_id,
                    project_id,
                    json.dumps(
                        {
                            "id": row_id,
                            "doc_id": f"doc-{row_id}",
                            "version": hash_value,
                            "path": f"{row_id}.md",
                            "content": content,
                            "terms": ["queue", "old", "snapshot"],
                            "line_start": 1,
                            "line_end": 1,
                        }
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO generation_chunks VALUES (?,?,?)", (project_id, generation, row_id)
            )
            connection.execute(
                "INSERT INTO embedding_cache VALUES (?,?,?)",
                (fingerprint, hash_value, json.dumps(unit(first_component))),
            )
    return project_id, generation


def test_existing_sqlite_generation_retrieves_and_cites_old_data_without_reembedding(tmp_path):
    state = tmp_path / "state"
    model = FixtureEmbeddings()
    project_id, generation = seed_v1_database(state, model.fingerprint)
    store = ProjectKnowledgeStore(state, embeddings=model)
    baseline = store.search(project_id, generation, "queue", mode="dense")

    assert baseline["status"] == "complete"
    assert dense_ids(baseline) == ["z-old-note", "a-old-note"]
    assert [item["content"] for item in baseline["items"]] == [
        "queue old snapshot",
        "queue lower old snapshot",
    ]
    assert all(item["provenance"]["generation"] == generation for item in baseline["items"])
    assert store.active_generation(project_id, 1) == generation
    assert not model.passages_encoded

    # A process restart must see exactly the old citation identities and results.
    again = ProjectKnowledgeStore(state, embeddings=model).search(
        project_id, generation, "queue", mode="dense"
    )
    assert again["items"] == baseline["items"]
    assert again["retrieval"]["hits"] == baseline["retrieval"]["hits"]
    assert not model.passages_encoded


def test_duplicate_and_near_tied_chunks_keep_distinct_ids_and_stable_ranks(tmp_path):
    project = register(
        tmp_path / "project",
        "same",
        {
            "first.md": "queue repeated text",
            "second.md": "queue repeated text",
            "nearby.md": "queue slightly higher similarity",
        },
    )
    model = FixtureEmbeddings()
    store = ProjectKnowledgeStore(tmp_path / "state", embeddings=model)
    index = store.ingest(project)
    assert index["chunks"] == 3
    assert sorted(model.passages_encoded) == [
        "queue repeated text",
        "queue slightly higher similarity",
    ]
    dense = store.search(project.id, index["generation"], "queue", mode="dense")
    items = dense["items"]
    assert dense["status"] == "complete"
    assert items[0]["provenance"]["relative_path"] == "nearby.md"
    assert [item["id"] for item in items[1:]] == sorted(item["id"] for item in items[1:])
    assert {item["provenance"]["relative_path"] for item in items[1:]} == {
        "first.md",
        "second.md",
    }
    assert len(set(dense_ids(dense))) == 3
    assert dense_ids(store.search(project.id, index["generation"], "queue", mode="dense")) == (
        dense_ids(dense)
    )


def test_dense_generation_isolation_shared_text_and_model_fingerprint(tmp_path):
    model = FixtureEmbeddings()
    store = ProjectKnowledgeStore(tmp_path / "state", embeddings=model)
    one = register(tmp_path / "one", "one", {"queue.md": "queue original text"})
    two = register(tmp_path / "two", "two", {"queue.md": "queue original text"})
    old_generation = store.ingest(one)["generation"]
    old = store.search(one.id, old_generation, "queue", mode="dense")["items"]
    (one.root / "queue.md").write_text("queue revised text")
    new_generation = store.ingest(one)["generation"]
    two_generation = store.ingest(two)["generation"]

    assert new_generation != old_generation
    assert store.search(one.id, old_generation, "queue", mode="dense")["items"] == old
    newest = store.search(one.id, new_generation, "queue", mode="dense")["items"]
    other = store.search(two.id, two_generation, "queue", mode="dense")["items"]
    assert newest[0]["content"] == "queue revised text"
    assert other[0]["provenance"]["project_id"] == two.id
    assert other[0]["id"] != old[0]["id"]
    assert store.search(two.id, old_generation, "queue", mode="dense")["status"] == "unavailable"
    assert model.passages_encoded == ["queue original text", "queue revised text"]

    replacement = FixtureEmbeddings()
    replacement.fingerprint = "different-embedding-revision-v2"
    different_model = ProjectKnowledgeStore(store.local_dir, embeddings=replacement)
    degraded = different_model.search(one.id, old_generation, "queue", mode="hybrid")
    assert degraded["status"] == "degraded"
    assert degraded["retrieval"]["effective_mode"] == "lexical"
    assert dense_ids(degraded) == []
    assert degraded["items"] == old


def test_near_tie_smaller_than_float32_score_ulp_preserves_dense_order(tmp_path):
    project = register(
        tmp_path / "project", "rounding", {"left.md": "queue left", "right.md": "queue right"}
    )
    cube = [0.5, 0.5, 0.5, 0.5, *([0.0] * (DIMENSIONS - 4))]

    class NearTieEmbeddings(FixtureEmbeddings):
        best_content = None

        def encode(self, texts, *, kind):
            values = [cube.copy() for _ in texts]
            if kind == "passage":
                for text, vector in zip(texts, values, strict=True):
                    if text != self.best_content:
                        vector[0] -= 2**-25  # Stored value still representable as float32.
            return values

    model = NearTieEmbeddings()
    store = ProjectKnowledgeStore(tmp_path / "state", embeddings=model)
    lexical_generation = store.ingest(project, embed=False)["generation"]
    lexical = store.search(project.id, lexical_generation, "queue", mode="lexical")
    by_id = sorted(lexical["items"], key=lambda item: item["id"])
    # Force a rounding-to-tie implementation to return the wrong result by ID.
    lower, higher = by_id
    model.best_content = higher["content"]
    generation = store.ingest(project)["generation"]
    dense = store.search(project.id, generation, "queue", mode="dense")
    assert dense_ids(dense) == [higher["id"], lower["id"]]


def test_dense_retrieval_can_run_without_numpy_on_optional_dependency_boundary(
    tmp_path, monkeypatch
):
    from incident_desk.knowledge import vectors

    project = register(
        tmp_path / "project",
        "offline",
        {
            "high.md": "queue slightly higher similarity",
            "low.md": "queue lower similarity",
        },
    )
    store = ProjectKnowledgeStore(tmp_path / "state", embeddings=FixtureEmbeddings())
    index = store.ingest(project)
    expected = store.search(project.id, index["generation"], "queue", mode="dense")
    monkeypatch.setattr(vectors, "_numpy", lambda: None)
    without_numpy = store.search(project.id, index["generation"], "queue", mode="dense")
    assert without_numpy["status"] == "complete"
    assert without_numpy["retrieval"]["vector_execution"]["backend"] == "python_exact"
    assert without_numpy["items"] == expected["items"]
    assert dense_ids(without_numpy) == dense_ids(expected)


def test_many_vectors_need_bounded_lookup_statements(tmp_path, monkeypatch):
    project = register(
        tmp_path / "project",
        "batch",
        {f"rule-{index}.md": f"queue evidence rule {index}" for index in range(80)},
    )
    store = ProjectKnowledgeStore(tmp_path / "state", embeddings=FixtureEmbeddings())
    index = store.ingest(project)
    statements = []
    original_connect = store._connect

    @contextmanager
    def trace():
        with original_connect() as connection:
            connection.set_trace_callback(statements.append)
            yield connection

    monkeypatch.setattr(store, "_connect", trace)
    result = store.search(project.id, index["generation"], "queue", mode="dense")
    reads = [s for s in statements if s.strip().upper().startswith(("SELECT ", "WITH "))]
    assert result["status"] == "complete"
    assert result["retrieval"]["phase_counts"]["dense_scored"] == 80
    # The bound allows more than one batch, and rejects per-chunk reads.
    assert 0 < len(reads) <= 10


def test_rebuilding_legacy_index_backfills_little_endian_blobs_without_rotating_generation(
    tmp_path,
):
    model = FixtureEmbeddings()
    project = register(
        tmp_path / "project",
        "legacy",
        {
            "queue.md": "queue repeated text",
            "database.md": "queue lower similarity",
        },
    )
    state = tmp_path / "state"
    store = ProjectKnowledgeStore(state, embeddings=model)
    original = store.ingest(project)
    baseline = store.search(project.id, original["generation"], "queue", mode="hybrid")
    with sqlite3.connect(store.path) as connection:
        # Keep the sealed generation/citation rows and restore pre-upgrade vector tables.
        connection.execute("DROP TABLE chunk_vector_keys")
        connection.execute("DROP TABLE embedding_cache_f32")
        connection.execute("DELETE FROM embedding_cache")
        for content in model.passages_encoded:
            vector = unit(0.25 if "lower" in content else 0.5)
            connection.execute(
                "INSERT INTO embedding_cache VALUES (?,?,?)",
                (
                    model.fingerprint,
                    hashlib.sha256(content.encode()).hexdigest(),
                    json.dumps(vector),
                ),
            )
    model.passages_encoded.clear()
    upgraded = ProjectKnowledgeStore(state, embeddings=model)
    legacy_search = upgraded.search(project.id, original["generation"], "queue", mode="hybrid")
    assert legacy_search["status"] == "complete"
    assert legacy_search["items"] == baseline["items"]
    assert dense_ids(legacy_search) == dense_ids(baseline)
    assert not model.passages_encoded

    rebuilt = upgraded.ingest(project)
    assert rebuilt["generation"] == original["generation"]
    assert rebuilt["unchanged"] and rebuilt["embedded_chunks"] == 0
    assert not model.passages_encoded
    with sqlite3.connect(upgraded.path) as connection:
        blobs = connection.execute(
            "SELECT vector_blob FROM embedding_cache_f32 WHERE fingerprint=?", (model.fingerprint,)
        ).fetchall()
        assert len(blobs) == 2
        assert all(len(blob) == DIMENSIONS * 4 for (blob,) in blobs)
        assert {struct.unpack_from("<f", blob)[0] for (blob,) in blobs} == {0.25, 0.5}

    after = upgraded.search(project.id, original["generation"], "queue", mode="hybrid")
    assert after["status"] == "complete"
    assert after["items"] == baseline["items"]
    assert dense_ids(after) == dense_ids(baseline)


def test_mixed_legacy_and_blob_vectors_keep_all_generation_candidates(tmp_path):
    model = FixtureEmbeddings()
    project = register(
        tmp_path / "project",
        "mixed",
        {"first.md": "queue repeated text", "second.md": "queue lower similarity"},
    )
    store = ProjectKnowledgeStore(tmp_path / "state", embeddings=model)
    generation = store.ingest(project)["generation"]
    baseline = store.search(project.id, generation, "queue", mode="dense")
    key = (model.fingerprint, hashlib.sha256(b"queue lower similarity").hexdigest())
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "DELETE FROM embedding_cache_f32 WHERE fingerprint=? AND text_hash=?", key
        )
        connection.execute(
            "INSERT OR REPLACE INTO embedding_cache VALUES (?,?,?)", (*key, json.dumps(unit(0.25)))
        )
    mixed = store.search(project.id, generation, "queue", mode="dense")
    assert mixed["status"] == "complete"
    assert mixed["items"] == baseline["items"]
    assert mixed["retrieval"]["hits"] == baseline["retrieval"]["hits"]
    assert mixed["retrieval"]["phase_counts"]["dense_scored"] == 2


@pytest.mark.parametrize(
    "failure", ["missing", "short_blob", "nan", "text_in_blob_column", "invalid_legacy_json"]
)
def test_incomplete_or_corrupt_vector_storage_degrades_entire_dense_path(tmp_path, failure):
    project = register(
        tmp_path / "project",
        "corrupt",
        {
            "first.md": "queue repeated text",
            "second.md": "queue lower similarity",
        },
    )
    model = FixtureEmbeddings()
    store = ProjectKnowledgeStore(tmp_path / "state", embeddings=model)
    index = store.ingest(project)
    generation = index["generation"]
    lexical = store.search(project.id, generation, "queue", mode="lexical")
    bad_hash = hashlib.sha256(b"queue lower similarity").hexdigest()
    key = (model.fingerprint, bad_hash)
    with sqlite3.connect(store.path) as connection:
        connection.execute("DELETE FROM embedding_cache WHERE fingerprint=? AND text_hash=?", key)
        if failure in {"missing", "invalid_legacy_json"}:
            connection.execute(
                "DELETE FROM embedding_cache_f32 WHERE fingerprint=? AND text_hash=?", key
            )
            if failure == "invalid_legacy_json":
                connection.execute("INSERT INTO embedding_cache VALUES (?,?,?)", (*key, "["))
        else:
            value = {
                "short_blob": b"bad",
                "nan": struct.pack("<f", float("nan")) + bytes(4 * (DIMENSIONS - 1)),
                "text_in_blob_column": json.dumps(unit(0.25)),
            }[failure]
            connection.execute(
                "UPDATE embedding_cache_f32 SET vector_blob=? WHERE fingerprint=? AND text_hash=?",
                (value, *key),
            )
    degraded = store.search(project.id, generation, "queue", mode="hybrid")
    assert degraded["status"] == "degraded"
    assert degraded["error"]["code"] == "embedding_unavailable"
    assert degraded["retrieval"]["effective_mode"] == "lexical"
    assert degraded["retrieval"]["phase_counts"]["dense_scored"] == 0
    assert degraded["items"] == lexical["items"]


def test_missing_frozen_chunk_rows_cannot_look_like_empty_success(tmp_path):
    project = register(tmp_path / "project", "corrupt", {"first.md": "queue repeated text"})
    store = ProjectKnowledgeStore(tmp_path / "state", embeddings=FixtureEmbeddings())
    generation = store.ingest(project)["generation"]
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "DELETE FROM generation_chunks WHERE project_id=? AND generation=?",
            (project.id, generation),
        )
    degraded = store.search(project.id, generation, "queue", mode="hybrid")
    assert degraded["status"] == "degraded"
    assert degraded["error"]["code"] == "embedding_unavailable"
    assert degraded["retrieval"]["effective_mode"] == "lexical"
    assert degraded["items"] == []
