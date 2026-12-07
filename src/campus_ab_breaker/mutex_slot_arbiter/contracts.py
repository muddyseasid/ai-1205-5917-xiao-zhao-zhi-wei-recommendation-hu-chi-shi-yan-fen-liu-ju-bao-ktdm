"""Data contracts for mutex traffic slot rules, conflict audits, and routing decisions."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class MutexSlotRule:
    """Half-open bucket interval rule [start_bucket, end_bucket) within an experiment layer."""

    rule_id: str
    experiment_id: str
    layer_id: str
    start_bucket: int
    end_bucket: int
    priority_tier: int = 300
    is_breaker_shield: bool = False
    target_degree: str = "all"

    @classmethod
    def from_dict(cls, raw: dict[str, Any], default_layer: str = "") -> MutexSlotRule:
        return cls(
            rule_id=str(raw["rule_id"]),
            experiment_id=str(raw["experiment_id"]),
            layer_id=str(raw.get("layer_id", default_layer)),
            start_bucket=int(raw["start_bucket"]),
            end_bucket=int(raw["end_bucket"]),
            priority_tier=int(raw.get("priority_tier", 300)),
            is_breaker_shield=bool(raw.get("is_breaker_shield", False)),
            target_degree=str(raw.get("target_degree", "all")).lower(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "experiment_id": self.experiment_id,
            "layer_id": self.layer_id,
            "start_bucket": self.start_bucket,
            "end_bucket": self.end_bucket,
            "priority_tier": self.priority_tier,
            "is_breaker_shield": self.is_breaker_shield,
            "target_degree": self.target_degree,
        }


@dataclass(frozen=True)
class MutexConflictRecord:
    """Audit record produced when multiple slot rules overlap or contest the same bucket."""

    layer_id: str
    bucket_start: int
    bucket_end: int
    winning_rule_id: str
    winning_experiment_id: str
    suppressed_rule_ids: tuple[str, ...]
    resolution_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "bucket_start": self.bucket_start,
            "bucket_end": self.bucket_end,
            "winning_rule_id": self.winning_rule_id,
            "winning_experiment_id": self.winning_experiment_id,
            "suppressed_rule_ids": list(self.suppressed_rule_ids),
            "resolution_reason": self.resolution_reason,
        }


@dataclass(frozen=True)
class MutexLayerTable:
    """Compiled zero-overlap mutex table for a single layer bound to an epoch hash."""

    layer_id: str
    salt: str
    total_buckets: int
    epoch_version: int
    config_hash: str
    ordered_rules: tuple[MutexSlotRule, ...]
    conflicts: tuple[MutexConflictRecord, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "salt": self.salt,
            "total_buckets": self.total_buckets,
            "epoch_version": self.epoch_version,
            "config_hash": self.config_hash,
            "ordered_rules": [r.to_dict() for r in self.ordered_rules],
            "conflicts": [c.to_dict() for c in self.conflicts],
        }


@dataclass(frozen=True)
class MutexRouteDecision:
    """Final zero-contamination experiment decision for a graduate session."""

    request_id: str
    grad_uid: str
    layer_id: str
    bucket_id: int | None
    selected_rule_id: str
    selected_experiment_id: str
    suppressed_rule_ids: list[str] = field(default_factory=list)
    breaker_preempted: bool = False
    epoch_version: int = 0
    config_hash: str = ""
    status: str = "ROUTED"
    reason_code: str = "OK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "grad_uid": self.grad_uid,
            "layer_id": self.layer_id,
            "bucket_id": self.bucket_id,
            "selected_rule_id": self.selected_rule_id,
            "selected_experiment_id": self.selected_experiment_id,
            "suppressed_rule_ids": self.suppressed_rule_ids,
            "breaker_preempted": self.breaker_preempted,
            "epoch_version": self.epoch_version,
            "config_hash": self.config_hash,
            "status": self.status,
            "reason_code": self.reason_code,
        }
