"""Data contracts for persistent mutex effective views and breaker stop-loss tickets."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EffectiveMutexView:
    """Recorded zero-contamination routing view for a graduate session or batch."""

    view_id: str
    epoch_version: int
    config_hash: str
    total_requests: int
    routed_count: int
    preempted_count: int
    rejected_count: int
    experiment_counts: dict[str, int]
    decisions: list[dict[str, Any]]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "view_id": self.view_id,
            "epoch_version": self.epoch_version,
            "config_hash": self.config_hash,
            "total_requests": self.total_requests,
            "routed_count": self.routed_count,
            "preempted_count": self.preempted_count,
            "rejected_count": self.rejected_count,
            "experiment_counts": self.experiment_counts,
            "decisions": self.decisions,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class PersistedBreakerTicketRecord:
    """Persisted fake-job report-rate circuit-breaker stop-loss order."""

    ticket_id: str
    experiment_id: str
    previous_state: str
    new_state: str
    stop_loss_action: str
    report_rate: float
    posterior_risk_score: float
    dominant_category: str
    epoch_version: int
    config_hash: str
    reason_code: str
    issued_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "experiment_id": self.experiment_id,
            "previous_state": self.previous_state,
            "new_state": self.new_state,
            "stop_loss_action": self.stop_loss_action,
            "report_rate": round(self.report_rate, 6),
            "posterior_risk_score": round(self.posterior_risk_score, 6),
            "dominant_category": self.dominant_category,
            "epoch_version": self.epoch_version,
            "config_hash": self.config_hash,
            "reason_code": self.reason_code,
            "issued_at": self.issued_at,
        }


@dataclass(frozen=True)
class ChronicleRecordBundle:
    """Combined snapshot of recent effective views and stop-loss breaker tickets."""

    active_epoch_version: int
    active_config_hash: str
    effective_views: list[EffectiveMutexView] = field(default_factory=list)
    breaker_tickets: list[PersistedBreakerTicketRecord] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_epoch_version": self.active_epoch_version,
            "active_config_hash": self.active_config_hash,
            "effective_views": [v.to_dict() for v in self.effective_views],
            "breaker_tickets": [t.to_dict() for t in self.breaker_tickets],
        }
