"""Data contracts for fake-job report signal windows, breaker policies, and trip tickets."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


VALID_BREAKER_STATES = frozenset({"CLOSED", "HALF_OPEN", "OPEN", "LOCKED_ROLLBACK"})


@dataclass(frozen=True)
class BreakerPolicyConfig:
    """Threshold and posterior category weight configuration for fake-job report guardrails."""

    open_report_rate_threshold: float = 0.035
    posterior_risk_threshold: float = 0.82
    min_impressions_for_trip: int = 100
    half_open_probe_impressions: int = 50
    cooldown_seconds: int = 900
    category_weights: dict[str, float] = field(
        default_factory=lambda: {
            "fee_fraud": 2.4,
            "ghost_posting": 1.6,
            "salary_bait": 1.2,
            "agency_masquerade": 2.0,
        }
    )

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BreakerPolicyConfig:
        if not raw:
            return cls()
        default_weights = {
            "fee_fraud": 2.4,
            "ghost_posting": 1.6,
            "salary_bait": 1.2,
            "agency_masquerade": 2.0,
        }
        raw_weights = raw.get("category_weights", default_weights)
        weights = {str(k): float(v) for k, v in raw_weights.items()}
        return cls(
            open_report_rate_threshold=float(raw.get("open_report_rate_threshold", 0.035)),
            posterior_risk_threshold=float(raw.get("posterior_risk_threshold", 0.82)),
            min_impressions_for_trip=int(raw.get("min_impressions_for_trip", 100)),
            half_open_probe_impressions=int(raw.get("half_open_probe_impressions", 50)),
            cooldown_seconds=int(raw.get("cooldown_seconds", 900)),
            category_weights=weights,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "open_report_rate_threshold": self.open_report_rate_threshold,
            "posterior_risk_threshold": self.posterior_risk_threshold,
            "min_impressions_for_trip": self.min_impressions_for_trip,
            "half_open_probe_impressions": self.half_open_probe_impressions,
            "cooldown_seconds": self.cooldown_seconds,
            "category_weights": dict(self.category_weights),
        }


@dataclass(frozen=True)
class ReportSignalWindow:
    """Observed exposure and fake-job report signal window for one campus experiment."""

    experiment_id: str
    impressions: int
    reports_total: int
    category_logits: dict[str, float] = field(default_factory=dict)
    current_state: str = "CLOSED"
    elapsed_cooldown_seconds: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ReportSignalWindow:
        logits_raw = raw.get("category_logits", {})
        logits = {str(k): float(v) for k, v in logits_raw.items()}
        return cls(
            experiment_id=str(raw["experiment_id"]),
            impressions=int(raw.get("impressions", 0)),
            reports_total=int(raw.get("reports_total", 0)),
            category_logits=logits,
            current_state=str(raw.get("current_state", "CLOSED")),
            elapsed_cooldown_seconds=int(raw.get("elapsed_cooldown_seconds", 0)),
        )


@dataclass(frozen=True)
class BreakerTripTicket:
    """Structured stop-loss ticket emitted when an experiment trips or locks rollback."""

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
    issued_at: str
    reason_code: str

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
            "issued_at": self.issued_at,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class BreakerEvaluationResult:
    """Complete posterior risk and state-machine transition decision."""

    experiment_id: str
    previous_state: str
    new_state: str
    tripped: bool
    stop_loss_action: str
    report_rate: float
    log_sum_exp: float
    category_posteriors: dict[str, float]
    posterior_risk_score: float
    epoch_version: int
    config_hash: str
    reason_code: str
    ticket: BreakerTripTicket | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "previous_state": self.previous_state,
            "new_state": self.new_state,
            "tripped": self.tripped,
            "stop_loss_action": self.stop_loss_action,
            "report_rate": round(self.report_rate, 6),
            "log_sum_exp": round(self.log_sum_exp, 6),
            "category_posteriors": {
                k: round(v, 8) for k, v in self.category_posteriors.items()
            },
            "posterior_risk_score": round(self.posterior_risk_score, 6),
            "epoch_version": self.epoch_version,
            "config_hash": self.config_hash,
            "reason_code": self.reason_code,
            "ticket": self.ticket.to_dict() if self.ticket else None,
        }
