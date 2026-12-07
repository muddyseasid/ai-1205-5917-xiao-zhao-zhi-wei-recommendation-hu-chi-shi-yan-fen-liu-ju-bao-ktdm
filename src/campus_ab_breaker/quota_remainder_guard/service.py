"""Public facade for conserved largest-remainder slot quota partitioning."""

from __future__ import annotations

from decimal import Decimal
from typing import Iterable, Mapping

from ..core import InvalidTrafficSpecError
from .contracts import QuotaAllocationPlan, SlotWeightSpec
from .slot_quota_guard import allocate_largest_remainder, verify_plan_conservation


class QuotaRemainderGuardService:
    """Service that partitions mutex layer buckets with exact sum conservation."""

    def __init__(self, default_total_buckets: int = 1000) -> None:
        if default_total_buckets <= 0:
            raise InvalidTrafficSpecError(
                "default_total_buckets must be positive",
                {"default_total_buckets": default_total_buckets},
            )
        self.default_total_buckets = int(default_total_buckets)

    def allocate_slots(
        self,
        layer_id: str,
        specs: Iterable[SlotWeightSpec],
        total_buckets: int | None = None,
    ) -> QuotaAllocationPlan:
        """Allocate integer bucket intervals for explicit SlotWeightSpec entries."""
        budget = self.default_total_buckets if total_buckets is None else int(total_buckets)
        spec_list = list(specs)
        return allocate_largest_remainder(
            layer_id=layer_id,
            specs=spec_list,
            total_buckets=budget,
        )

    def allocate_from_weights(
        self,
        layer_id: str,
        weights_by_experiment: Mapping[str, str | float | int | Decimal],
        total_buckets: int | None = None,
    ) -> QuotaAllocationPlan:
        """Build SlotWeightSpec entries from experiment->weight map and partition buckets."""
        specs = [
            SlotWeightSpec(
                slot_id=f"slot_{exp_id}",
                experiment_id=exp_id,
                weight=Decimal(str(weight)),
            )
            for exp_id, weight in weights_by_experiment.items()
        ]
        return self.allocate_slots(layer_id=layer_id, specs=specs, total_buckets=total_buckets)

    def allocate_multi_layer(
        self,
        layer_weights: Mapping[str, Mapping[str, str | float | int | Decimal]],
        total_buckets: int | None = None,
    ) -> dict[str, QuotaAllocationPlan]:
        """Partition buckets independently across multiple mutex layers."""
        plans: dict[str, QuotaAllocationPlan] = {}
        for layer_id, weights in layer_weights.items():
            plans[layer_id] = self.allocate_from_weights(
                layer_id=layer_id,
                weights_by_experiment=weights,
                total_buckets=total_buckets,
            )
        return plans

    def audit_plan(self, plan: QuotaAllocationPlan) -> tuple[bool, str]:
        """Audit an existing QuotaAllocationPlan for strict half-open conservation."""
        return verify_plan_conservation(plan)
