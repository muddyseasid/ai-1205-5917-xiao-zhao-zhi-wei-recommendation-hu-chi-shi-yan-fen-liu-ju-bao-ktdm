"""Data contracts for epoch-quota-aware exposure ledger drift review.

The review consumes *actual* exposure rows recorded in the campus experiment
chronicle and compares their observed allocation against the *effective quota*
of the generation (epoch) each exposure belongs to. Exposures diverted to the
baseline after a report-rate circuit breaker trips are attributed separately and
never counted toward the original control group.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


VALID_ATTRIBUTION = frozenset({"ROUTED", "FALLBACK_DIVERTED"})
VALID_ARMS = frozenset({"TREATMENT", "CONTROL"})


@dataclass(frozen=True)
class LedgerExposureRow:
    """One actual exposure event (or pre-aggregated count) recorded in the experiment ledger.

    Attributes:
        ledger_row_id: Stable traceable identifier of the source ledger record.
        experiment_id: Experiment under review (the treatment arm's experiment).
        control_id: Control/baseline experiment paired with ``experiment_id``.
        epoch_version: Generation the exposure belongs to; selects the effective quota.
        assigned_arm: Arm the exposure was allocated to (``TREATMENT``/``CONTROL``).
            Fallback-diverted rows keep their original arm (typically ``TREATMENT``).
        bucket_id: Deterministic bucket assigned at routing time, when available.
        exposure_metric: Observed exposure metric value feeding the Welch Z-test.
        attribution: ``ROUTED`` for genuine allocation, ``FALLBACK_DIVERTED`` for
            exposures redirected to the baseline after a breaker trip.
        source_ticket_id: Breaker ticket that caused the fallback diversion, if any.
        observed_at: ISO-8601 recording timestamp.
    """

    ledger_row_id: str
    experiment_id: str
    control_id: str
    epoch_version: int
    bucket_id: int | None = None
    exposure_metric: float = 1.0
    assigned_arm: str = "TREATMENT"
    attribution: str = "ROUTED"
    source_ticket_id: str | None = None
    observed_at: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "LedgerExposureRow":
        attribution = str(raw.get("attribution", "ROUTED")).upper().strip()
        if attribution not in VALID_ATTRIBUTION:
            attribution = "ROUTED"
        arm = str(raw.get("assigned_arm", "TREATMENT")).upper().strip()
        if arm not in VALID_ARMS:
            arm = "TREATMENT"
        bucket_raw = raw.get("bucket_id")
        return cls(
            ledger_row_id=str(raw["ledger_row_id"]),
            experiment_id=str(raw["experiment_id"]),
            control_id=str(raw["control_id"]),
            epoch_version=int(raw["epoch_version"]),
            bucket_id=None if bucket_raw is None else int(bucket_raw),
            exposure_metric=float(raw.get("exposure_metric", 1.0)),
            assigned_arm=arm,
            attribution=attribution,
            source_ticket_id=(
                None if raw.get("source_ticket_id") is None else str(raw["source_ticket_id"])
            ),
            observed_at=str(raw.get("observed_at", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ledger_row_id": self.ledger_row_id,
            "experiment_id": self.experiment_id,
            "control_id": self.control_id,
            "epoch_version": self.epoch_version,
            "bucket_id": self.bucket_id,
            "exposure_metric": self.exposure_metric,
            "assigned_arm": self.assigned_arm,
            "attribution": self.attribution,
            "source_ticket_id": self.source_ticket_id,
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True)
class EpochExpectedQuota:
    """Effective traffic quota of one experiment generation (epoch).

    The expected treatment share is the experiment's effective share *inside the
    treatment/control comparison domain* of that epoch, i.e. its slot weight
    divided by the combined weights of the compared slots. It is the only valid
    denominator for the SRM chi-square because exposures are bucketed from the
    eligible traffic actually reaching this mutex layer.
    """

    epoch_version: int
    experiment_id: str
    control_id: str
    treatment_weight: float
    control_weight: float
    config_hash: str = ""

    @property
    def expected_treatment_share(self) -> float:
        total_weight = self.treatment_weight + self.control_weight
        if total_weight <= 0.0:
            return 0.0
        return self.treatment_weight / total_weight

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "EpochExpectedQuota":
        return cls(
            epoch_version=int(raw["epoch_version"]),
            experiment_id=str(raw["experiment_id"]),
            control_id=str(raw["control_id"]),
            treatment_weight=float(raw["treatment_weight"]),
            control_weight=float(raw["control_weight"]),
            config_hash=str(raw.get("config_hash", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_version": self.epoch_version,
            "experiment_id": self.experiment_id,
            "control_id": self.control_id,
            "treatment_weight": self.treatment_weight,
            "control_weight": self.control_weight,
            "expected_treatment_share": round(self.expected_treatment_share, 8),
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class DriftReviewEvidence:
    """Per-epoch traceable evidence fragment binding observed counts to its quota."""

    epoch_version: int
    config_hash: str
    expected_treatment_share: float
    observed_treatment: int
    observed_control: int
    fallback_diverted: int
    expected_treatment_count: float
    expected_control_count: float
    epoch_chi_square: float
    ledger_row_ids: tuple[str, ...] = field(default_factory=tuple)
    fallback_row_ids: tuple[str, ...] = field(default_factory=tuple)
    missing_quota_row_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_version": self.epoch_version,
            "config_hash": self.config_hash,
            "expected_treatment_share": round(self.expected_treatment_share, 8),
            "observed_treatment": self.observed_treatment,
            "observed_control": self.observed_control,
            "fallback_diverted": self.fallback_diverted,
            "expected_treatment_count": round(self.expected_treatment_count, 6),
            "expected_control_count": round(self.expected_control_count, 6),
            "epoch_chi_square": round(self.epoch_chi_square, 6),
            "ledger_row_ids": list(self.ledger_row_ids),
            "fallback_row_ids": list(self.fallback_row_ids),
            "missing_quota_row_ids": list(self.missing_quota_row_ids),
        }


@dataclass(frozen=True)
class ExposureDriftFinding:
    """Final review verdict for one experiment/control pair across all touched epochs."""

    experiment_id: str
    control_id: str
    severity: str  # CRITICAL / WARNING / INSUFFICIENT_SAMPLE / HEALTHY / UNQUOTED
    status: str
    reason_code: str
    breaker_trigger_recommended: bool
    pooled_chi_square: float
    srm_chi2_threshold: float
    observed_treatment_total: int
    observed_control_total: int
    fallback_diverted_total: int
    pooled_expected_treatment_share: float
    min_samples_per_side: int
    z_score: float
    z_threshold: float
    metric_drift_alert: bool
    metric_status: str
    metric_reason_code: str
    touched_epoch_versions: tuple[int, ...]
    evidence: tuple[DriftReviewEvidence, ...] = field(default_factory=tuple)
    missing_quota_row_ids: tuple[str, ...] = field(default_factory=tuple)
    stop_loss_action: str = "HOLD_NO_ACTION"

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "control_id": self.control_id,
            "severity": self.severity,
            "status": self.status,
            "reason_code": self.reason_code,
            "breaker_trigger_recommended": self.breaker_trigger_recommended,
            "pooled_chi_square": round(self.pooled_chi_square, 6),
            "srm_chi2_threshold": self.srm_chi2_threshold,
            "observed_treatment_total": self.observed_treatment_total,
            "observed_control_total": self.observed_control_total,
            "fallback_diverted_total": self.fallback_diverted_total,
            "pooled_expected_treatment_share": round(self.pooled_expected_treatment_share, 8),
            "min_samples_per_side": self.min_samples_per_side,
            "z_score": round(self.z_score, 6),
            "z_threshold": self.z_threshold,
            "metric_drift_alert": self.metric_drift_alert,
            "metric_status": self.metric_status,
            "metric_reason_code": self.metric_reason_code,
            "touched_epoch_versions": list(self.touched_epoch_versions),
            "evidence": [item.to_dict() for item in self.evidence],
            "missing_quota_row_ids": list(self.missing_quota_row_ids),
            "stop_loss_action": self.stop_loss_action,
        }


@dataclass(frozen=True)
class ExposureDriftReview:
    """Complete ledger review bundle covering one or more experiment pairs."""

    review_id: str
    reviewed_at: str
    min_samples_per_side: int
    srm_chi2_threshold: float
    critical_chi2_threshold: float
    findings: tuple[ExposureDriftFinding, ...] = field(default_factory=tuple)
    total_ledger_rows: int = 0
    total_fallback_diverted: int = 0
    rows_without_quota: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "review_id": self.review_id,
            "reviewed_at": self.reviewed_at,
            "min_samples_per_side": self.min_samples_per_side,
            "srm_chi2_threshold": self.srm_chi2_threshold,
            "critical_chi2_threshold": self.critical_chi2_threshold,
            "total_ledger_rows": self.total_ledger_rows,
            "total_fallback_diverted": self.total_fallback_diverted,
            "rows_without_quota": self.rows_without_quota,
            "findings": [finding.to_dict() for finding in self.findings],
        }
