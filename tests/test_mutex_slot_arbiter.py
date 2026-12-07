"""Unit tests for mutex_slot_arbiter (independent of HTTP server)."""

from __future__ import annotations

import unittest

from campus_ab_breaker.campus_exp_epoch_db import EpochSnapshot
from campus_ab_breaker.core import InvalidTrafficSpecError, StaleConfigHashError
from campus_ab_breaker.grad_bucket_assigner import (
    GradBucketAssignerService,
    GradSessionRequest,
)
from campus_ab_breaker.mutex_slot_arbiter import (
    MutexSlotArbiterService,
    MutexSlotRule,
)


class TestMutexSlotArbiter(unittest.TestCase):
    """Explicit priority arbitration, conflict audit, and config_hash binding tests."""

    def test_order_invariant_priority_arbitration(self) -> None:
        """Overlapping rules must resolve by explicit priority tier independent of input order."""
        rule_low = MutexSlotRule(
            rule_id="rule_explore_200",
            experiment_id="exp_explore_a",
            layer_id="rerank_layer",
            start_bucket=0,
            end_bucket=1000,
            priority_tier=200,
            is_breaker_shield=False,
        )
        rule_mid = MutexSlotRule(
            rule_id="rule_core_300",
            experiment_id="exp_core_b",
            layer_id="rerank_layer",
            start_bucket=0,
            end_bucket=1000,
            priority_tier=300,
            is_breaker_shield=False,
        )
        rule_shield = MutexSlotRule(
            rule_id="rule_shield_500",
            experiment_id="exp_shield_c",
            layer_id="rerank_layer",
            start_bucket=0,
            end_bucket=1000,
            priority_tier=500,
            is_breaker_shield=True,
        )

        arbiter_fwd = MutexSlotArbiterService()
        arbiter_fwd.load_ad_hoc_rules(
            layer_id="rerank_layer",
            rules=[rule_low, rule_mid, rule_shield],
            total_buckets=1000,
            salt="order_salt",
            config_hash="h1",
        )
        arbiter_rev = MutexSlotArbiterService()
        arbiter_rev.load_ad_hoc_rules(
            layer_id="rerank_layer",
            rules=[rule_shield, rule_mid, rule_low],
            total_buckets=1000,
            salt="order_salt",
            config_hash="h1",
        )

        req = GradSessionRequest(request_id="req_1", grad_uid="grad_2026_100", layer_id="rerank_layer")
        dec_fwd = arbiter_fwd.route_request(req)
        dec_rev = arbiter_rev.route_request(req)
        self.assertEqual(dec_fwd.selected_rule_id, "rule_shield_500")
        self.assertEqual(dec_fwd.selected_experiment_id, "exp_shield_c")
        self.assertEqual(dec_fwd.selected_rule_id, dec_rev.selected_rule_id)
        self.assertEqual(dec_fwd.suppressed_rule_ids, dec_rev.suppressed_rule_ids)
        self.assertEqual(set(dec_fwd.suppressed_rule_ids), {"rule_core_300", "rule_explore_200"})

    def test_config_hash_sync_and_stale_rejection(self) -> None:
        """Syncing new EpochSnapshot invalidates old config_hash and rejects stale hash probes."""
        arbiter = MutexSlotArbiterService()
        snap_v1 = EpochSnapshot(
            epoch_version=1,
            epoch_label="v1",
            epoch_salt="salt_v1",
            total_buckets=1000,
            config_hash="hash_v1_aaa",
            layers={
                "recall_layer": {
                    "salt": "salt_v1",
                    "slots": [
                        {
                            "rule_id": "r1",
                            "experiment_id": "exp_recall_v1",
                            "start_bucket": 0,
                            "end_bucket": 1000,
                            "priority_tier": 300,
                        }
                    ],
                }
            },
            breaker_policy={},
            halted_experiments={},
            actor="tester",
            reason="init",
            created_at="2026-04-08T00:00:00+00:00",
        )
        arbiter.sync_from_epoch(snap_v1)
        req = GradSessionRequest(request_id="r1", grad_uid="grad_99", layer_id="recall_layer")
        dec_v1 = arbiter.route_request(req, expected_config_hash="hash_v1_aaa")
        self.assertEqual(dec_v1.selected_experiment_id, "exp_recall_v1")

        snap_v2 = EpochSnapshot(
            epoch_version=2,
            epoch_label="v2",
            epoch_salt="salt_v1",
            total_buckets=1000,
            config_hash="hash_v2_bbb",
            layers=snap_v1.layers,
            breaker_policy={},
            halted_experiments={
                "exp_recall_v1": {"state": "OPEN", "action": "ROUTE_TO_SHIELD_FALLBACK"}
            },
            actor="breaker",
            reason="halted",
            created_at="2026-04-08T00:05:00+00:00",
        )
        arbiter.sync_from_epoch(snap_v2)
        with self.assertRaises(StaleConfigHashError):
            arbiter.route_request(req, expected_config_hash="hash_v1_aaa")

        dec_v2 = arbiter.route_request(req, expected_config_hash="hash_v2_bbb")
        self.assertTrue(dec_v2.breaker_preempted)
        self.assertEqual(dec_v2.selected_experiment_id, "exp_campus_control_baseline")

    def test_overlap_conflict_audit_records_segments(self) -> None:
        """Partial interval overlap emits accurate segment conflict records."""
        arbiter = MutexSlotArbiterService()
        table = arbiter.load_ad_hoc_rules(
            layer_id="rerank_layer",
            rules=[
                MutexSlotRule("r_a", "exp_a", "rerank_layer", 100, 400, priority_tier=200),
                MutexSlotRule("r_b", "exp_b", "rerank_layer", 250, 500, priority_tier=400),
            ],
            total_buckets=1000,
        )
        self.assertEqual(len(table.conflicts), 1)
        conflict = table.conflicts[0]
        self.assertEqual((conflict.bucket_start, conflict.bucket_end), (250, 400))
        self.assertEqual(conflict.winning_rule_id, "r_b")
        self.assertEqual(conflict.suppressed_rule_ids, ("r_a",))

    def test_degree_targeting_filters_ineligible_rule(self) -> None:
        """Rule restricted to bachelor does not match master graduate request."""
        arbiter = MutexSlotArbiterService()
        arbiter.load_ad_hoc_rules(
            layer_id="rerank_layer",
            rules=[
                MutexSlotRule("r_bach", "exp_bach", "rerank_layer", 0, 1000, priority_tier=400, target_degree="bachelor"),
                MutexSlotRule("r_all", "exp_all", "rerank_layer", 0, 1000, priority_tier=100, target_degree="all"),
            ],
            total_buckets=1000,
        )
        dec_master = arbiter.route_request(
            GradSessionRequest(request_id="m1", grad_uid="grad_m", layer_id="rerank_layer", degree_level="master")
        )
        self.assertEqual(dec_master.selected_experiment_id, "exp_all")

    def test_unknown_layer_routes_to_fallback(self) -> None:
        """Requests for an unconfigured layer fall back cleanly with UNKNOWN_EXPERIMENT_LAYER."""
        arbiter = MutexSlotArbiterService()
        dec = arbiter.route_request(
            GradSessionRequest(request_id="u1", grad_uid="grad_1", layer_id="missing_layer")
        )
        self.assertEqual(dec.status, "FALLBACK")
        self.assertEqual(dec.reason_code, "UNKNOWN_EXPERIMENT_LAYER")
        self.assertEqual(dec.selected_experiment_id, "exp_campus_control_baseline")

    def test_invalid_slot_interval_raises(self) -> None:
        """Inverted or out-of-bounds slot interval raises InvalidTrafficSpecError."""
        arbiter = MutexSlotArbiterService()
        with self.assertRaises(InvalidTrafficSpecError):
            arbiter.load_ad_hoc_rules(
                layer_id="recall_layer",
                rules=[MutexSlotRule("bad", "exp_bad", "recall_layer", 500, 500)],
                total_buckets=1000,
            )

    def test_non_overlapping_partition_produces_zero_conflicts(self) -> None:
        """Contiguous half-open intervals produce zero overlap conflicts and exact bucket routing."""
        arbiter = MutexSlotArbiterService()
        table = arbiter.load_ad_hoc_rules(
            layer_id="recall_layer",
            rules=[
                MutexSlotRule("r1", "exp_1", "recall_layer", 0, 500, priority_tier=300),
                MutexSlotRule("r2", "exp_2", "recall_layer", 500, 1000, priority_tier=300),
            ],
            total_buckets=1000,
            salt="clean_salt",
        )
        self.assertEqual(len(table.conflicts), 0)
        assigner = GradBucketAssignerService(total_buckets=1000, epoch_salt="clean_salt")
        req = GradSessionRequest(request_id="c1", grad_uid="grad_2026_1", layer_id="recall_layer")
        expected_bucket = assigner.assign_single(req).bucket_id
        assert expected_bucket is not None
        decision = arbiter.route_request(req)
        self.assertEqual(decision.bucket_id, expected_bucket)
        self.assertEqual(
            decision.selected_experiment_id,
            "exp_1" if expected_bucket < 500 else "exp_2",
        )


if __name__ == "__main__":
    unittest.main()
