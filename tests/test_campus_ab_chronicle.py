"""Unit tests for campus_ab_chronicle (independent of HTTP server)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from campus_ab_breaker.campus_ab_chronicle import CampusAbChronicleService
from campus_ab_breaker.campus_exp_epoch_db import EpochSnapshot
from campus_ab_breaker.exposure_drift_monitor import ExposureDriftMonitorService
from campus_ab_breaker.mutex_slot_arbiter import MutexRouteDecision
from campus_ab_breaker.quota_remainder_guard import QuotaRemainderGuardService
from campus_ab_breaker.report_rate_circuit import BreakerTripTicket


class TestCampusAbChronicle(unittest.TestCase):
    """Persistent effective view ledger, breaker ticket ledger, and atomic JSON export tests."""

    def test_chronicle_tracks_epoch_config_hash_transitions(self) -> None:
        """Chronicle updates tracked active epoch_version/config_hash and stamps persisted views."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "chronicle.db"
            chronicle = CampusAbChronicleService(db_path=db_path)

            snap_v1 = EpochSnapshot(
                epoch_version=1,
                epoch_label="v1",
                epoch_salt="s1",
                total_buckets=1000,
                config_hash="hash_v1",
                layers={},
                breaker_policy={},
                halted_experiments={},
                actor="ops",
                reason="init",
                created_at="2026-04-08T00:00:00+00:00",
            )
            chronicle.sync_from_epoch(snap_v1)
            view_v1 = chronicle.record_routing_view(
                [
                    MutexRouteDecision("r1", "g1", "recall_layer", 12, "rule_a", "exp_a", epoch_version=1, config_hash="hash_v1")
                ]
            )
            self.assertEqual(view_v1.config_hash, "hash_v1")

            snap_v2 = EpochSnapshot(
                epoch_version=2,
                epoch_label="v2",
                epoch_salt="s2",
                total_buckets=1000,
                config_hash="hash_v2",
                layers={},
                breaker_policy={},
                halted_experiments={},
                actor="ops",
                reason="update",
                created_at="2026-04-08T00:10:00+00:00",
            )
            chronicle.sync_from_epoch(snap_v2)
            view_v2 = chronicle.record_routing_view(
                [
                    MutexRouteDecision("r2", "g2", "recall_layer", 15, "rule_b", "exp_b", epoch_version=2, config_hash="hash_v2")
                ]
            )
            self.assertEqual(view_v2.config_hash, "hash_v2")
            bundle = chronicle.recent_bundle(limit=5)
            self.assertEqual(bundle.active_epoch_version, 2)
            self.assertEqual(bundle.active_config_hash, "hash_v2")
            self.assertEqual([v.config_hash for v in bundle.effective_views], ["hash_v2", "hash_v1"])

    def test_record_routing_view_aggregates_counts(self) -> None:
        """Effective routing view counts ROUTED, PREEMPTED, REJECTED and per-experiment totals."""
        with tempfile.TemporaryDirectory() as tmpdir:
            chronicle = CampusAbChronicleService(db_path=Path(tmpdir) / "views.db")
            decisions = [
                MutexRouteDecision("1", "g1", "recall", 10, "r1", "exp_a", status="ROUTED"),
                MutexRouteDecision("2", "g2", "recall", 20, "r2", "exp_ctrl", status="PREEMPTED", breaker_preempted=True),
                MutexRouteDecision("3", "", "recall", None, "r3", "exp_ctrl", status="REJECTED"),
            ]
            view = chronicle.record_routing_view(decisions, epoch_version=1, config_hash="h1")
            self.assertEqual(view.total_requests, 3)
            self.assertEqual(view.routed_count, 1)
            self.assertEqual(view.preempted_count, 1)
            self.assertEqual(view.rejected_count, 1)
            self.assertEqual(view.experiment_counts, {"exp_a": 1, "exp_ctrl": 2})

    def test_record_breaker_ticket_persists(self) -> None:
        """Stop-loss breaker tickets persist into SQLite WAL and appear in recent_bundle."""
        with tempfile.TemporaryDirectory() as tmpdir:
            chronicle = CampusAbChronicleService(db_path=Path(tmpdir) / "tickets.db")
            ticket = BreakerTripTicket(
                ticket_id="tkt_abc123",
                experiment_id="exp_cold_boost_v2",
                previous_state="CLOSED",
                new_state="OPEN",
                stop_loss_action="ROUTE_TO_SHIELD_FALLBACK",
                report_rate=0.058,
                posterior_risk_score=0.94,
                dominant_category="fee_fraud",
                epoch_version=1,
                config_hash="h1",
                issued_at="2026-04-08T01:00:00+00:00",
                reason_code="FAKE_JOB_REPORT_RATE_EXCEEDED",
            )
            chronicle.record_breaker_ticket(ticket)
            bundle = chronicle.recent_bundle(limit=10)
            self.assertEqual(len(bundle.breaker_tickets), 1)
            self.assertEqual(bundle.breaker_tickets[0].ticket_id, "tkt_abc123")
            self.assertEqual(bundle.breaker_tickets[0].dominant_category, "fee_fraud")

    def test_atomic_snapshot_export_with_audits(self) -> None:
        """Atomic JSON export writes valid JSON including drift_reports and quota_plans."""
        with tempfile.TemporaryDirectory() as tmpdir:
            chronicle = CampusAbChronicleService(db_path=Path(tmpdir) / "exp.db")
            drift = ExposureDriftMonitorService(min_samples=3).compare_exposure_streams(
                "exp_a", "ctrl", [1.0, 2.0, 3.0], [1.0, 2.0, 3.0]
            )
            quota = QuotaRemainderGuardService().allocate_from_weights(
                "recall", {"exp_a": "0.5", "ctrl": "0.5"}, total_buckets=100
            )
            out_path = Path(tmpdir) / "nested" / "snapshot.json"
            written = chronicle.export_snapshot(
                out_path,
                drift_reports=[drift],
                quota_plans=[quota],
            )
            self.assertTrue(written.exists())
            data = json.loads(written.read_text(encoding="utf-8"))
            self.assertIn("audits", data)
            self.assertEqual(len(data["audits"]["drift_reports"]), 1)
            self.assertEqual(len(data["audits"]["quota_plans"]), 1)

    def test_atomic_export_overwrites_cleanly_without_leftover_tmp(self) -> None:
        """Repeated atomic exports overwrite destination cleanly with no .tmp residue."""
        with tempfile.TemporaryDirectory() as tmpdir:
            chronicle = CampusAbChronicleService(db_path=Path(tmpdir) / "ow.db")
            out_path = Path(tmpdir) / "snap.json"
            chronicle.export_snapshot(out_path)
            chronicle.record_routing_view(
                [MutexRouteDecision("1", "g1", "recall", 5, "r1", "exp_a")]
            )
            chronicle.export_snapshot(out_path)
            leftovers = [p.name for p in Path(tmpdir).iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])
            parsed = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(len(parsed["effective_views"]), 1)

    def test_persistence_across_new_service_instance(self) -> None:
        """Records committed in one service instance are readable by a new instance on same DB."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "persist.db"
            c1 = CampusAbChronicleService(db_path=db_path)
            c1.record_routing_view([MutexRouteDecision("1", "g1", "recall", 5, "r1", "exp_a")])
            c2 = CampusAbChronicleService(db_path=db_path)
            bundle = c2.recent_bundle(limit=10)
            self.assertEqual(len(bundle.effective_views), 1)

    def test_recent_bundle_respects_limit(self) -> None:
        """recent_bundle limits returned views and tickets to requested count."""
        with tempfile.TemporaryDirectory() as tmpdir:
            chronicle = CampusAbChronicleService(db_path=Path(tmpdir) / "lim.db")
            for idx in range(5):
                chronicle.record_routing_view(
                    [MutexRouteDecision(str(idx), f"g{idx}", "recall", idx, "r1", "exp_a")]
                )
            bundle = chronicle.recent_bundle(limit=2)
            self.assertEqual(len(bundle.effective_views), 2)


if __name__ == "__main__":
    unittest.main()
