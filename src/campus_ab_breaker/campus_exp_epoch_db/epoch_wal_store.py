"""SQLite WAL BEGIN IMMEDIATE optimistic-lock store for campus experiment epochs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core import (
    EpochConflictError,
    InvalidTrafficSpecError,
    begin_immediate,
    compute_config_hash,
    open_wal_connection,
    utc_now_iso,
)
from .contracts import EpochPublishRequest, EpochSnapshot


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS campus_exp_epochs (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    active_version INTEGER NOT NULL,
    active_config_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campus_epoch_history (
    epoch_version INTEGER PRIMARY KEY,
    epoch_label TEXT NOT NULL,
    epoch_salt TEXT NOT NULL,
    total_buckets INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    layers_json TEXT NOT NULL,
    breaker_policy_json TEXT NOT NULL,
    halted_experiments_json TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def build_epoch_config_hash(
    epoch_salt: str,
    total_buckets: int,
    layers: dict[str, Any],
    breaker_policy: dict[str, Any],
    halted_experiments: dict[str, Any],
) -> str:
    """Compute canonical SHA-256 config_hash binding topology, policy, and breaker halts."""
    return compute_config_hash(
        {
            "epoch_salt": epoch_salt,
            "total_buckets": int(total_buckets),
            "layers": layers,
            "breaker_policy": breaker_policy,
            "halted_experiments": halted_experiments,
        }
    )


class EpochWalStore:
    """Low-level SQLite WAL store enforcing optimistic version locking via BEGIN IMMEDIATE."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = db_path
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        conn = open_wal_connection(self.db_path)
        try:
            with begin_immediate(conn):
                for stmt in SCHEMA_SQL.strip().split(";"):
                    ddl = stmt.strip()
                    if ddl:
                        conn.execute(ddl)
        finally:
            conn.close()

    def _row_to_snapshot(self, row: Any) -> EpochSnapshot:
        return EpochSnapshot(
            epoch_version=int(row["epoch_version"]),
            epoch_label=str(row["epoch_label"]),
            epoch_salt=str(row["epoch_salt"]),
            total_buckets=int(row["total_buckets"]),
            config_hash=str(row["config_hash"]),
            layers=json.loads(row["layers_json"]),
            breaker_policy=json.loads(row["breaker_policy_json"]),
            halted_experiments=json.loads(row["halted_experiments_json"]),
            actor=str(row["actor"]),
            reason=str(row["reason"]),
            created_at=str(row["created_at"]),
        )

    def get_active_snapshot(self) -> EpochSnapshot | None:
        """Fetch current active epoch snapshot, or None if database is uninitialized."""
        conn = open_wal_connection(self.db_path)
        try:
            head = conn.execute(
                "SELECT active_version FROM campus_exp_epochs WHERE singleton_id = 1"
            ).fetchone()
            if head is None:
                return None
            row = conn.execute(
                "SELECT * FROM campus_epoch_history WHERE epoch_version = ?",
                (int(head["active_version"]),),
            ).fetchone()
            return self._row_to_snapshot(row) if row is not None else None
        finally:
            conn.close()

    def get_epoch_by_version(self, epoch_version: int) -> EpochSnapshot | None:
        """Fetch a historical epoch snapshot by version number."""
        conn = open_wal_connection(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM campus_epoch_history WHERE epoch_version = ?",
                (int(epoch_version),),
            ).fetchone()
            return self._row_to_snapshot(row) if row is not None else None
        finally:
            conn.close()

    def publish_epoch_locked(
        self,
        request: EpochPublishRequest,
    ) -> tuple[EpochSnapshot | None, EpochSnapshot]:
        """Atomically advance epoch version using BEGIN IMMEDIATE optimistic lock."""
        if request.total_buckets <= 0:
            raise InvalidTrafficSpecError(
                "total_buckets must be positive",
                {"total_buckets": request.total_buckets},
            )
        if not request.epoch_salt.strip():
            raise InvalidTrafficSpecError("epoch_salt must not be empty")

        now_iso = utc_now_iso()
        new_hash = build_epoch_config_hash(
            epoch_salt=request.epoch_salt,
            total_buckets=request.total_buckets,
            layers=request.layers,
            breaker_policy=request.breaker_policy,
            halted_experiments=request.halted_experiments,
        )

        conn = open_wal_connection(self.db_path)
        try:
            with begin_immediate(conn):
                head = conn.execute(
                    "SELECT active_version, active_config_hash FROM campus_exp_epochs WHERE singleton_id = 1"
                ).fetchone()
                prev_snapshot: EpochSnapshot | None = None
                if head is None:
                    if request.expected_version != 0:
                        raise EpochConflictError(
                            "expected_version must be 0 when initializing empty epoch store",
                            {"expected_version": request.expected_version, "current_version": 0},
                        )
                    next_version = 1
                else:
                    current_version = int(head["active_version"])
                    if request.expected_version != current_version:
                        raise EpochConflictError(
                            "stale expected_version rejected by BEGIN IMMEDIATE optimistic lock",
                            {
                                "expected_version": request.expected_version,
                                "current_version": current_version,
                                "current_config_hash": str(head["active_config_hash"]),
                            },
                        )
                    prev_row = conn.execute(
                        "SELECT * FROM campus_epoch_history WHERE epoch_version = ?",
                        (current_version,),
                    ).fetchone()
                    if prev_row is not None:
                        prev_snapshot = self._row_to_snapshot(prev_row)
                    max_row = conn.execute(
                        "SELECT COALESCE(MAX(epoch_version), 0) AS max_v FROM campus_epoch_history"
                    ).fetchone()
                    next_version = int(max_row["max_v"]) + 1

                conn.execute(
                    """
                    INSERT INTO campus_epoch_history (
                        epoch_version, epoch_label, epoch_salt, total_buckets,
                        config_hash, layers_json, breaker_policy_json,
                        halted_experiments_json, actor, reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        next_version,
                        request.epoch_label,
                        request.epoch_salt,
                        int(request.total_buckets),
                        new_hash,
                        json.dumps(request.layers, sort_keys=True, ensure_ascii=False),
                        json.dumps(request.breaker_policy, sort_keys=True, ensure_ascii=False),
                        json.dumps(request.halted_experiments, sort_keys=True, ensure_ascii=False),
                        request.actor,
                        request.reason,
                        now_iso,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO campus_exp_epochs (singleton_id, active_version, active_config_hash, updated_at)
                    VALUES (1, ?, ?, ?)
                    ON CONFLICT(singleton_id) DO UPDATE SET
                        active_version = excluded.active_version,
                        active_config_hash = excluded.active_config_hash,
                        updated_at = excluded.updated_at
                    """,
                    (next_version, new_hash, now_iso),
                )
                created_row = conn.execute(
                    "SELECT * FROM campus_epoch_history WHERE epoch_version = ?",
                    (next_version,),
                ).fetchone()
                return prev_snapshot, self._row_to_snapshot(created_row)
        finally:
            conn.close()

    def list_history(self, limit: int = 20) -> list[EpochSnapshot]:
        """List recent epoch snapshots in descending version order."""
        conn = open_wal_connection(self.db_path)
        try:
            rows = conn.execute(
                "SELECT * FROM campus_epoch_history ORDER BY epoch_version DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [self._row_to_snapshot(r) for r in rows]
        finally:
            conn.close()
