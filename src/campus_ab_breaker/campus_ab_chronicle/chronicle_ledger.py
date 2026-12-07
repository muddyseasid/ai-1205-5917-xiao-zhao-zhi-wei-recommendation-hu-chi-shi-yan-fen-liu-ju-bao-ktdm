"""SQLite WAL ledger and atomic JSON exporter for mutex views and breaker stop-loss tickets."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core import (
    atomic_write_json,
    begin_immediate,
    open_wal_connection,
    utc_now_iso,
)
from .contracts import (
    ChronicleRecordBundle,
    EffectiveMutexView,
    PersistedBreakerTicketRecord,
)


CHRONICLE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS campus_effective_views (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    view_id TEXT NOT NULL,
    epoch_version INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    total_requests INTEGER NOT NULL,
    routed_count INTEGER NOT NULL,
    preempted_count INTEGER NOT NULL,
    rejected_count INTEGER NOT NULL,
    experiment_counts_json TEXT NOT NULL,
    decisions_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campus_breaker_tickets (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL,
    experiment_id TEXT NOT NULL,
    previous_state TEXT NOT NULL,
    new_state TEXT NOT NULL,
    stop_loss_action TEXT NOT NULL,
    report_rate REAL NOT NULL,
    posterior_risk_score REAL NOT NULL,
    dominant_category TEXT NOT NULL,
    epoch_version INTEGER NOT NULL,
    config_hash TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    issued_at TEXT NOT NULL
);
"""


class ChronicleLedgerStore:
    """SQLite WAL store persisting effective mutex routing views and breaker stop-loss tickets."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = db_path
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        conn = open_wal_connection(self.db_path)
        try:
            with begin_immediate(conn):
                for stmt in CHRONICLE_SCHEMA_SQL.strip().split(";"):
                    ddl = stmt.strip()
                    if ddl:
                        conn.execute(ddl)
        finally:
            conn.close()

    def insert_effective_view(self, view: EffectiveMutexView) -> None:
        """Persist an EffectiveMutexView inside a BEGIN IMMEDIATE transaction."""
        conn = open_wal_connection(self.db_path)
        try:
            with begin_immediate(conn):
                conn.execute(
                    """
                    INSERT INTO campus_effective_views (
                        view_id, epoch_version, config_hash, total_requests,
                        routed_count, preempted_count, rejected_count,
                        experiment_counts_json, decisions_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        view.view_id,
                        view.epoch_version,
                        view.config_hash,
                        view.total_requests,
                        view.routed_count,
                        view.preempted_count,
                        view.rejected_count,
                        json.dumps(view.experiment_counts, sort_keys=True, ensure_ascii=False),
                        json.dumps(view.decisions, sort_keys=True, ensure_ascii=False),
                        view.created_at,
                    ),
                )
        finally:
            conn.close()

    def insert_breaker_ticket(self, ticket: PersistedBreakerTicketRecord) -> None:
        """Persist a stop-loss breaker ticket inside a BEGIN IMMEDIATE transaction."""
        conn = open_wal_connection(self.db_path)
        try:
            with begin_immediate(conn):
                conn.execute(
                    """
                    INSERT INTO campus_breaker_tickets (
                        ticket_id, experiment_id, previous_state, new_state,
                        stop_loss_action, report_rate, posterior_risk_score,
                        dominant_category, epoch_version, config_hash,
                        reason_code, issued_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ticket.ticket_id,
                        ticket.experiment_id,
                        ticket.previous_state,
                        ticket.new_state,
                        ticket.stop_loss_action,
                        float(ticket.report_rate),
                        float(ticket.posterior_risk_score),
                        ticket.dominant_category,
                        ticket.epoch_version,
                        ticket.config_hash,
                        ticket.reason_code,
                        ticket.issued_at,
                    ),
                )
        finally:
            conn.close()

    def fetch_recent(
        self,
        active_epoch_version: int,
        active_config_hash: str,
        limit: int = 20,
    ) -> ChronicleRecordBundle:
        """Query recent effective views and breaker tickets in reverse chronological order."""
        safe_limit = max(1, int(limit))
        conn = open_wal_connection(self.db_path)
        try:
            view_rows = conn.execute(
                "SELECT * FROM campus_effective_views ORDER BY seq_id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
            ticket_rows = conn.execute(
                "SELECT * FROM campus_breaker_tickets ORDER BY seq_id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
        finally:
            conn.close()

        views = [
            EffectiveMutexView(
                view_id=str(row["view_id"]),
                epoch_version=int(row["epoch_version"]),
                config_hash=str(row["config_hash"]),
                total_requests=int(row["total_requests"]),
                routed_count=int(row["routed_count"]),
                preempted_count=int(row["preempted_count"]),
                rejected_count=int(row["rejected_count"]),
                experiment_counts=json.loads(row["experiment_counts_json"]),
                decisions=json.loads(row["decisions_json"]),
                created_at=str(row["created_at"]),
            )
            for row in view_rows
        ]
        tickets = [
            PersistedBreakerTicketRecord(
                ticket_id=str(row["ticket_id"]),
                experiment_id=str(row["experiment_id"]),
                previous_state=str(row["previous_state"]),
                new_state=str(row["new_state"]),
                stop_loss_action=str(row["stop_loss_action"]),
                report_rate=float(row["report_rate"]),
                posterior_risk_score=float(row["posterior_risk_score"]),
                dominant_category=str(row["dominant_category"]),
                epoch_version=int(row["epoch_version"]),
                config_hash=str(row["config_hash"]),
                reason_code=str(row["reason_code"]),
                issued_at=str(row["issued_at"]),
            )
            for row in ticket_rows
        ]
        return ChronicleRecordBundle(
            active_epoch_version=active_epoch_version,
            active_config_hash=active_config_hash,
            effective_views=views,
            breaker_tickets=tickets,
        )

    def export_bundle_atomically(
        self,
        target_path: str | Path,
        bundle: ChronicleRecordBundle,
        extra_audits: dict[str, Any] | None = None,
    ) -> Path:
        """Write complete chronicle and audit snapshot atomically via tempfile + os.replace."""
        payload = bundle.to_dict()
        payload["exported_at"] = utc_now_iso()
        if extra_audits:
            payload["audits"] = extra_audits
        return atomic_write_json(target_path, payload)
