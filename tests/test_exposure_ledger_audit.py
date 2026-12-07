"""Unit tests for epoch-quota-aware exposure ledger drift review (M8).

Covers the four headline guarantees:
1. Actual ledger exposures are the only input; expected shares come from the
   effective quota of each exposure's own generation.
2. ``FALLBACK_DIVERTED`` rows are attributed separately and never counted toward
   the original control group.
3. Underpowered ledgers (late samples) only return INSUFFICIENT_SAMPLE, never a
   stop-loss trigger.
4. Sufficiently-powered severe SRM drift yields a traceable CRITICAL verdict that
   can drive the existing circuit-breaker halt.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from campus_ab_breaker.campus_ab_chronicle import CampusAbChronicleService
from campus_ab_breaker.exposure_ledger_audit import (
    EpochExpectedQuota,
    ExposureLedgerAuditService,
    LedgerExposureRow,
)
from campus_ab_breaker.exposure_ledger_audit.ledger_audit_engine import epoch_chi_square


def _row(
    row_id: str,
    arm: str,
    epoch: int = 1,
    *,
    experiment: str = "exp_a",
    control: str = "ctrl_a",
    attribution: str = "ROUTED",
    metric: float = 1.0,
    ticket: str | None = None,
) -> LedgerExposureRow:
    return LedgerExposureRow(
        ledger_row_id=row_id,
        experiment_id=experiment,
        control_id=control,
        epoch_version=epoch,
        bucket_id=hash(row_id) % 1000,
        exposure_metric=metric,
        assigned_arm=arm,
        attribution=attribution,
        source_ticket_id=ticket,
        observed_at="2026-04-08T00:00:00Z",
    )


def _quota(
    epoch: int,
    t_weight: float,
    c_weight: float,
    *,
    experiment: str = "exp_a",
    control: str = "ctrl_a",
    config_hash: str = "",
) -> EpochExpectedQuota:
    return EpochExpectedQuota(
        epoch_version=epoch,
        experiment_id=experiment,
        control_id=control,
        treatment_weight=t_weight,
        control_weight=c_weight,
        config_hash=config_hash or f"hash_e{epoch}",
    )


class TestEpochQuotaAwareSrm(unittest.TestCase):
    """Expected shares always resolve from the exposure's own generation."""

    def test_expected_share_uses_own_epoch_quota(self) -> None:
        """A 50/50 observed split is healthy in a 50/50 epoch but drifts in a 1/3-2/3 epoch."""
        service = ExposureLedgerAuditService(min_samples_per_side=5, critical_chi2_threshold=15.0)
        # Epoch 1: in-domain share 0.5, observed 30/30 -> chi2 = 0.
        rows_e1 = [_row(f"e1_t_{i}", "TREATMENT", 1) for i in range(30)]
        rows_e1 += [_row(f"e1_c_{i}", "CONTROL", 1) for i in range(30)]
        quota_e1 = _quota(1, 0.3, 0.3)  # 0.3/(0.3+0.3) = 0.5
        review_e1 = service.review(rows_e1, [quota_e1])
        finding_e1 = review_e1.findings[0]
        self.assertEqual(finding_e1.severity, "HEALTHY")
        self.assertAlmostEqual(finding_e1.pooled_chi_square, 0.0, places=6)
        self.assertAlmostEqual(finding_e1.pooled_expected_treatment_share, 0.5, places=6)

        # Same 30/30 observed split under epoch-2 quota 0.2 vs 0.4 -> share 1/3 -> large chi2.
        rows_e2 = [_row(f"e2_t_{i}", "TREATMENT", 2) for i in range(30)]
        rows_e2 += [_row(f"e2_c_{i}", "CONTROL", 2) for i in range(30)]
        quota_e2 = _quota(2, 0.2, 0.4)  # 0.2/0.6 = 0.3333...
        chi2, exp_t, exp_c = epoch_chi_square(30, 30, quota_e2.expected_treatment_share)
        # total=60, exp_t=20/exp_c=40 -> (30-20)^2/20 + (30-40)^2/40 = 7.5
        self.assertAlmostEqual(chi2, 7.5, places=6)
        self.assertGreater(chi2, 6.635)
        self.assertAlmostEqual(exp_t, 20.0, places=6)
        self.assertAlmostEqual(exp_c, 40.0, places=6)
        review_e2 = service.review(rows_e2, [quota_e2])
        self.assertIn(review_e2.findings[0].severity, {"WARNING", "CRITICAL"})
        self.assertNotEqual(review_e2.findings[0].severity, "HEALTHY")

    def test_mixed_epoch_ledger_pools_epoch_evidence_with_generation_quotas(self) -> None:
        """Cross-generation ledger evaluates every epoch against its own quota then pools chi2."""
        service = ExposureLedgerAuditService(min_samples_per_side=5)
        rows: list[LedgerExposureRow] = []
        # Epoch 1 balanced 12/12 under 0.5 share -> chi2 0.
        rows += [_row(f"m1_t_{i}", "TREATMENT", 1) for i in range(12)]
        rows += [_row(f"m1_c_{i}", "CONTROL", 1) for i in range(12)]
        # Epoch 2 observed 12/12 under 1/3 share -> drift contribution.
        rows += [_row(f"m2_t_{i}", "TREATMENT", 2) for i in range(12)]
        rows += [_row(f"m2_c_{i}", "CONTROL", 2) for i in range(12)]
        review = service.review(rows, [_quota(1, 0.3, 0.3), _quota(2, 0.2, 0.4)])
        finding = review.findings[0]
        self.assertEqual(finding.touched_epoch_versions, (1, 2))
        self.assertEqual(len(finding.evidence), 2)
        by_epoch = {e.epoch_version: e for e in finding.evidence}
        self.assertAlmostEqual(by_epoch[1].expected_treatment_share, 0.5, places=6)
        self.assertAlmostEqual(by_epoch[2].expected_treatment_share, 1.0 / 3.0, places=6)
        self.assertAlmostEqual(by_epoch[1].epoch_chi_square, 0.0, places=6)
        self.assertGreater(by_epoch[2].epoch_chi_square, 0.0)
        self.assertAlmostEqual(
            finding.pooled_chi_square,
            by_epoch[1].epoch_chi_square + by_epoch[2].epoch_chi_square,
            places=6,
        )
        # Every evidence fragment carries its config_hash for traceability.
        self.assertEqual(by_epoch[1].config_hash, "hash_e1")
        self.assertEqual(by_epoch[2].config_hash, "hash_e2")

    def test_rows_without_matching_quota_are_flagged_not_silently_scored(self) -> None:
        """Ledger rows whose generation has no known quota are reported, never assumed healthy."""
        service = ExposureLedgerAuditService(min_samples_per_side=2)
        rows = [_row("q_t_1", "TREATMENT", 7), _row("q_c_1", "CONTROL", 7)]
        review = service.review(rows, [])
        finding = review.findings[0]
        self.assertEqual(finding.severity, "UNQUOTED")
        self.assertEqual(finding.reason_code, "MISSING_EPOCH_QUOTA")
        self.assertFalse(finding.breaker_trigger_recommended)
        self.assertEqual(review.rows_without_quota, 2)
        self.assertIn("q_t_1", finding.missing_quota_row_ids)


class TestFallbackAttribution(unittest.TestCase):
    """Report-breaker fallback exposures never contaminate the original control group."""

    def test_fallback_diverted_rows_excluded_from_both_arms(self) -> None:
        service = ExposureLedgerAuditService(min_samples_per_side=5)
        rows = [_row(f"t_{i}", "TREATMENT", 1) for i in range(20)]
        rows += [_row(f"c_{i}", "CONTROL", 1) for i in range(20)]
        # 6 exposures redirected to baseline after a breaker trip.
        rows += [
            _row(
                f"fb_{i}",
                "TREATMENT",
                1,
                attribution="FALLBACK_DIVERTED",
                ticket="tkt_breaker_1",
            )
            for i in range(6)
        ]
        review = service.review(rows, [_quota(1, 0.5, 0.5)])
        finding = review.findings[0]
        self.assertEqual(finding.observed_treatment_total, 20)
        self.assertEqual(finding.observed_control_total, 20)
        self.assertEqual(finding.fallback_diverted_total, 6)
        self.assertEqual(review.total_fallback_diverted, 6)
        # Balanced 20/20 remains healthy despite the extra diverted rows.
        self.assertEqual(finding.severity, "HEALTHY")
        evidence = finding.evidence[0]
        self.assertEqual(evidence.fallback_diverted, 6)
        self.assertEqual(
            set(evidence.fallback_row_ids), {f"fb_{i}" for i in range(6)}
        )
        self.assertEqual(set(evidence.ledger_row_ids), {r.ledger_row_id for r in rows if r.attribution == "ROUTED"})

    def test_fallback_diversion_cannot_manufacture_control_skew(self) -> None:
        """If diverted rows were wrongly counted as control, SRM would fire; attribution must prevent it."""
        service = ExposureLedgerAuditService(min_samples_per_side=5)
        rows = [_row(f"t_{i}", "TREATMENT", 1) for i in range(25)]
        rows += [_row(f"c_{i}", "CONTROL", 1) for i in range(25)]
        rows += [
            _row(f"fb_{i}", "TREATMENT", 1, attribution="FALLBACK_DIVERTED", ticket="tkt_x")
            for i in range(15)
        ]
        finding = service.review(rows, [_quota(1, 0.5, 0.5)]).findings[0]
        self.assertEqual(finding.observed_control_total, 25)
        self.assertEqual(finding.severity, "HEALTHY")
        self.assertAlmostEqual(finding.pooled_chi_square, 0.0, places=6)


class TestMinimumSampleGuard(unittest.TestCase):
    """Late, small samples must not be mistaken for an experiment anomaly."""

    def test_insufficient_sample_never_recommends_breaker(self) -> None:
        service = ExposureLedgerAuditService(min_samples_per_side=30)
        rows = [_row("late_t_1", "TREATMENT", 3), _row("late_t_2", "TREATMENT", 3)]
        rows += [_row("late_c_1", "CONTROL", 3), _row("late_c_2", "CONTROL", 3)]
        # Even an extreme-looking observed split cannot trip the guard below min samples.
        finding = service.review(rows, [_quota(3, 0.5, 0.5)]).findings[0]
        self.assertEqual(finding.severity, "INSUFFICIENT_SAMPLE")
        self.assertEqual(finding.reason_code, "BELOW_MIN_SAMPLE_THRESHOLD")
        self.assertFalse(finding.breaker_trigger_recommended)
        self.assertEqual(finding.stop_loss_action, "HOLD_WAIT_FOR_LATE_EXPOSURES")
        self.assertEqual(finding.min_samples_per_side, 30)

    def test_one_sided_small_sample_is_also_held(self) -> None:
        service = ExposureLedgerAuditService(min_samples_per_side=10)
        rows = [_row(f"t_{i}", "TREATMENT", 1) for i in range(40)]
        rows += [_row("c_1", "CONTROL", 1), _row("c_2", "CONTROL", 1)]
        finding = service.review(rows, [_quota(1, 0.5, 0.5)]).findings[0]
        self.assertEqual(finding.severity, "INSUFFICIENT_SAMPLE")
        self.assertFalse(finding.breaker_trigger_recommended)

    def test_sample_file_late_arriving_scenario_is_held_not_tripped(self) -> None:
        """The bundled late-arrival scenario stays in HOLD even with a visibly skewed ratio."""
        sample_path = Path(__file__).resolve().parents[1] / "sample_data" / "campus_exposure_ledger_audit.json"
        data = json.loads(sample_path.read_text(encoding="utf-8"))
        late = data["late_arriving_scenario"]
        service = ExposureLedgerAuditService(min_samples_per_side=30)
        rows = [LedgerExposureRow.from_dict(item) for item in late["rows"]]
        quota = EpochExpectedQuota.from_dict(late["quota"])
        finding = service.review(rows, [quota]).findings[0]
        self.assertEqual(finding.severity, "INSUFFICIENT_SAMPLE")
        self.assertFalse(finding.breaker_trigger_recommended)


class TestSeverityAndStopLossVerdict(unittest.TestCase):
    """Severity ladder and stop-loss actions map deterministically to chi-square bands."""

    def _balanced_rows(self, n: int) -> list[LedgerExposureRow]:
        rows = [_row(f"bt_{i}", "TREATMENT", 1) for i in range(n)]
        rows += [_row(f"bc_{i}", "CONTROL", 1) for i in range(n)]
        return rows

    def test_healthy_verdict_serves_experiment(self) -> None:
        service = ExposureLedgerAuditService(min_samples_per_side=10)
        finding = service.review(self._balanced_rows(30), [_quota(1, 0.5, 0.5)]).findings[0]
        self.assertEqual(finding.severity, "HEALTHY")
        self.assertEqual(finding.status, "DRIFT_OK")
        self.assertEqual(finding.stop_loss_action, "SERVE_EXPERIMENT")
        self.assertFalse(finding.breaker_trigger_recommended)

    def test_warning_band_monitors_without_breaker(self) -> None:
        service = ExposureLedgerAuditService(
            min_samples_per_side=10, srm_chi2_threshold=6.635, critical_chi2_threshold=20.0
        )
        # 40/20 observed under 0.5 share -> chi2 = 6.67, inside warning band.
        rows = [_row(f"wt_{i}", "TREATMENT", 1) for i in range(40)]
        rows += [_row(f"wc_{i}", "CONTROL", 1) for i in range(20)]
        finding = service.review(rows, [_quota(1, 0.5, 0.5)]).findings[0]
        self.assertEqual(finding.severity, "WARNING")
        self.assertEqual(finding.reason_code, "SRM_CHI2_EXCEEDED")
        self.assertFalse(finding.breaker_trigger_recommended)
        self.assertEqual(finding.stop_loss_action, "HOLD_MONITOR")

    def test_critical_band_recommends_breaker_halt(self) -> None:
        service = ExposureLedgerAuditService(
            min_samples_per_side=10, srm_chi2_threshold=6.635, critical_chi2_threshold=15.0
        )
        # 60/20 observed under 0.5 share -> chi2 = 20.0 -> critical.
        rows = [_row(f"xt_{i}", "TREATMENT", 1) for i in range(60)]
        rows += [_row(f"xc_{i}", "CONTROL", 1) for i in range(20)]
        finding = service.review(rows, [_quota(1, 0.5, 0.5)]).findings[0]
        self.assertEqual(finding.severity, "CRITICAL")
        self.assertEqual(finding.status, "SRM_CRITICAL")
        self.assertTrue(finding.breaker_trigger_recommended)
        self.assertEqual(finding.stop_loss_action, "ROUTE_TO_SHIELD_FALLBACK")

    def test_metric_mean_shift_with_balanced_allocation_is_warning_only(self) -> None:
        """Allocation SRM stays balanced while exposure metrics shift -> monitor, do not halt."""
        service = ExposureLedgerAuditService(min_samples_per_side=10, z_threshold=2.576)
        rows = [
            _row(f"mt_{i}", "TREATMENT", 1, metric=100004.0 + 0.1 * (i % 4))
            for i in range(40)
        ]
        rows += [
            _row(f"mc_{i}", "CONTROL", 1, metric=100000.0 + 0.1 * (i % 4))
            for i in range(40)
        ]
        finding = service.review(rows, [_quota(1, 0.5, 0.5)]).findings[0]
        self.assertAlmostEqual(finding.pooled_chi_square, 0.0, places=6)
        self.assertTrue(finding.metric_drift_alert)
        self.assertEqual(finding.severity, "WARNING")
        self.assertEqual(finding.reason_code, "METRIC_MEAN_SHIFT_ALLOCATIONS_BALANCED")
        self.assertFalse(finding.breaker_trigger_recommended)


class TestSampleLedgerEndToEnd(unittest.TestCase):
    """The bundled realistic ledger produces the documented review verdicts."""

    def setUp(self) -> None:
        sample_path = Path(__file__).resolve().parents[1] / "sample_data" / "campus_exposure_ledger_audit.json"
        self.data = json.loads(sample_path.read_text(encoding="utf-8"))
        self.service = ExposureLedgerAuditService(
            min_samples_per_side=30,
            srm_chi2_threshold=6.635,
            critical_chi2_threshold=15.0,
        )

    def test_bundled_ledger_critical_drift_and_fallback_attribution(self) -> None:
        rows = [LedgerExposureRow.from_dict(item) for item in self.data["exposure_rows"]]
        quotas = [EpochExpectedQuota.from_dict(item) for item in self.data["epoch_quotas"]]
        review = self.service.review(rows, quotas)
        findings = {f.experiment_id: f for f in review.findings}

        cold = findings["exp_cold_boost_v2"]
        self.assertEqual(cold.severity, "CRITICAL")
        self.assertTrue(cold.breaker_trigger_recommended)
        # Five report-breaker fallback rows are isolated, not counted as control.
        self.assertEqual(cold.fallback_diverted_total, 5)
        self.assertEqual(cold.touched_epoch_versions, (1, 2))
        by_epoch = {e.epoch_version: e for e in cold.evidence}
        self.assertAlmostEqual(by_epoch[1].expected_treatment_share, 0.5, places=6)
        self.assertAlmostEqual(by_epoch[2].expected_treatment_share, 1.0 / 3.0, places=6)
        self.assertGreaterEqual(cold.pooled_chi_square, 15.0)

        # Salary debias has only 8 samples per side -> held, never tripped.
        salary = findings["exp_salary_debias_v1"]
        self.assertEqual(salary.severity, "INSUFFICIENT_SAMPLE")
        self.assertFalse(salary.breaker_trigger_recommended)

    def test_review_id_is_deterministic_and_present(self) -> None:
        rows = [LedgerExposureRow.from_dict(item) for item in self.data["exposure_rows"]]
        quotas = [EpochExpectedQuota.from_dict(item) for item in self.data["epoch_quotas"]]
        review = self.service.review(rows, quotas)
        self.assertTrue(review.review_id.startswith("review_"))
        self.assertEqual(len(review.review_id), len("review_") + 16)


class TestDriftReviewPersistence(unittest.TestCase):
    """Review findings and evidence chains persist in the chronicle with queryable traceability."""

    def test_review_persists_and_is_queryable_by_experiment_and_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            chronicle = CampusAbChronicleService(db_path=Path(tmpdir) / "drift.db")
            service = ExposureLedgerAuditService(min_samples_per_side=5, critical_chi2_threshold=15.0)
            # 55/15 observed under 0.5 share -> chi2 ~= 22.86 -> critical.
            rows = [_row(f"pt_{i}", "TREATMENT", 2) for i in range(55)]
            rows += [_row(f"pc_{i}", "CONTROL", 2) for i in range(15)]
            review = service.review(rows, [_quota(2, 0.5, 0.5)])
            stored = chronicle.record_drift_review_bundle(review)
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0].experiment_id, "exp_a")
            self.assertTrue(stored[0].breaker_trigger_recommended)
            self.assertEqual(stored[0].epoch_versions, (2,))
            # Evidence JSON round-trips the per-epoch quota and ledger row ids.
            evidence = json.loads(stored[0].evidence_json)
            self.assertEqual(evidence[0]["epoch_version"], 2)
            self.assertAlmostEqual(evidence[0]["expected_treatment_share"], 0.5, places=6)
            self.assertIn("pt_0", evidence[0]["ledger_row_ids"])

            by_exp = chronicle.find_drift_reviews(experiment_id="exp_a")
            self.assertEqual(len(by_exp), 1)
            by_epoch = chronicle.find_drift_reviews(epoch_version=2)
            self.assertEqual(len(by_epoch), 1)
            miss = chronicle.find_drift_reviews(epoch_version=99)
            self.assertEqual(miss, [])
            unknown = chronicle.find_drift_reviews(experiment_id="nope")
            self.assertEqual(unknown, [])

    def test_persistence_survives_service_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "persist_drift.db"
            service = ExposureLedgerAuditService(min_samples_per_side=2)
            rows = [_row("rt", "TREATMENT", 1), _row("rc", "CONTROL", 1)]
            review = service.review(rows, [_quota(1, 0.5, 0.5)])
            c1 = CampusAbChronicleService(db_path=db_path)
            c1.record_drift_review_bundle(review)
            c2 = CampusAbChronicleService(db_path=db_path)
            fetched = c2.find_drift_reviews(experiment_id="exp_a")
            self.assertEqual(len(fetched), 1)
            self.assertEqual(fetched[0].severity, "INSUFFICIENT_SAMPLE")

    def test_recent_bundle_includes_drift_reviews(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            chronicle = CampusAbChronicleService(db_path=Path(tmpdir) / "bundle.db")
            service = ExposureLedgerAuditService(min_samples_per_side=2)
            review = service.review(
                [_row("a", "TREATMENT", 1), _row("b", "CONTROL", 1)],
                [_quota(1, 0.5, 0.5)],
            )
            chronicle.record_drift_review_bundle(review)
            bundle = chronicle.recent_bundle(limit=10)
            self.assertEqual(len(bundle.drift_reviews), 1)
            payload = bundle.to_dict()
            self.assertIn("drift_reviews", payload)
            self.assertEqual(payload["drift_reviews"][0]["experiment_id"], "exp_a")


if __name__ == "__main__":
    unittest.main()
