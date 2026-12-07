"""Public facade for epoch-quota-aware exposure ledger drift review.

The facade stays inside the module DAG: it imports the drift monitor only through
its public ``ExposureDriftMonitorService`` and never reaches into sibling
algorithm internals. It also resolves effective per-epoch quotas from
``EpochSnapshot`` topology (the same slot weights the arbiter compiles from).
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from ..campus_exp_epoch_db.contracts import EpochSnapshot
from ..exposure_drift_monitor import ExposureDriftMonitorService
from .contracts import (
    EpochExpectedQuota,
    ExposureDriftReview,
    LedgerExposureRow,
)
from .ledger_audit_engine import review_ledger


class ExposureLedgerAuditService:
    """Reviews actual ledger exposures against per-generation effective quotas."""

    def __init__(
        self,
        min_samples_per_side: int = 30,
        srm_chi2_threshold: float = 6.635,
        critical_chi2_threshold: float = 15.0,
        z_threshold: float = 2.576,
        metric_min_samples: int = 30,
        variance_epsilon: float = 1e-12,
    ) -> None:
        self.min_samples_per_side = int(min_samples_per_side)
        self.srm_chi2_threshold = float(srm_chi2_threshold)
        self.critical_chi2_threshold = float(critical_chi2_threshold)
        self.z_threshold = float(z_threshold)
        self.drift_monitor = ExposureDriftMonitorService(
            z_threshold=z_threshold,
            min_samples=metric_min_samples,
            variance_epsilon=variance_epsilon,
            srm_chi2_threshold=srm_chi2_threshold,
        )

    def _metric_evaluator(
        self,
        experiment_id: str,
        control_id: str,
        treatment_values: list[float],
        control_values: list[float],
        expected_treatment_share: float,
    ) -> Any:
        return self.drift_monitor.compare_exposure_streams(
            experiment_id=experiment_id,
            control_id=control_id,
            treatment_values=treatment_values,
            control_values=control_values,
            expected_treatment_share=expected_treatment_share,
        )

    @staticmethod
    def quotas_from_epoch_snapshot(
        snapshot: EpochSnapshot,
        experiment_id: str,
        control_id: str,
    ) -> EpochExpectedQuota | None:
        """Resolve the effective in-domain quota of an experiment pair from one epoch.

        Slot ``weight_share`` values are the published effective quota of the
        generation; the expected SRM share normalizes them over the two compared
        slots so unrelated layer traffic cannot distort the denominator.
        """
        for layer_cfg in snapshot.layers.values():
            slots = layer_cfg.get("slots", [])
            t_weight: float | None = None
            c_weight: float | None = None
            for slot in slots:
                slot_exp = str(slot.get("experiment_id", ""))
                weight = float(slot.get("weight_share", 0.0))
                if slot_exp == experiment_id:
                    t_weight = weight
                elif slot_exp == control_id:
                    c_weight = weight
            if t_weight is not None and c_weight is not None:
                return EpochExpectedQuota(
                    epoch_version=snapshot.epoch_version,
                    experiment_id=experiment_id,
                    control_id=control_id,
                    treatment_weight=t_weight,
                    control_weight=c_weight,
                    config_hash=snapshot.config_hash,
                )
        return None

    def resolve_quotas_from_history(
        self,
        history: Sequence[EpochSnapshot],
        rows: Sequence[LedgerExposureRow],
    ) -> list[EpochExpectedQuota]:
        """Build per-(pair, epoch) quota records from epoch history for all touched pairs."""
        pairs = {(r.experiment_id, r.control_id) for r in rows}
        quotas: list[EpochExpectedQuota] = []
        for snapshot in history:
            for experiment_id, control_id in sorted(pairs):
                quota = self.quotas_from_epoch_snapshot(snapshot, experiment_id, control_id)
                if quota is not None:
                    quotas.append(quota)
        return quotas

    def review(
        self,
        rows: Sequence[LedgerExposureRow],
        quotas: Sequence[EpochExpectedQuota],
    ) -> ExposureDriftReview:
        """Run the full ledger review, including fallback attribution and metric Z-test."""
        normalized = [
            row if isinstance(row, LedgerExposureRow) else LedgerExposureRow.from_dict(row)
            for row in rows
        ]
        normalized_quotas = [
            quota if isinstance(quota, EpochExpectedQuota) else EpochExpectedQuota.from_dict(quota)
            for quota in quotas
        ]
        return review_ledger(
            rows=normalized,
            quotas=normalized_quotas,
            min_samples_per_side=self.min_samples_per_side,
            srm_chi2_threshold=self.srm_chi2_threshold,
            critical_chi2_threshold=self.critical_chi2_threshold,
            z_threshold=self.z_threshold,
            metric_evaluator=self._metric_evaluator,
        )

    def review_payload(
        self,
        payload: Mapping[str, Any],
        epoch_history: Sequence[EpochSnapshot] = (),
        explicit_quotas: Iterable[Mapping[str, Any]] = (),
    ) -> ExposureDriftReview:
        """Convenience entry point for raw JSON payloads (ledger rows + optional quotas)."""
        rows = [LedgerExposureRow.from_dict(item) for item in payload.get("exposure_rows", [])]
        quotas = [EpochExpectedQuota.from_dict(item) for item in explicit_quotas]
        quotas.extend(self.resolve_quotas_from_history(list(epoch_history), rows))
        return self.review(rows=rows, quotas=quotas)
