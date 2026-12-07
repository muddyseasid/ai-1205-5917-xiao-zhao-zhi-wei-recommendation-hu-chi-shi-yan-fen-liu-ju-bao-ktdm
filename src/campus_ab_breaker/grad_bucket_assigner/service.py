"""Public facade for deterministic single and batch graduate bucket routing."""

from __future__ import annotations

from typing import Iterable

from .bucket_hasher import assign_single_kernel, compute_uniformity_report
from .contracts import (
    BucketAssignmentResult,
    BucketBatchReport,
    GradSessionRequest,
)


class GradBucketAssignerService:
    """Stateless-per-item graduate request bucket assigner guaranteeing batch invariance."""

    def __init__(
        self,
        total_buckets: int = 1000,
        epoch_salt: str = "campus_2026_spring_v1",
        allowed_layers: Iterable[str] | None = None,
    ) -> None:
        self.total_buckets = int(total_buckets)
        self.epoch_salt = epoch_salt
        self.allowed_layers: frozenset[str] | None = (
            frozenset(allowed_layers) if allowed_layers is not None else None
        )

    def assign_single(
        self,
        request: GradSessionRequest,
        epoch_salt: str | None = None,
    ) -> BucketAssignmentResult:
        """Assign a single graduate session to a deterministic bucket."""
        salt = self.epoch_salt if epoch_salt is None else epoch_salt
        return assign_single_kernel(
            request=request,
            epoch_salt=salt,
            total_buckets=self.total_buckets,
            allowed_layers=self.allowed_layers,
        )

    def assign_batch(
        self,
        requests: Iterable[GradSessionRequest],
        epoch_salt: str | None = None,
        include_uniformity: bool = True,
    ) -> BucketBatchReport:
        """Assign a batch by invoking the exact single-item kernel independently per record."""
        salt = self.epoch_salt if epoch_salt is None else epoch_salt
        results: list[BucketAssignmentResult] = []
        valid_count = 0
        rejected_count = 0
        for req in requests:
            item_res = assign_single_kernel(
                request=req,
                epoch_salt=salt,
                total_buckets=self.total_buckets,
                allowed_layers=self.allowed_layers,
            )
            results.append(item_res)
            if item_res.status == "ASSIGNED":
                valid_count += 1
            else:
                rejected_count += 1

        uniformity = (
            compute_uniformity_report(results, self.total_buckets)
            if include_uniformity
            else None
        )
        return BucketBatchReport(
            epoch_salt=salt,
            total_buckets=self.total_buckets,
            valid_count=valid_count,
            rejected_count=rejected_count,
            assignments=results,
            uniformity=uniformity,
        )
