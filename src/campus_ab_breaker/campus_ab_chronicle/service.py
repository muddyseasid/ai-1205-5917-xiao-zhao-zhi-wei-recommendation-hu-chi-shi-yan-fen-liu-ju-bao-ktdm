"""Public facade for persistent mutex effective-view and breaker stop-loss chronicle."""

from __future__ import annotations

from collections import Counter
import hashlib
from pathlib import Path
from typing import Any, Sequence

from ..campus_exp_epoch_db.contracts import EpochSnapshot
from ..core import utc_now_iso
from ..exposure_drift_monitor.contracts import DriftMonitorReport
from ..mutex_slot_arbiter.contracts import MutexRouteDecision
from ..quota_remainder_guard.contracts import QuotaAllocationPlan
from ..report_rate_circuit.contracts import BreakerTripTicket
from .chronicle_ledger import ChronicleLedgerStore
from .contracts import (
    ChronicleRecordBundle,
    EffectiveMutexView,
    PersistedBreakerTicketRecord,
)


class CampusAbChronicleService:
    """Records mutex effective views, stop-loss breaker tickets, and atomic JSON snapshots."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.store = ChronicleLedgerStore(db_path=db_path)
        self._active_epoch_version: int = 0
        self._active_config_hash: str = ""

    @property
    def active_epoch_version(self) -> int:
        return self._active_epoch_version

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    def sync_from_epoch(self, snapshot: EpochSnapshot) -> None:
        """Synchronize chronicle active epoch version and config_hash with epoch store."""
        self._active_epoch_version = snapshot.epoch_version
        self._active_config_hash = snapshot.config_hash

    def record_routing_view(
        self,
        decisions: Sequence[MutexRouteDecision],
        epoch_version: int | None = None,
        config_hash: str | None = None,
    ) -> EffectiveMutexView:
        """Aggregate and persist a zero-contamination mutex effective routing view."""
        ver = self._active_epoch_version if epoch_version is None else epoch_version
        cfg_hash = self._active_config_hash if config_hash is None else config_hash
        routed = sum(1 for d in decisions if d.status == "ROUTED")
        preempted = sum(1 for d in decisions if d.status == "PREEMPTED")
        rejected = sum(1 for d in decisions if d.status == "REJECTED")
        exp_counts = dict(sorted(Counter(d.selected_experiment_id for d in decisions).items()))
        created = utc_now_iso()
        digest_src = f"{ver}|{cfg_hash}|{len(decisions)}|{created}".encode("utf-8")
        view_id = f"view_{hashlib.sha256(digest_src).hexdigest()[:12]}"

        view = EffectiveMutexView(
            view_id=view_id,
            epoch_version=ver,
            config_hash=cfg_hash,
            total_requests=len(decisions),
            routed_count=routed,
            preempted_count=preempted,
            rejected_count=rejected,
            experiment_counts=exp_counts,
            decisions=[d.to_dict() for d in decisions],
            created_at=created,
        )
        self.store.insert_effective_view(view)
        return view

    def record_breaker_ticket(self, ticket: BreakerTripTicket) -> PersistedBreakerTicketRecord:
        """Persist a stop-loss breaker ticket issued by report_rate_circuit."""
        record = PersistedBreakerTicketRecord(
            ticket_id=ticket.ticket_id,
            experiment_id=ticket.experiment_id,
            previous_state=ticket.previous_state,
            new_state=ticket.new_state,
            stop_loss_action=ticket.stop_loss_action,
            report_rate=ticket.report_rate,
            posterior_risk_score=ticket.posterior_risk_score,
            dominant_category=ticket.dominant_category,
            epoch_version=ticket.epoch_version,
            config_hash=ticket.config_hash,
            reason_code=ticket.reason_code,
            issued_at=ticket.issued_at,
        )
        self.store.insert_breaker_ticket(record)
        return record

    def recent_bundle(self, limit: int = 20) -> ChronicleRecordBundle:
        """Fetch recent effective views and breaker tickets bound to active epoch metadata."""
        return self.store.fetch_recent(
            active_epoch_version=self._active_epoch_version,
            active_config_hash=self._active_config_hash,
            limit=limit,
        )

    def export_snapshot(
        self,
        output_path: str | Path,
        limit: int = 20,
        drift_reports: Sequence[DriftMonitorReport] | None = None,
        quota_plans: Sequence[QuotaAllocationPlan] | None = None,
    ) -> Path:
        """Atomically export recent chronicle records and optional drift/quota audit summaries."""
        bundle = self.recent_bundle(limit=limit)
        audits: dict[str, Any] = {}
        if drift_reports:
            audits["drift_reports"] = [r.to_dict() for r in drift_reports]
        if quota_plans:
            audits["quota_plans"] = [p.to_dict() for p in quota_plans]
        return self.store.export_bundle_atomically(
            target_path=output_path,
            bundle=bundle,
            extra_audits=audits or None,
        )
