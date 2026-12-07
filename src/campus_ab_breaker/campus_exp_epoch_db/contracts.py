"""Data contracts for SQLite WAL experiment epoch store and config_hash broadcast."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True)
class BreakerEpochMarker:
    """Persisted breaker status for a halted or throttled experiment in an epoch."""

    experiment_id: str
    state: str
    action: str
    ticket_id: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "state": self.state,
            "action": self.action,
            "ticket_id": self.ticket_id,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class EpochSnapshot:
    """Immutable view of an active or historical campus experiment epoch."""

    epoch_version: int
    epoch_label: str
    epoch_salt: str
    total_buckets: int
    config_hash: str
    layers: dict[str, Any]
    breaker_policy: dict[str, Any]
    halted_experiments: dict[str, dict[str, Any]]
    actor: str
    reason: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_version": self.epoch_version,
            "epoch_label": self.epoch_label,
            "epoch_salt": self.epoch_salt,
            "total_buckets": self.total_buckets,
            "config_hash": self.config_hash,
            "layers": self.layers,
            "breaker_policy": self.breaker_policy,
            "halted_experiments": self.halted_experiments,
            "actor": self.actor,
            "reason": self.reason,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class EpochPublishRequest:
    """Request payload to publish a new mutex topology epoch under optimistic locking."""

    expected_version: int
    epoch_label: str
    epoch_salt: str
    total_buckets: int
    layers: dict[str, Any]
    breaker_policy: dict[str, Any] = field(default_factory=dict)
    halted_experiments: dict[str, dict[str, Any]] = field(default_factory=dict)
    actor: str = "release_bot"
    reason: str = "scheduled_epoch_publish"


@dataclass(frozen=True)
class EpochTransitionResult:
    """Outcome of a publish, rollback, or breaker-halt transition with broadcast count."""

    previous_version: int
    new_version: int
    previous_config_hash: str
    new_config_hash: str
    action: str
    subscribers_notified: int
    snapshot: EpochSnapshot

    def to_dict(self) -> dict[str, Any]:
        return {
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "previous_config_hash": self.previous_config_hash,
            "new_config_hash": self.new_config_hash,
            "action": self.action,
            "subscribers_notified": self.subscribers_notified,
            "snapshot": self.snapshot.to_dict(),
        }


EpochChangeListener = Callable[[EpochSnapshot], None]
