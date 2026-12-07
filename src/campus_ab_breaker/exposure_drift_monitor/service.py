"""Public facade for online exposure drift monitoring and empty-bucket safety."""

from __future__ import annotations

from typing import Iterable, Mapping

from .contracts import DriftMonitorReport, ExposureSrmAudit, WelfordStreamStats
from .drift_ztest import (
    WelfordAccumulator,
    compute_srm_audit,
    evaluate_two_sample_drift,
)


class ExposureDriftMonitorService:
    """Evaluates campus job exposure metric drift and sample ratio balance."""

    def __init__(
        self,
        z_threshold: float = 2.576,
        min_samples: int = 30,
        variance_epsilon: float = 1e-12,
        srm_chi2_threshold: float = 6.635,
    ) -> None:
        self.z_threshold = float(z_threshold)
        self.min_samples = int(min_samples)
        self.variance_epsilon = float(variance_epsilon)
        self.srm_chi2_threshold = float(srm_chi2_threshold)

    def summarize_stream(self, stream_name: str, values: Iterable[float]) -> WelfordStreamStats:
        """Compute Welford single-pass stats for a single exposure stream."""
        acc = WelfordAccumulator(stream_name)
        acc.update_many(values)
        return acc.snapshot()

    def check_srm(
        self,
        observed_treatment: int,
        observed_control: int,
        expected_treatment_share: float = 0.5,
    ) -> ExposureSrmAudit:
        """Audit treatment vs control sample counts for allocation skew or empty buckets."""
        return compute_srm_audit(
            observed_treatment=observed_treatment,
            observed_control=observed_control,
            expected_treatment_share=expected_treatment_share,
            chi2_threshold=self.srm_chi2_threshold,
        )

    def compare_exposure_streams(
        self,
        experiment_id: str,
        control_id: str,
        treatment_values: Iterable[float],
        control_values: Iterable[float],
        expected_treatment_share: float = 0.5,
    ) -> DriftMonitorReport:
        """Compare treatment and control exposure streams using Welford Welch Z-test."""
        return evaluate_two_sample_drift(
            experiment_id=experiment_id,
            control_id=control_id,
            treatment_values=treatment_values,
            control_values=control_values,
            z_threshold=self.z_threshold,
            min_samples=self.min_samples,
            variance_epsilon=self.variance_epsilon,
            expected_treatment_share=expected_treatment_share,
            srm_chi2_threshold=self.srm_chi2_threshold,
        )

    def compare_experiment_map(
        self,
        control_id: str,
        control_values: Iterable[float],
        treatments_by_experiment: Mapping[str, Iterable[float]],
        expected_treatment_share: float = 0.5,
    ) -> list[DriftMonitorReport]:
        """Evaluate multiple treatment streams against a shared baseline control stream."""
        control_cached = list(control_values)
        reports: list[DriftMonitorReport] = []
        for exp_id in sorted(treatments_by_experiment.keys()):
            reports.append(
                self.compare_exposure_streams(
                    experiment_id=exp_id,
                    control_id=control_id,
                    treatment_values=treatments_by_experiment[exp_id],
                    control_values=control_cached,
                    expected_treatment_share=expected_treatment_share,
                )
            )
        return reports
