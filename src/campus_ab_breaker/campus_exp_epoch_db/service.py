"""Public facade for experiment epoch versioning, rollback, breaker halts, and config_hash broadcast."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import EpochConflictError, InvalidTrafficSpecError, utc_now_iso
from .contracts import (
    EpochChangeListener,
    EpochPublishRequest,
    EpochSnapshot,
    EpochTransitionResult,
)
from .epoch_wal_store import EpochWalStore


class CampusExpEpochDbService:
    """Manages active experiment epochs and broadcasts config_hash updates to subscribers."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.store = EpochWalStore(db_path=db_path)
        self._listeners: list[EpochChangeListener] = []

    def register_listener(self, listener: EpochChangeListener) -> None:
        """Subscribe a downstream module to receive active EpochSnapshot updates."""
        if listener not in self._listeners:
            self._listeners.append(listener)

    def _broadcast(self, snapshot: EpochSnapshot) -> int:
        notified = 0
        for listener in self._listeners:
            listener(snapshot)
            notified += 1
        return notified

    def current_epoch(self) -> EpochSnapshot | None:
        """Return active EpochSnapshot if initialized."""
        return self.store.get_active_snapshot()

    def publish_epoch(self, request: EpochPublishRequest) -> EpochTransitionResult:
        """Publish a new experiment topology epoch and notify all registered listeners."""
        prev, created = self.store.publish_epoch_locked(request)
        notified = self._broadcast(created)
        return EpochTransitionResult(
            previous_version=prev.epoch_version if prev else 0,
            new_version=created.epoch_version,
            previous_config_hash=prev.config_hash if prev else "",
            new_config_hash=created.config_hash,
            action="PUBLISH_EPOCH",
            subscribers_notified=notified,
            snapshot=created,
        )

    def rollback_to_version(
        self,
        target_version: int,
        expected_version: int,
        actor: str = "oncall_sre",
        reason: str = "rollback_on_guardrail_alert",
    ) -> EpochTransitionResult:
        """Publish a fresh monotonic epoch restoring topology from target_version."""
        target = self.store.get_epoch_by_version(target_version)
        if target is None:
            raise InvalidTrafficSpecError(
                "rollback target_version does not exist",
                {"target_version": target_version},
            )
        req = EpochPublishRequest(
            expected_version=expected_version,
            epoch_label=f"{target.epoch_label}_rollback_v{target_version}",
            epoch_salt=target.epoch_salt,
            total_buckets=target.total_buckets,
            layers=target.layers,
            breaker_policy=target.breaker_policy,
            halted_experiments=target.halted_experiments,
            actor=actor,
            reason=reason,
        )
        prev, created = self.store.publish_epoch_locked(req)
        notified = self._broadcast(created)
        return EpochTransitionResult(
            previous_version=prev.epoch_version if prev else 0,
            new_version=created.epoch_version,
            previous_config_hash=prev.config_hash if prev else "",
            new_config_hash=created.config_hash,
            action="ROLLBACK_EPOCH",
            subscribers_notified=notified,
            snapshot=created,
        )

    def apply_breaker_halt(
        self,
        experiment_id: str,
        state: str,
        action: str,
        ticket_id: str,
        expected_version: int | None = None,
        actor: str = "report_rate_circuit",
    ) -> EpochTransitionResult:
        """Persist a circuit-breaker halt into the epoch DB and broadcast refreshed config_hash."""
        current = self.store.get_active_snapshot()
        if current is None:
            raise EpochConflictError(
                "cannot apply breaker halt before initial epoch is published",
                {"experiment_id": experiment_id},
            )
        exp_ver = current.epoch_version if expected_version is None else expected_version
        updated_halts: dict[str, dict[str, Any]] = dict(current.halted_experiments)
        updated_halts[experiment_id] = {
            "experiment_id": experiment_id,
            "state": state,
            "action": action,
            "ticket_id": ticket_id,
            "updated_at": utc_now_iso(),
        }
        req = EpochPublishRequest(
            expected_version=exp_ver,
            epoch_label=current.epoch_label,
            epoch_salt=current.epoch_salt,
            total_buckets=current.total_buckets,
            layers=current.layers,
            breaker_policy=current.breaker_policy,
            halted_experiments=updated_halts,
            actor=actor,
            reason=f"breaker_trip:{experiment_id}:{state}",
        )
        prev, created = self.store.publish_epoch_locked(req)
        notified = self._broadcast(created)
        return EpochTransitionResult(
            previous_version=prev.epoch_version if prev else 0,
            new_version=created.epoch_version,
            previous_config_hash=prev.config_hash if prev else "",
            new_config_hash=created.config_hash,
            action="BREAKER_HALT",
            subscribers_notified=notified,
            snapshot=created,
        )

    def list_epoch_history(self, limit: int = 20) -> list[EpochSnapshot]:
        """Return recent epoch history records."""
        return self.store.list_history(limit=limit)
