"""Unit tests for report_rate_circuit (independent of HTTP server)."""

from __future__ import annotations

from decimal import Decimal
import math
import unittest

from campus_ab_breaker.campus_exp_epoch_db import EpochSnapshot
from campus_ab_breaker.core import InvalidTrafficSpecError, StaleConfigHashError
from campus_ab_breaker.report_rate_circuit import (
    BreakerPolicyConfig,
    ReportRateCircuitService,
    ReportSignalWindow,
)


class TestReportRateCircuit(unittest.TestCase):
    """Numerical stability, circuit-breaker state machine, and epoch sync tests."""

    def test_stable_logsumexp_softmax_extreme_logits(self) -> None:
        """Extreme logits (±500) avoid exp overflow/NaN and match Decimal reference < 1e-6."""
        service = ReportRateCircuitService()
        logits = {
            "fee_fraud": 500.0,
            "ghost_posting": 499.0,
            "salary_bait": -500.0,
            "agency_masquerade": 498.5,
        }
        probs, lse = service.score_category_logits(logits)
        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(sum(probs.values()), 1.0, places=9)
        for val in probs.values():
            self.assertTrue(math.isfinite(val))

        # High-precision Decimal reference shifted by max(logits)=500
        shift = Decimal("500")
        dec_exps = {k: (Decimal(str(v)) - shift).exp() for k, v in logits.items()}
        dec_sum = sum(dec_exps.values(), Decimal("0"))
        ref_lse = float(shift + dec_sum.ln())
        self.assertLess(abs(lse - ref_lse), 1e-6)
        for k, p in probs.items():
            ref_p = float(dec_exps[k] / dec_sum)
            self.assertLess(abs(p - ref_p), 1e-6)

        # Also verify negative extreme logits (-500..-503) do not underflow to 0/0 NaN
        neg_probs, neg_lse = service.score_category_logits(
            {"fee_fraud": -500.0, "ghost_posting": -501.0}
        )
        self.assertTrue(math.isfinite(neg_lse))
        self.assertAlmostEqual(sum(neg_probs.values()), 1.0, places=9)

    def test_epoch_sync_invalidates_stale_breaker_cache(self) -> None:
        """Syncing updated EpochSnapshot refreshes thresholds, halts, and rejects stale config_hash."""
        service = ReportRateCircuitService()
        snap_v1 = EpochSnapshot(
            epoch_version=1,
            epoch_label="v1",
            epoch_salt="s1",
            total_buckets=1000,
            config_hash="cfg_v1",
            layers={},
            breaker_policy={"open_report_rate_threshold": 0.05, "min_impressions_for_trip": 100},
            halted_experiments={},
            actor="ops",
            reason="init",
            created_at="2026-04-08T00:00:00+00:00",
        )
        service.sync_from_epoch(snap_v1)
        res_v1 = service.evaluate_window(
            ReportSignalWindow(experiment_id="exp_x", impressions=200, reports_total=8),
            expected_config_hash="cfg_v1",
        )
        self.assertFalse(res_v1.tripped)
        self.assertEqual(res_v1.new_state, "CLOSED")

        snap_v2 = EpochSnapshot(
            epoch_version=2,
            epoch_label="v2",
            epoch_salt="s1",
            total_buckets=1000,
            config_hash="cfg_v2",
            layers={},
            breaker_policy={"open_report_rate_threshold": 0.03, "min_impressions_for_trip": 100},
            halted_experiments={},
            actor="ops",
            reason="tighten_threshold",
            created_at="2026-04-08T00:05:00+00:00",
        )
        service.sync_from_epoch(snap_v2)
        with self.assertRaises(StaleConfigHashError):
            service.evaluate_window(
                ReportSignalWindow(experiment_id="exp_x", impressions=200, reports_total=8),
                expected_config_hash="cfg_v1",
            )

        res_v2 = service.evaluate_window(
            ReportSignalWindow(experiment_id="exp_x", impressions=200, reports_total=8),
            expected_config_hash="cfg_v2",
        )
        self.assertTrue(res_v2.tripped)
        self.assertEqual(res_v2.new_state, "OPEN")
        self.assertIsNotNone(res_v2.ticket)

    def test_closed_to_open_trips_and_emits_ticket(self) -> None:
        """Report rate exceeding threshold triggers OPEN state and emits stop-loss ticket."""
        service = ReportRateCircuitService(
            policy=BreakerPolicyConfig(open_report_rate_threshold=0.035, min_impressions_for_trip=100)
        )
        res = service.evaluate_window(
            ReportSignalWindow(
                experiment_id="exp_cold_boost_v2",
                impressions=500,
                reports_total=28,
                category_logits={"fee_fraud": 4.0, "ghost_posting": 2.0},
            )
        )
        self.assertTrue(res.tripped)
        self.assertEqual(res.new_state, "OPEN")
        self.assertEqual(res.stop_loss_action, "ROUTE_TO_SHIELD_FALLBACK")
        assert res.ticket is not None
        self.assertEqual(res.ticket.dominant_category, "fee_fraud")

    def test_open_transitions_to_half_open_after_cooldown(self) -> None:
        """OPEN state moves to HALF_OPEN canary probe once cooldown_seconds has elapsed."""
        service = ReportRateCircuitService(policy=BreakerPolicyConfig(cooldown_seconds=900))
        res = service.evaluate_window(
            ReportSignalWindow(
                experiment_id="exp_1",
                impressions=10,
                reports_total=0,
                current_state="OPEN",
                elapsed_cooldown_seconds=950,
            )
        )
        self.assertEqual(res.new_state, "HALF_OPEN")
        self.assertEqual(res.stop_loss_action, "THROTTLE_CANARY_10PCT")

    def test_half_open_probe_recovery_and_failure_lock(self) -> None:
        """HALF_OPEN closes on clean probe and locks rollback on repeated breach."""
        service = ReportRateCircuitService(
            policy=BreakerPolicyConfig(
                open_report_rate_threshold=0.03,
                posterior_risk_threshold=0.85,
                half_open_probe_impressions=50,
            )
        )
        clean_res = service.evaluate_window(
            ReportSignalWindow(
                experiment_id="exp_clean",
                impressions=100,
                reports_total=0,
                current_state="HALF_OPEN",
            )
        )
        self.assertEqual(clean_res.new_state, "CLOSED")
        self.assertEqual(clean_res.reason_code, "HALF_OPEN_PROBE_RECOVERED")

        fail_res = service.evaluate_window(
            ReportSignalWindow(
                experiment_id="exp_bad",
                impressions=100,
                reports_total=10,
                current_state="HALF_OPEN",
            )
        )
        self.assertTrue(fail_res.tripped)
        self.assertEqual(fail_res.new_state, "LOCKED_ROLLBACK")
        self.assertEqual(fail_res.stop_loss_action, "FREEZE_AND_ROLLBACK_EPOCH")

    def test_zero_impressions_holds_without_division_error(self) -> None:
        """Zero impressions returns ZERO_IMPRESSIONS_HOLD without ZeroDivisionError."""
        service = ReportRateCircuitService()
        res = service.evaluate_window(
            ReportSignalWindow(experiment_id="exp_zero", impressions=0, reports_total=0)
        )
        self.assertEqual(res.reason_code, "ZERO_IMPRESSIONS_HOLD")
        self.assertEqual(res.report_rate, 0.0)
        self.assertFalse(res.tripped)

    def test_non_finite_logit_raises_invalid_spec(self) -> None:
        """NaN logit is rejected explicitly rather than propagating NaN posteriors."""
        service = ReportRateCircuitService()
        with self.assertRaises(InvalidTrafficSpecError):
            service.score_category_logits({"fee_fraud": float("nan")})


if __name__ == "__main__":
    unittest.main()
