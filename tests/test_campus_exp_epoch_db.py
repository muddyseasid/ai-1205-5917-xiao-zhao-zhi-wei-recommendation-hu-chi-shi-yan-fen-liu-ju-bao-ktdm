"""Unit tests for campus_exp_epoch_db (independent of HTTP server)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from campus_ab_breaker.campus_exp_epoch_db import (
    CampusExpEpochDbService,
    EpochPublishRequest,
    EpochSnapshot,
)
from campus_ab_breaker.core import (
    EpochConflictError,
    InvalidTrafficSpecError,
    open_wal_connection,
)


class TestCampusExpEpochDb(unittest.TestCase):
    """SQLite WAL optimistic locking, rollback, breaker halts, and config_hash broadcast tests."""

    def test_begin_immediate_optimistic_lock_rejects_stale(self) -> None:
        """Stale expected_version commits are rejected with EpochConflictError without overwriting newer state."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "epochs.db"
            db = CampusExpEpochDbService(db_path=db_path)

            t1 = db.publish_epoch(
                EpochPublishRequest(
                    expected_version=0,
                    epoch_label="wave_1",
                    epoch_salt="salt_1",
                    total_buckets=1000,
                    layers={"recall_layer": {"salt": "s1", "slots": []}},
                )
            )
            self.assertEqual(t1.new_version, 1)

            t2 = db.publish_epoch(
                EpochPublishRequest(
                    expected_version=1,
                    epoch_label="wave_2",
                    epoch_salt="salt_2",
                    total_buckets=1000,
                    layers={"recall_layer": {"salt": "s2", "slots": []}},
                )
            )
            self.assertEqual(t2.new_version, 2)

            # Stale writer still holding expected_version=1 must fail
            with self.assertRaises(EpochConflictError):
                db.publish_epoch(
                    EpochPublishRequest(
                        expected_version=1,
                        epoch_label="stale_overwrite",
                        epoch_salt="salt_stale",
                        total_buckets=1000,
                        layers={"recall_layer": {"salt": "stale", "slots": []}},
                    )
                )

            current = db.current_epoch()
            assert current is not None
            self.assertEqual(current.epoch_version, 2)
            self.assertEqual(current.epoch_label, "wave_2")

    def test_epoch_publish_and_rollback_broadcast_config_hash(self) -> None:
        """Publish, breaker halt, and rollback broadcast updated config_hash to all listeners."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = CampusExpEpochDbService(db_path=Path(tmpdir) / "broadcast.db")
            received_a: list[tuple[int, str]] = []
            received_b: list[tuple[int, str]] = []
            db.register_listener(lambda snap: received_a.append((snap.epoch_version, snap.config_hash)))
            db.register_listener(lambda snap: received_b.append((snap.epoch_version, snap.config_hash)))

            r1 = db.publish_epoch(
                EpochPublishRequest(
                    expected_version=0,
                    epoch_label="v1",
                    epoch_salt="s1",
                    total_buckets=1000,
                    layers={"recall_layer": {"salt": "s1", "slots": []}},
                )
            )
            r2 = db.publish_epoch(
                EpochPublishRequest(
                    expected_version=1,
                    epoch_label="v2",
                    epoch_salt="s2",
                    total_buckets=1000,
                    layers={"recall_layer": {"salt": "s2", "slots": []}},
                )
            )
            r3 = db.rollback_to_version(target_version=1, expected_version=2)

            self.assertEqual(r1.subscribers_notified, 2)
            self.assertNotEqual(r1.new_config_hash, r2.new_config_hash)
            self.assertEqual(r3.new_version, 3)
            self.assertEqual(r3.action, "ROLLBACK_EPOCH")
            self.assertEqual(r3.new_config_hash, r1.new_config_hash)
            self.assertEqual(len(received_a), 3)
            self.assertEqual(received_a, received_b)

    def test_wal_journal_mode_enabled(self) -> None:
        """SQLite WAL journal mode is active on epoch database."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "wal_check.db"
            CampusExpEpochDbService(db_path=db_path)
            conn = open_wal_connection(db_path)
            try:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(mode).lower(), "wal")
            finally:
                conn.close()

    def test_apply_breaker_halt_advances_epoch_and_updates_hash(self) -> None:
        """Applying a breaker halt increments version, persists halt marker, and changes config_hash."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = CampusExpEpochDbService(db_path=Path(tmpdir) / "halt.db")
            r1 = db.publish_epoch(
                EpochPublishRequest(
                    expected_version=0,
                    epoch_label="base",
                    epoch_salt="s1",
                    total_buckets=1000,
                    layers={},
                )
            )
            r2 = db.apply_breaker_halt(
                experiment_id="exp_cold_boost_v2",
                state="OPEN",
                action="ROUTE_TO_SHIELD_FALLBACK",
                ticket_id="tkt_123",
            )
            self.assertEqual(r2.new_version, 2)
            self.assertNotEqual(r1.new_config_hash, r2.new_config_hash)
            self.assertIn("exp_cold_boost_v2", r2.snapshot.halted_experiments)

    def test_empty_db_rejects_nonzero_expected_version(self) -> None:
        """First publish with expected_version != 0 raises EpochConflictError."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = CampusExpEpochDbService(db_path=Path(tmpdir) / "empty.db")
            with self.assertRaises(EpochConflictError):
                db.publish_epoch(
                    EpochPublishRequest(
                        expected_version=1,
                        epoch_label="bad_init",
                        epoch_salt="s1",
                        total_buckets=1000,
                        layers={},
                    )
                )

    def test_rollback_missing_version_raises(self) -> None:
        """Rolling back to an unknown version raises InvalidTrafficSpecError."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = CampusExpEpochDbService(db_path=Path(tmpdir) / "rb.db")
            db.publish_epoch(
                EpochPublishRequest(0, "init", "s1", 1000, {})
            )
            with self.assertRaises(InvalidTrafficSpecError):
                db.rollback_to_version(target_version=99, expected_version=1)

    def test_history_lists_descending_versions(self) -> None:
        """Epoch history returns snapshots ordered from newest to oldest."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db = CampusExpEpochDbService(db_path=Path(tmpdir) / "hist.db")
            db.publish_epoch(EpochPublishRequest(0, "v1", "s1", 1000, {}))
            db.publish_epoch(EpochPublishRequest(1, "v2", "s2", 1000, {}))
            db.publish_epoch(EpochPublishRequest(2, "v3", "s3", 1000, {}))
            history = db.list_epoch_history(limit=10)
            self.assertEqual([h.epoch_version for h in history], [3, 2, 1])


if __name__ == "__main__":
    unittest.main()
