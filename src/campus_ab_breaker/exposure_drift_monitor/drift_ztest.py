"""Welford online variance engine, Welch Z-test, and empty-bucket SRM checks."""

from __future__ import annotations

import math
from typing import Iterable

from .contracts import (
    DriftMonitorReport,
    ExposureSrmAudit,
    WelfordStreamStats,
)


class WelfordAccumulator:
    """Numerically stable single-pass accumulator immune to large-offset cancellation."""

    def __init__(self, stream_name: str) -> None:
        self.stream_name = stream_name
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0
        self.min_val: float | None = None
        self.max_val: float | None = None
        self.non_finite_skipped = 0

    def update(self, raw_value: float) -> None:
        """Incorporate a single observation using Welford recurrence."""
        value = float(raw_value)
        if not math.isfinite(value):
            self.non_finite_skipped += 1
            return
        self.count += 1
        delta = value - self.mean
        self.mean += delta / float(self.count)
        delta2 = value - self.mean
        self.m2 += delta * delta2
        if self.m2 < 0.0 and abs(self.m2) < 1e-18:
            self.m2 = 0.0
        if self.min_val is None or value < self.min_val:
            self.min_val = value
        if self.max_val is None or value > self.max_val:
            self.max_val = value

    def update_many(self, values: Iterable[float]) -> None:
        """Consume an iterable of observations."""
        for val in values:
            self.update(val)

    def snapshot(self) -> WelfordStreamStats:
        """Return immutable statistics snapshot using sample variance (ddof=1 when count > 1)."""
        if self.count == 0:
            return WelfordStreamStats(
                stream_name=self.stream_name,
                count=0,
                mean=0.0,
                m2=0.0,
                variance=0.0,
                std_dev=0.0,
                min_val=None,
                max_val=None,
                non_finite_skipped=self.non_finite_skipped,
            )
        variance = (self.m2 / float(self.count - 1)) if self.count > 1 else 0.0
        variance = max(0.0, variance)
        return WelfordStreamStats(
            stream_name=self.stream_name,
            count=self.count,
            mean=self.mean,
            m2=self.m2,
            variance=variance,
            std_dev=math.sqrt(variance),
            min_val=self.min_val,
            max_val=self.max_val,
            non_finite_skipped=self.non_finite_skipped,
        )


def compute_srm_audit(
    observed_treatment: int,
    observed_control: int,
    expected_treatment_share: float,
    chi2_threshold: float = 6.635,
) -> ExposureSrmAudit:
    """Compute Sample Ratio Mismatch chi-square with empty-bucket 0/0 protection."""
    total = observed_treatment + observed_control
    if total <= 0:
        return ExposureSrmAudit(
            observed_treatment=observed_treatment,
            observed_control=observed_control,
            expected_treatment_share=expected_treatment_share,
            chi_square_stat=0.0,
            srm_detected=False,
            status="EMPTY_BUCKET",
            reason_code="ZERO_TOTAL_EXPOSURES",
        )
    if observed_treatment <= 0 or observed_control <= 0:
        return ExposureSrmAudit(
            observed_treatment=observed_treatment,
            observed_control=observed_control,
            expected_treatment_share=expected_treatment_share,
            chi_square_stat=0.0,
            srm_detected=True,
            status="EMPTY_BUCKET",
            reason_code="ONE_SIDED_EMPTY_BUCKET",
        )
    if expected_treatment_share <= 0.0 or expected_treatment_share >= 1.0:
        return ExposureSrmAudit(
            observed_treatment=observed_treatment,
            observed_control=observed_control,
            expected_treatment_share=expected_treatment_share,
            chi_square_stat=0.0,
            srm_detected=False,
            status="DEGRADED_SHARE",
            reason_code="INVALID_EXPECTED_SHARE",
        )
    exp_t = float(total) * expected_treatment_share
    exp_c = float(total) * (1.0 - expected_treatment_share)
    chi2 = ((observed_treatment - exp_t) ** 2) / exp_t + ((observed_control - exp_c) ** 2) / exp_c
    srm_flag = chi2 >= chi2_threshold
    return ExposureSrmAudit(
        observed_treatment=observed_treatment,
        observed_control=observed_control,
        expected_treatment_share=expected_treatment_share,
        chi_square_stat=chi2,
        srm_detected=srm_flag,
        status="SRM_ALERT" if srm_flag else "SRM_OK",
        reason_code="CHI2_EXCEEDED" if srm_flag else "OK",
    )


def evaluate_two_sample_drift(
    experiment_id: str,
    control_id: str,
    treatment_values: Iterable[float],
    control_values: Iterable[float],
    z_threshold: float = 2.576,
    min_samples: int = 30,
    variance_epsilon: float = 1e-12,
    expected_treatment_share: float = 0.5,
    srm_chi2_threshold: float = 6.635,
) -> DriftMonitorReport:
    """Evaluate Welch Z-test drift safely under large constant offset, zero variance, or empty buckets."""
    t_acc = WelfordAccumulator(experiment_id)
    c_acc = WelfordAccumulator(control_id)
    t_acc.update_many(treatment_values)
    c_acc.update_many(control_values)
    t_stats = t_acc.snapshot()
    c_stats = c_acc.snapshot()
    srm = compute_srm_audit(
        observed_treatment=t_stats.count,
        observed_control=c_stats.count,
        expected_treatment_share=expected_treatment_share,
        chi2_threshold=srm_chi2_threshold,
    )

    if t_stats.count == 0 or c_stats.count == 0:
        return DriftMonitorReport(
            experiment_id=experiment_id,
            control_id=control_id,
            treatment_stats=t_stats,
            control_stats=c_stats,
            mean_delta=0.0,
            standard_error=0.0,
            z_score=0.0,
            drift_alert=False,
            status="EMPTY_BUCKET",
            reason_code="EMPTY_EXPOSURE_BUCKET",
            srm_audit=srm,
        )

    mean_delta = t_stats.mean - c_stats.mean
    se_sq = (t_stats.variance / float(t_stats.count)) + (c_stats.variance / float(c_stats.count))
    if t_stats.count < min_samples or c_stats.count < min_samples:
        se = math.sqrt(se_sq + variance_epsilon)
        z_val = mean_delta / se if se > 0.0 else 0.0
        return DriftMonitorReport(
            experiment_id=experiment_id,
            control_id=control_id,
            treatment_stats=t_stats,
            control_stats=c_stats,
            mean_delta=mean_delta,
            standard_error=se,
            z_score=z_val,
            drift_alert=False,
            status="INSUFFICIENT_SAMPLE",
            reason_code="BELOW_MIN_SAMPLE_THRESHOLD",
            srm_audit=srm,
        )

    if se_sq <= 0.0 and abs(mean_delta) <= 1e-15:
        return DriftMonitorReport(
            experiment_id=experiment_id,
            control_id=control_id,
            treatment_stats=t_stats,
            control_stats=c_stats,
            mean_delta=0.0,
            standard_error=math.sqrt(variance_epsilon),
            z_score=0.0,
            drift_alert=False,
            status="ZERO_VARIANCE",
            reason_code="CONSTANT_IDENTICAL_STREAMS",
            srm_audit=srm,
        )

    se = math.sqrt(se_sq + variance_epsilon)
    z_score = mean_delta / se
    alert = abs(z_score) >= z_threshold
    reason = "ZERO_VARIANCE_MEAN_SHIFT" if se_sq <= 0.0 else ("Z_THRESHOLD_EXCEEDED" if alert else "OK")
    status = "DRIFT_ALERT" if alert else ("ZERO_VARIANCE" if se_sq <= 0.0 else "DRIFT_OK")
    return DriftMonitorReport(
        experiment_id=experiment_id,
        control_id=control_id,
        treatment_stats=t_stats,
        control_stats=c_stats,
        mean_delta=mean_delta,
        standard_error=se,
        z_score=z_score,
        drift_alert=alert,
        status=status,
        reason_code=reason,
        srm_audit=srm,
    )
