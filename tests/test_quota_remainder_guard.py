"""Unit tests for quota_remainder_guard (independent of HTTP server)."""

from __future__ import annotations

from decimal import Decimal
import unittest

from campus_ab_breaker.core import InvalidTrafficSpecError
from campus_ab_breaker.quota_remainder_guard import (
    QuotaRemainderGuardService,
    SlotWeightSpec,
)


class TestQuotaRemainderGuard(unittest.TestCase):
    """Largest-remainder allocation, conservation invariant, and edge-weight tests."""

    def test_largest_remainder_exact_conservation(self) -> None:
        """Repeating decimal splits conserve exact total_buckets without rounding drift."""
        guard = QuotaRemainderGuardService(default_total_buckets=1000)
        plan = guard.allocate_from_weights(
            layer_id="recall_layer",
            weights_by_experiment={
                "exp_a": "0.3333",
                "exp_b": "0.3333",
                "exp_c": "0.3334",
            },
            total_buckets=1000,
        )
        self.assertTrue(plan.conservation_ok)
        self.assertEqual(plan.allocated_sum, 1000)
        self.assertEqual(sum(r.bucket_count for r in plan.ranges), 1000)
        ok, code = guard.audit_plan(plan)
        self.assertTrue(ok)
        self.assertEqual(code, "OK")

    def test_equal_thirds_remainder_tie_breaking_deterministic(self) -> None:
        """Three equal 1/3 shares over 1000 buckets allocate 334, 333, 333 deterministically."""
        guard = QuotaRemainderGuardService()
        specs = [
            SlotWeightSpec("slot_b", "exp_b", Decimal("1")),
            SlotWeightSpec("slot_a", "exp_a", Decimal("1")),
            SlotWeightSpec("slot_c", "exp_c", Decimal("1")),
        ]
        plan = guard.allocate_slots("rerank_layer", specs, total_buckets=1000)
        counts = {r.slot_id: r.bucket_count for r in plan.ranges}
        self.assertEqual(counts, {"slot_a": 334, "slot_b": 333, "slot_c": 333})
        self.assertEqual(plan.remainder_buckets_distributed, 1)

    def test_unnormalized_arbitrary_weights_conserve_budget(self) -> None:
        """Arbitrary unnormalized weights (e.g. 7, 11, 19) normalize and conserve 1000 buckets."""
        guard = QuotaRemainderGuardService()
        plan = guard.allocate_from_weights(
            layer_id="cold_start_boost",
            weights_by_experiment={"exp_x": 7, "exp_y": 11, "exp_z": 19},
            total_buckets=1000,
        )
        self.assertEqual(sum(r.bucket_count for r in plan.ranges), 1000)
        self.assertEqual(plan.ranges[0].start_bucket, 0)
        self.assertEqual(plan.ranges[-1].end_bucket, 1000)

    def test_contiguous_half_open_intervals_zero_gap_zero_overlap(self) -> None:
        """Allocated slot ranges form contiguous half-open intervals [start, end)."""
        guard = QuotaRemainderGuardService()
        plan = guard.allocate_from_weights(
            layer_id="fake_job_shield",
            weights_by_experiment={"exp_1": "0.125", "exp_2": "0.375", "exp_3": "0.5"},
            total_buckets=100,
        )
        cursor = 0
        for item in plan.ranges:
            self.assertEqual(item.start_bucket, cursor)
            self.assertEqual(item.end_bucket - item.start_bucket, item.bucket_count)
            cursor = item.end_bucket
        self.assertEqual(cursor, 100)

    def test_negative_or_all_zero_weights_raise(self) -> None:
        """Negative weights or zero total weight raise InvalidTrafficSpecError."""
        guard = QuotaRemainderGuardService()
        with self.assertRaises(InvalidTrafficSpecError):
            guard.allocate_from_weights("recall", {"exp_a": -0.2, "exp_b": 1.2})
        with self.assertRaises(InvalidTrafficSpecError):
            guard.allocate_from_weights("recall", {"exp_a": 0, "exp_b": 0})

    def test_duplicate_slot_ids_rejected(self) -> None:
        """Duplicate slot_id entries raise InvalidTrafficSpecError."""
        guard = QuotaRemainderGuardService()
        with self.assertRaises(InvalidTrafficSpecError):
            guard.allocate_slots(
                "recall",
                [
                    SlotWeightSpec("dup_slot", "exp_a", Decimal("0.5")),
                    SlotWeightSpec("dup_slot", "exp_b", Decimal("0.5")),
                ],
                total_buckets=100,
            )

    def test_multi_layer_allocation_conserves_each_layer(self) -> None:
        """Independent multi-layer allocation conserves bucket sums per layer."""
        guard = QuotaRemainderGuardService(default_total_buckets=500)
        plans = guard.allocate_multi_layer(
            {
                "recall_layer": {"exp_a": "0.4", "exp_b": "0.6"},
                "rerank_layer": {"exp_c": "0.33", "exp_d": "0.33", "exp_e": "0.34"},
            }
        )
        self.assertEqual(set(plans.keys()), {"recall_layer", "rerank_layer"})
        for plan in plans.values():
            self.assertTrue(plan.conservation_ok)
            self.assertEqual(plan.allocated_sum, 500)


if __name__ == "__main__":
    unittest.main()
