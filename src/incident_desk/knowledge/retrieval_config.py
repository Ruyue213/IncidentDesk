"""Frozen retrieval policy: a saved task never silently adopts a new reranker."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

RERANKER_MODEL_ID = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"
RERANKER_REVISION = "1427fd652930e4ba29e8149678df786c240d8825"
POLICY_VERSION = "retrieval-v2"
ADAPTIVE_VERSION = "retrieval-v3"
MAX_PAIR_TOKENS = 512
MAX_QUERY_TOKENS = 128
BATCH_SIZE = 2
RERANKER_FINGERPRINT = (
    f"{RERANKER_MODEL_ID}@{RERANKER_REVISION}:cpu-fp32:pair512:query-head128:"
    "passage-head:batch2:raw-logit:v1"
)


class RetrievalConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_n: int = Field(default=50, ge=5, le=100, strict=True)
    rerank_top_n: int = Field(default=20, ge=1, le=100, strict=True)
    top_k: int = Field(default=5, ge=1, le=10, strict=True)
    reranker: Literal["off", "cross_encoder"] = "off"
    # Unknown historical versions remain parseable. Execution reports degradation
    # instead of silently rewriting an old task's policy or model fingerprint.
    policy_version: str = Field(default=POLICY_VERSION, min_length=1, max_length=100)
    reranker_fingerprint: str = Field(default=RERANKER_FINGERPRINT, min_length=1, max_length=512)
    # Preserve the byte-for-byte serialized v2 defaults used for profile and task digests.
    adaptive: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    path_prefix: str | None = Field(
        default=None, min_length=1, max_length=512, exclude_if=lambda value: value is None
    )
    min_evidence_coverage: float = Field(
        default=0.34, ge=0, le=1, strict=True, exclude_if=lambda value: value == 0.34
    )

    @model_validator(mode="before")
    @classmethod
    def bind_policy(cls, values):
        if (
            isinstance(values, dict)
            and values.get("policy_version", POLICY_VERSION) == POLICY_VERSION
            and (values.get("adaptive") or values.get("path_prefix"))
        ):
            return {**values, "policy_version": ADAPTIVE_VERSION}
        return values

    @field_validator("path_prefix")
    @classmethod
    def relative_prefix(cls, value: str | None):
        if value is None:
            return None
        value = value.strip().removesuffix("/")
        if (
            any(part in {"", ".", ".."} for part in value.split("/"))
            or any(char in value for char in "\\\x00\n\r:")
            or not value.isprintable()
        ):
            raise ValueError("Use a relative document or directory path within the index")
        return value

    @model_validator(mode="after")
    def coherent_budgets(self):
        if not self.top_k <= self.rerank_top_n <= 2 * self.candidate_n:
            raise ValueError("Require top_k <= rerank_top_n <= 2*candidate_n")
        return self
