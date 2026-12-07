"""Data contracts for largest-remainder mutex slot quota allocation."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class SlotWeightSpec:
    """Target traffic share specification for a mutex slot within a layer."""

    slot_id: str
    experiment_id: str
    weight: Decimal
    priority_tier: int = 300
    is_breaker_shield: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SlotWeightSpec:
        return cls(
            slot_id=str(raw["slot_id"]),
            experiment_id=str(raw["experiment_id"]),
            weight=Decimal(str(raw["weight"])),
            priority_tier=int(raw.get("priority_tier", 300)),
            is_breaker_shield=bool(raw.get("is_breaker_shield", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "experiment_id": self.experiment_id,
            "weight": str(self.weight),
            "priority_tier": self.priority_tier,
            "is_breaker_shield": self.is_breaker_shield,
        }


@dataclass(frozen=True)
class AllocatedSlotRange:
    """Contiguous half-open bucket interval [start_bucket, end_bucket) assigned to a slot."""

    slot_id: str
    experiment_id: str
    requested_weight: Decimal
    normalized_share: Decimal
    bucket_count: int
    start_bucket: int
    end_bucket: int
    remainder_used: bool
    priority_tier: int
    is_breaker_shield: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "experiment_id": self.experiment_id,
            "requested_weight": str(self.requested_weight),
            "normalized_share": str(self.normalized_share),
            "bucket_count": self.bucket_count,
            "start_bucket": self.start_bucket,
            "end_bucket": self.end_bucket,
            "remainder_used": self.remainder_used,
            "priority_tier": self.priority_tier,
            "is_breaker_shield": self.is_breaker_shield,
        }


@dataclass(frozen=True)
class QuotaAllocationPlan:
    """Complete conserved bucket allocation plan for a single experiment layer."""

    layer_id: str
    total_buckets: int
    allocated_sum: int
    conservation_ok: bool
    remainder_buckets_distributed: int
    ranges: list[AllocatedSlotRange] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "total_buckets": self.total_buckets,
            "allocated_sum": self.allocated_sum,
            "conservation_ok": self.conservation_ok,
            "remainder_buckets_distributed": self.remainder_buckets_distributed,
            "ranges": [item.to_dict() for item in self.ranges],
        }
