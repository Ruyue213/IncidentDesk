"""Bounded SQLite vector access and exact scoring within one frozen generation."""

import json
import math
import struct
from itertools import batched, pairwise

SQL_BATCH_SIZE = 400  # Stay below the classic SQLite variable limit of 999.
MAX_DIMENSIONS = 4096
VECTOR_FORMAT = "f32le_v1"


def _validate_vector(values, dimensions: int | None = None) -> None:
    if (
        not isinstance(values, (list, tuple))
        or not 1 <= len(values) <= MAX_DIMENSIONS
        or (dimensions is not None and len(values) != dimensions)
    ):
        raise ValueError("Embedding vector has an invalid dimension")
    try:
        finite = all(type(value) in {int, float} and math.isfinite(value) for value in values)
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError("Embedding vector contains an invalid numeric value")


def pack_vector(values, dimensions: int | None = None) -> bytes:
    """Use explicit IEEE 754 binary32 little-endian storage across hosts."""
    _validate_vector(values, dimensions)
    try:
        return struct.pack(f"<{len(values)}f", *values)
    except OverflowError as error:
        raise ValueError("Embedding vector cannot be stored as float32") from error


def unpack_vector(value: bytes | str, dimensions: int | None = None):
    if isinstance(value, bytes):
        count, remainder = divmod(len(value), 4)
        if remainder or not 1 <= count <= MAX_DIMENSIONS:
            raise ValueError("Invalid embedding BLOB length")
        if dimensions is not None and count != dimensions:
            raise ValueError("Embedding BLOB has an invalid dimension")
        numbers = struct.unpack(f"<{count}f", value)
    elif isinstance(value, str):
        numbers = json.loads(value)
    else:
        raise ValueError("Embedding cache entry is invalid")
    _validate_vector(numbers, dimensions)
    return numbers


def read_vectors(connection, fingerprint: str, keys) -> dict[str, bytes | str]:
    """Prefer binary data. Only read JSON for keys absent from the BLOB table."""
    unique = dict.fromkeys(keys)
    vectors = {}
    for group in batched(unique, SQL_BATCH_SIZE):
        placeholders = ",".join("?" for _ in group)
        selected = dict(
            connection.execute(
                "SELECT text_hash,vector_blob FROM embedding_cache_f32 "
                f"WHERE fingerprint=? AND text_hash IN ({placeholders})",
                (fingerprint, *group),
            )
        )
        if any(not isinstance(value, bytes) for value in selected.values()):
            raise ValueError("Embedding BLOB storage type is invalid")
        vectors.update(selected)
    for group in batched((key for key in unique if key not in vectors), SQL_BATCH_SIZE):
        placeholders = ",".join("?" for _ in group)
        selected = dict(
            connection.execute(
                "SELECT text_hash,vector_json FROM embedding_cache "
                f"WHERE fingerprint=? AND text_hash IN ({placeholders})",
                (fingerprint, *group),
            )
        )
        if any(not isinstance(value, str) for value in selected.values()):
            raise ValueError("Legacy embedding cache storage type is invalid")
        vectors.update(selected)
    return vectors


def _numpy():
    # Core/lexical installations and test doubles can run without the optional rag stack.
    try:
        import numpy
    except ImportError:
        return None
    return numpy


def _python_dot(query, vector) -> float:
    return sum(a * b for a, b in zip(query, vector, strict=True))


def exact_scores(vectors: dict[str, bytes | str], query) -> tuple[dict[str, float], str]:
    """Score each distinct text once. Keep caller's row-to-chunk mapping separate."""
    _validate_vector(query)
    dimensions = len(query)
    np = _numpy()
    if np is None:
        scores = {
            key: _python_dot(query, unpack_vector(value, dimensions))
            for key, value in vectors.items()
        }
        if not all(math.isfinite(score) for score in scores.values()):
            raise ValueError("Embedding scores are not finite")
        return scores, "python_exact"

    keys = list(vectors)
    if all(isinstance(value, bytes) for value in vectors.values()):
        if any(len(value) != dimensions * 4 for value in vectors.values()):
            raise ValueError("Embedding BLOB has an invalid dimension")
        matrix = (
            np.frombuffer(b"".join(vectors.values()), dtype="<f4")
            .reshape(len(keys), dimensions)
            .astype(np.float64)
        )
    else:
        matrix = np.asarray(
            [unpack_vector(value, dimensions) for value in vectors.values()], dtype=np.float64
        )
    if not np.isfinite(matrix).all():
        raise ValueError("Embedding vector contains an invalid numeric value")
    with np.errstate(over="ignore", invalid="ignore"):
        raw_scores = (matrix @ np.asarray(query, dtype=np.float64)).tolist()
    if not all(math.isfinite(score) for score in raw_scores):
        raise ValueError("Embedding scores are not finite")
    # Matrix accumulation order can perturb near ties. Recompute their scores using
    # the legacy summation rule before the caller sorts by score and stable chunk ID.
    order = sorted(range(len(keys)), key=raw_scores.__getitem__)
    near_ties = set()
    for left, right in pairwise(order):
        if math.isclose(raw_scores[left], raw_scores[right], rel_tol=1e-12, abs_tol=1e-12):
            near_ties.update((left, right))
    for index in near_ties:
        raw_scores[index] = _python_dot(query, matrix[index].tolist())
    return dict(zip(keys, raw_scores, strict=True)), "numpy_exact_float64"


def storage_format(vectors: dict[str, bytes | str]) -> str:
    if all(isinstance(value, bytes) for value in vectors.values()):
        return VECTOR_FORMAT
    if all(isinstance(value, str) for value in vectors.values()):
        return "legacy_json"
    return "mixed"
