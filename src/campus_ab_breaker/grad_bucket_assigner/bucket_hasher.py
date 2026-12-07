"""Pure deterministic SHA-256 graduate bucket hashing and uniformity diagnostics."""

from __future__ import annotations

from collections import Counter
import hashlib
import math
import unicodedata

from ..core import InvalidTrafficSpecError
from .contracts import (
    VALID_DEGREE_LEVELS,
    BucketAssignmentResult,
    BucketUniformityReport,
    GradSessionRequest,
)


def canonicalize_identifier(raw_text: str) -> str:
    """Apply NFKC normalization and trim outer whitespace for stable hashing."""
    normalized = unicodedata.normalize("NFKC", raw_text)
    return normalized.strip()


def compute_deterministic_bucket(
    normalized_uid: str,
    layer_id: str,
    epoch_salt: str,
    total_buckets: int,
) -> tuple[int, str]:
    """Map canonical (uid, layer, salt) tuple onto [0, total_buckets) via SHA-256."""
    if total_buckets <= 0:
        raise InvalidTrafficSpecError(
            "total_buckets must be positive",
            {"total_buckets": total_buckets},
        )
    hash_input = f"{epoch_salt}|{layer_id}|{normalized_uid}".encode("utf-8")
    digest = hashlib.sha256(hash_input).digest()
    bucket_val = int.from_bytes(digest[:8], byteorder="big", signed=False)
    bucket_id = bucket_val % total_buckets
    return bucket_id, digest.hex()[:16]


def assign_single_kernel(
    request: GradSessionRequest,
    epoch_salt: str,
    total_buckets: int,
    allowed_layers: frozenset[str] | None = None,
) -> BucketAssignmentResult:
    """Evaluate a single graduate request strictly independent of any batch context."""
    if total_buckets <= 0:
        raise InvalidTrafficSpecError(
            "total_buckets must be a positive integer",
            {"total_buckets": total_buckets},
        )
    clean_uid = canonicalize_identifier(request.grad_uid)
    clean_layer = canonicalize_identifier(request.layer_id)
    clean_degree = canonicalize_identifier(request.degree_level).lower() or "all"
    clean_salt = canonicalize_identifier(epoch_salt)
    if not clean_salt:
        raise InvalidTrafficSpecError("epoch_salt must not be empty")

    if not clean_uid:
        return BucketAssignmentResult(
            request_id=request.request_id,
            normalized_grad_uid="",
            layer_id=clean_layer,
            degree_level=clean_degree,
            epoch_salt=clean_salt,
            total_buckets=total_buckets,
            bucket_id=None,
            hash_digest_prefix="",
            status="REJECTED",
            reason_code="EMPTY_GRAD_UID",
        )

    if not clean_layer or (allowed_layers is not None and clean_layer not in allowed_layers):
        return BucketAssignmentResult(
            request_id=request.request_id,
            normalized_grad_uid=clean_uid,
            layer_id=clean_layer,
            degree_level=clean_degree,
            epoch_salt=clean_salt,
            total_buckets=total_buckets,
            bucket_id=None,
            hash_digest_prefix="",
            status="REJECTED",
            reason_code="UNKNOWN_EXPERIMENT_LAYER",
        )

    if clean_degree not in VALID_DEGREE_LEVELS:
        clean_degree = "all"

    bucket_id, prefix = compute_deterministic_bucket(
        normalized_uid=clean_uid,
        layer_id=clean_layer,
        epoch_salt=clean_salt,
        total_buckets=total_buckets,
    )
    return BucketAssignmentResult(
        request_id=request.request_id,
        normalized_grad_uid=clean_uid,
        layer_id=clean_layer,
        degree_level=clean_degree,
        epoch_salt=clean_salt,
        total_buckets=total_buckets,
        bucket_id=bucket_id,
        hash_digest_prefix=prefix,
        status="ASSIGNED",
        reason_code="OK",
    )


def compute_uniformity_report(
    assignments: list[BucketAssignmentResult],
    total_buckets: int,
) -> BucketUniformityReport:
    """Measure bucket load uniformity via chi-square and normalized Shannon entropy."""
    valid_buckets = [item.bucket_id for item in assignments if item.bucket_id is not None]
    sample_count = len(valid_buckets)
    if sample_count == 0 or total_buckets <= 0:
        return BucketUniformityReport(
            sample_count=0,
            total_buckets=max(total_buckets, 0),
            active_buckets=0,
            chi_square_stat=0.0,
            normalized_entropy=0.0,
            max_bucket_load=0,
            min_bucket_load=0,
        )

    counts = Counter(valid_buckets)
    expected = sample_count / float(total_buckets)
    chi_square = 0.0
    entropy = 0.0
    for bucket_idx in range(total_buckets):
        observed = counts.get(bucket_idx, 0)
        diff = observed - expected
        chi_square += (diff * diff) / expected
        if observed > 0:
            prob = observed / float(sample_count)
            entropy -= prob * math.log(prob)

    max_entropy = math.log(total_buckets) if total_buckets > 1 else 1.0
    norm_entropy = entropy / max_entropy if max_entropy > 0 else 1.0
    loads = [counts.get(idx, 0) for idx in range(total_buckets)]
    return BucketUniformityReport(
        sample_count=sample_count,
        total_buckets=total_buckets,
        active_buckets=len(counts),
        chi_square_stat=chi_square,
        normalized_entropy=norm_entropy,
        max_bucket_load=max(loads),
        min_bucket_load=min(loads),
    )
