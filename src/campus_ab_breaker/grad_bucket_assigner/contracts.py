"""Explicit data contracts for graduate session deterministic bucket assignment."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


VALID_DEGREE_LEVELS = frozenset({"bachelor", "master", "phd", "associate", "all"})


@dataclass(frozen=True)
class GradSessionRequest:
    """Incoming campus recruitment recommendation request for a graduate candidate."""

    request_id: str
    grad_uid: str
    layer_id: str
    degree_level: str = "all"
    major_code: str = ""
    target_city: str = ""
    session_ts: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> GradSessionRequest:
        """Construct a GradSessionRequest from a raw dictionary payload."""
        return cls(
            request_id=str(raw.get("request_id", "")),
            grad_uid=str(raw.get("grad_uid", "")),
            layer_id=str(raw.get("layer_id", "")),
            degree_level=str(raw.get("degree_level", "all")),
            major_code=str(raw.get("major_code", "")),
            target_city=str(raw.get("target_city", "")),
            session_ts=str(raw.get("session_ts", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize request into a JSON-compatible dictionary."""
        return {
            "request_id": self.request_id,
            "grad_uid": self.grad_uid,
            "layer_id": self.layer_id,
            "degree_level": self.degree_level,
            "major_code": self.major_code,
            "target_city": self.target_city,
            "session_ts": self.session_ts,
        }


@dataclass(frozen=True)
class BucketAssignmentResult:
    """Deterministic bucket routing output for a single graduate session."""

    request_id: str
    normalized_grad_uid: str
    layer_id: str
    degree_level: str
    epoch_salt: str
    total_buckets: int
    bucket_id: int | None
    hash_digest_prefix: str
    status: str
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize single assignment result into JSON-compatible dict."""
        return {
            "request_id": self.request_id,
            "normalized_grad_uid": self.normalized_grad_uid,
            "layer_id": self.layer_id,
            "degree_level": self.degree_level,
            "epoch_salt": self.epoch_salt,
            "total_buckets": self.total_buckets,
            "bucket_id": self.bucket_id,
            "hash_digest_prefix": self.hash_digest_prefix,
            "status": self.status,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class BucketUniformityReport:
    """Statistical uniformity check across assigned buckets."""

    sample_count: int
    total_buckets: int
    active_buckets: int
    chi_square_stat: float
    normalized_entropy: float
    max_bucket_load: int
    min_bucket_load: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "total_buckets": self.total_buckets,
            "active_buckets": self.active_buckets,
            "chi_square_stat": round(self.chi_square_stat, 6),
            "normalized_entropy": round(self.normalized_entropy, 6),
            "max_bucket_load": self.max_bucket_load,
            "min_bucket_load": self.min_bucket_load,
        }


@dataclass(frozen=True)
class BucketBatchReport:
    """Batch assignment aggregate output preserving per-item invariance."""

    epoch_salt: str
    total_buckets: int
    valid_count: int
    rejected_count: int
    assignments: list[BucketAssignmentResult] = field(default_factory=list)
    uniformity: BucketUniformityReport | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_salt": self.epoch_salt,
            "total_buckets": self.total_buckets,
            "valid_count": self.valid_count,
            "rejected_count": self.rejected_count,
            "assignments": [item.to_dict() for item in self.assignments],
            "uniformity": self.uniformity.to_dict() if self.uniformity else None,
        }
