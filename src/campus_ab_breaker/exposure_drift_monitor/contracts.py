"""Data contracts for Welford online exposure drift Z-test and SRM audit."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class WelfordStreamStats:
    """Single-pass Welford summary statistics for an exposure metric stream."""

    stream_name: str
    count: int
    mean: float
    m2: float
    variance: float
    std_dev: float
    min_val: float | None
    max_val: float | None
    non_finite_skipped: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "stream_name": self.stream_name,
            "count": self.count,
            "mean": round(self.mean, 8),
            "m2": round(self.m2, 10),
            "variance": round(self.variance, 10),
            "std_dev": round(self.std_dev, 8),
            "min_val": self.min_val,
            "max_val": self.max_val,
            "non_finite_skipped": self.non_finite_skipped,
        }


@dataclass(frozen=True)
class ExposureSrmAudit:
    """Sample Ratio Mismatch chi-square and empty-bucket safety report."""

    observed_treatment: int
    observed_control: int
    expected_treatment_share: float
    chi_square_stat: float
    srm_detected: bool
    status: str
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "observed_treatment": self.observed_treatment,
            "observed_control": self.observed_control,
            "expected_treatment_share": round(self.expected_treatment_share, 6),
            "chi_square_stat": round(self.chi_square_stat, 6),
            "srm_detected": self.srm_detected,
            "status": self.status,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class DriftMonitorReport:
    """Two-sample Welch Z-test drift report with empty-bucket and zero-variance guards."""

    experiment_id: str
    control_id: str
    treatment_stats: WelfordStreamStats
    control_stats: WelfordStreamStats
    mean_delta: float
    standard_error: float
    z_score: float
    drift_alert: bool
    status: str
    reason_code: str
    srm_audit: ExposureSrmAudit | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "control_id": self.control_id,
            "treatment_stats": self.treatment_stats.to_dict(),
            "control_stats": self.control_stats.to_dict(),
            "mean_delta": round(self.mean_delta, 8),
            "standard_error": round(self.standard_error, 10),
            "z_score": round(self.z_score, 6),
            "drift_alert": self.drift_alert,
            "status": self.status,
            "reason_code": self.reason_code,
            "srm_audit": self.srm_audit.to_dict() if self.srm_audit else None,
        }
