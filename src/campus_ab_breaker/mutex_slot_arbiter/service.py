"""Public facade for mutex slot arbitration synchronized with experiment epoch config_hash."""

from __future__ import annotations

from typing import Iterable, Sequence

from ..campus_exp_epoch_db.contracts import EpochSnapshot
from ..core import StaleConfigHashError
from ..grad_bucket_assigner.contracts import GradSessionRequest
from ..grad_bucket_assigner.service import GradBucketAssignerService
from .contracts import (
    MutexConflictRecord,
    MutexLayerTable,
    MutexRouteDecision,
    MutexSlotRule,
)
from .slot_arbiter import compile_mutex_layer_table, select_rule_for_bucket


class MutexSlotArbiterService:
    """Arbitrates graduate session requests across mutex layers bound to active epoch hash."""

    def __init__(
        self,
        fallback_experiment_id: str = "exp_campus_control_baseline",
    ) -> None:
        self.fallback_experiment_id = fallback_experiment_id
        self._epoch_version: int = 0
        self._config_hash: str = ""
        self._total_buckets: int = 1000
        self._epoch_salt: str = "campus_2026_spring_v1"
        self._halted_experiments: dict[str, dict[str, str]] = {}
        self._tables_by_layer: dict[str, MutexLayerTable] = {}

    @property
    def active_epoch_version(self) -> int:
        return self._epoch_version

    @property
    def active_config_hash(self) -> str:
        return self._config_hash

    def sync_from_epoch(self, snapshot: EpochSnapshot) -> None:
        """Invalidate cached slot tables and recompile from active EpochSnapshot."""
        if snapshot.config_hash == self._config_hash and snapshot.epoch_version == self._epoch_version:
            return
        recompiled: dict[str, MutexLayerTable] = {}
        for layer_id, layer_cfg in snapshot.layers.items():
            layer_salt = str(layer_cfg.get("salt") or snapshot.epoch_salt)
            raw_slots = layer_cfg.get("slots", [])
            rules = [
                MutexSlotRule.from_dict(slot, default_layer=layer_id)
                for slot in raw_slots
            ]
            recompiled[layer_id] = compile_mutex_layer_table(
                layer_id=layer_id,
                salt=layer_salt,
                total_buckets=snapshot.total_buckets,
                rules=rules,
                epoch_version=snapshot.epoch_version,
                config_hash=snapshot.config_hash,
            )
        self._epoch_version = snapshot.epoch_version
        self._config_hash = snapshot.config_hash
        self._total_buckets = snapshot.total_buckets
        self._epoch_salt = snapshot.epoch_salt
        self._halted_experiments = dict(snapshot.halted_experiments)
        self._tables_by_layer = recompiled

    def load_ad_hoc_rules(
        self,
        layer_id: str,
        rules: Sequence[MutexSlotRule],
        total_buckets: int = 1000,
        salt: str = "ad_hoc_salt",
        config_hash: str = "ad_hoc_hash",
    ) -> MutexLayerTable:
        """Compile standalone slot rules for unit evaluation without epoch DB."""
        table = compile_mutex_layer_table(
            layer_id=layer_id,
            salt=salt,
            total_buckets=total_buckets,
            rules=rules,
            epoch_version=max(1, self._epoch_version),
            config_hash=config_hash,
        )
        self._total_buckets = total_buckets
        self._config_hash = config_hash
        self._tables_by_layer[layer_id] = table
        return table

    def list_conflicts(self, layer_id: str | None = None) -> list[MutexConflictRecord]:
        """Return detected overlap conflict records for one or all compiled layers."""
        if layer_id is not None:
            table = self._tables_by_layer.get(layer_id)
            return list(table.conflicts) if table else []
        records: list[MutexConflictRecord] = []
        for lid in sorted(self._tables_by_layer.keys()):
            records.extend(self._tables_by_layer[lid].conflicts)
        return records

    def verify_config_hash(self, expected_config_hash: str | None) -> None:
        """Reject requests carrying an outdated config_hash."""
        if expected_config_hash and expected_config_hash != self._config_hash:
            raise StaleConfigHashError(
                "client config_hash does not match active mutex arbiter hash",
                {
                    "expected_config_hash": expected_config_hash,
                    "active_config_hash": self._config_hash,
                    "active_epoch_version": self._epoch_version,
                },
            )

    def route_request(
        self,
        request: GradSessionRequest,
        expected_config_hash: str | None = None,
    ) -> MutexRouteDecision:
        """Assign bucket and arbitrate winning mutex slot for a graduate session."""
        self.verify_config_hash(expected_config_hash)
        table = self._tables_by_layer.get(request.layer_id)
        if table is None:
            return MutexRouteDecision(
                request_id=request.request_id,
                grad_uid=request.grad_uid,
                layer_id=request.layer_id,
                bucket_id=None,
                selected_rule_id="fallback_unknown_layer",
                selected_experiment_id=self.fallback_experiment_id,
                suppressed_rule_ids=[],
                breaker_preempted=False,
                epoch_version=self._epoch_version,
                config_hash=self._config_hash,
                status="FALLBACK",
                reason_code="UNKNOWN_EXPERIMENT_LAYER",
            )

        assigner = GradBucketAssignerService(
            total_buckets=table.total_buckets,
            epoch_salt=table.salt,
            allowed_layers=self._tables_by_layer.keys(),
        )
        bucket_res = assigner.assign_single(request)
        if bucket_res.bucket_id is None:
            return MutexRouteDecision(
                request_id=request.request_id,
                grad_uid=bucket_res.normalized_grad_uid,
                layer_id=request.layer_id,
                bucket_id=None,
                selected_rule_id="fallback_rejected_request",
                selected_experiment_id=self.fallback_experiment_id,
                suppressed_rule_ids=[],
                breaker_preempted=False,
                epoch_version=self._epoch_version,
                config_hash=self._config_hash,
                status="REJECTED",
                reason_code=bucket_res.reason_code,
            )

        winner, suppressed, preempted, reason = select_rule_for_bucket(
            table=table,
            bucket_id=bucket_res.bucket_id,
            degree_level=bucket_res.degree_level,
            halted_experiments=self._halted_experiments,
            fallback_experiment_id=self.fallback_experiment_id,
        )
        if winner is None:
            return MutexRouteDecision(
                request_id=request.request_id,
                grad_uid=bucket_res.normalized_grad_uid,
                layer_id=request.layer_id,
                bucket_id=bucket_res.bucket_id,
                selected_rule_id="fallback_unallocated",
                selected_experiment_id=self.fallback_experiment_id,
                suppressed_rule_ids=suppressed,
                breaker_preempted=False,
                epoch_version=self._epoch_version,
                config_hash=self._config_hash,
                status="FALLBACK",
                reason_code=reason,
            )
        return MutexRouteDecision(
            request_id=request.request_id,
            grad_uid=bucket_res.normalized_grad_uid,
            layer_id=request.layer_id,
            bucket_id=bucket_res.bucket_id,
            selected_rule_id=winner.rule_id,
            selected_experiment_id=winner.experiment_id,
            suppressed_rule_ids=suppressed,
            breaker_preempted=preempted,
            epoch_version=self._epoch_version,
            config_hash=self._config_hash,
            status="PREEMPTED" if preempted else "ROUTED",
            reason_code=reason,
        )

    def route_batch(
        self,
        requests: Iterable[GradSessionRequest],
        expected_config_hash: str | None = None,
    ) -> list[MutexRouteDecision]:
        """Route a batch of graduate requests using the exact single-request arbiter."""
        self.verify_config_hash(expected_config_hash)
        return [self.route_request(req) for req in requests]
