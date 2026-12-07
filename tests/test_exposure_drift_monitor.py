"""Unit tests for exposure_drift_monitor (independent of HTTP server)."""

from __future__ import annotations

import math
import statistics
import unittest

from campus_ab_breaker.exposure_drift_monitor import ExposureDriftMonitorService


class TestExposureDriftMonitor(unittest.TestCase):
    """Welford online variance, catastrophic cancellation defense, and empty-bucket tests."""

    def test_welford_large_offset_and_zero_variance(self) -> None:
        """Large constant offset (1e8 + tiny delta) and constant zero-variance streams remain finite and accurate."""
        monitor = ExposureDriftMonitorService(z_threshold=2.576, min_samples=30, variance_epsilon=1e-12)
        offset = 100_000_000.0
        deltas_t = [0.0001 * ((i % 5) + 1) for i in range(40)]
        deltas_c = [0.0001 * ((i % 5) + 1) for i in range(40)]
        stream_t = [offset + d for d in deltas_t]
        stream_c = [offset + d for d in deltas_c]

        # Naive E[x^2] - E[x]^2 with float64 under offset 1e8 suffers catastrophic cancellation!
        stats = monitor.summarize_stream("large_offset", stream_t)
        expected_var = statistics.variance(deltas_t)
        self.assertTrue(math.isfinite(stats.variance))
        self.assertGreaterEqual(stats.variance, 0.0)
        self.assertAlmostEqual(stats.variance, expected_var, places=9)

        # Zero-variance constant identical streams must not divide by zero or return NaN
        const_a = [1_000_000.0] * 35
        const_b = [1_000_000.0] * 35
        const_report = monitor.compare_exposure_streams("exp_const", "ctrl", const_a, const_b)
        self.assertEqual(const_report.status, "ZERO_VARIANCE")
        self.assertEqual(const_report.reason_code, "CONSTANT_IDENTICAL_STREAMS")
        self.assertEqual(const_report.z_score, 0.0)
        self.assertFalse(const_report.drift_alert)
        self.assertTrue(math.isfinite(const_report.standard_error))

        # Identical large-offset streams have zero z-score
        same_report = monitor.compare_exposure_streams("exp_offset", "ctrl", stream_t, stream_c)
        self.assertAlmostEqual(same_report.z_score, 0.0, places=9)
        self.assertFalse(same_report.drift_alert)

    def test_empty_bucket_zero_denominator_guard(self) -> None:
        """Empty treatment/control exposure buckets return EMPTY_BUCKET without ZeroDivisionError."""
        monitor = ExposureDriftMonitorService()
        report_empty_t = monitor.compare_exposure_streams(
            experiment_id="exp_empty",
            control_id="ctrl",
            treatment_values=[],
            control_values=[1.0, 2.0, 3.0],
        )
        self.assertEqual(report_empty_t.status, "EMPTY_BUCKET")
        self.assertEqual(report_empty_t.reason_code, "EMPTY_EXPOSURE_BUCKET")
        self.assertIsNotNone(report_empty_t.srm_audit)
        assert report_empty_t.srm_audit is not None
        self.assertEqual(report_empty_t.srm_audit.status, "EMPTY_BUCKET")

        srm_both_zero = monitor.check_srm(observed_treatment=0, observed_control=0)
        self.assertEqual(srm_both_zero.status, "EMPTY_BUCKET")
        self.assertEqual(srm_both_zero.reason_code, "ZERO_TOTAL_EXPOSURES")

    def test_true_mean_shift_triggers_drift_alert(self) -> None:
        """Significant treatment exposure shift exceeds z_threshold and sets drift_alert=True."""
        monitor = ExposureDriftMonitorService(z_threshold=2.576, min_samples=30)
        t_vals = [100004.0 + 0.1 * (i % 4) for i in range(40)]
        c_vals = [100000.0 + 0.1 * (i % 4) for i in range(40)]
        report = monitor.compare_exposure_streams("exp_boost", "ctrl", t_vals, c_vals)
        self.assertTrue(report.drift_alert)
        self.assertEqual(report.status, "DRIFT_ALERT")
        self.assertGreater(report.z_score, 10.0)

    def test_srm_chi_square_detects_imbalanced_traffic(self) -> None:
        """Severely skewed sample counts relative to 50/50 split trigger SRM alert."""
        monitor = ExposureDriftMonitorService(srm_chi2_threshold=6.635)
        srm = monitor.check_srm(observed_treatment=650, observed_control=350, expected_treatment_share=0.5)
        self.assertTrue(srm.srm_detected)
        self.assertEqual(srm.status, "SRM_ALERT")
        self.assertAlmostEqual(srm.chi_square_stat, 90.0, places=5)

    def test_insufficient_sample_returns_explicit_status(self) -> None:
        """Streams below min_samples return INSUFFICIENT_SAMPLE without false drift alert."""
        monitor = ExposureDriftMonitorService(min_samples=30)
        report = monitor.compare_exposure_streams("exp_small", "ctrl", [10.0] * 10, [1.0] * 10)
        self.assertEqual(report.status, "INSUFFICIENT_SAMPLE")
        self.assertFalse(report.drift_alert)

    def test_non_finite_values_skipped_and_counted(self) -> None:
        """NaN/Inf entries are skipped without poisoning Welford mean or variance."""
        monitor = ExposureDriftMonitorService()
        stats = monitor.summarize_stream(
            "dirty_stream",
            [10.0, float("nan"), 12.0, float("inf"), 14.0],
        )
        self.assertEqual(stats.count, 3)
        self.assertEqual(stats.non_finite_skipped, 2)
        self.assertAlmostEqual(stats.mean, 12.0, places=6)
        self.assertAlmostEqual(stats.variance, 4.0, places=6)

    def test_compare_experiment_map_sorts_deterministically(self) -> None:
        """Batch comparison across multiple experiments returns sorted deterministic reports."""
        monitor = ExposureDriftMonitorService(min_samples=5)
        reports = monitor.compare_experiment_map(
            control_id="ctrl",
            control_values=[1.0, 1.1, 0.9, 1.0, 1.0],
            treatments_by_experiment={
                "exp_b": [1.0, 1.1, 0.9, 1.0, 1.0],
                "exp_a": [5.0, 5.1, 4.9, 5.0, 5.0],
            },
        )
        self.assertEqual([r.experiment_id for r in reports], ["exp_a", "exp_b"])
        self.assertTrue(reports[0].drift_alert)
        self.assertFalse(reports[1].drift_alert)


if __name__ == "__main__":
    unittest.main()
