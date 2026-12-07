"""Hamilton largest-remainder algorithm with Decimal arithmetic and strict sum conservation."""

from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
from typing import Sequence

from ..core import InvalidTrafficSpecError
from .contracts import AllocatedSlotRange, QuotaAllocationPlan, SlotWeightSpec


def validate_slot_specs(specs: Sequence[SlotWeightSpec], total_buckets: int) -> None:
    """Validate weights, slot uniqueness, and positive total bucket budget."""
    if total_buckets <= 0:
        raise InvalidTrafficSpecError(
            "total_buckets must be positive",
            {"total_buckets": total_buckets},
        )
    if not specs:
        raise InvalidTrafficSpecError("at least one slot specification is required")
    seen_ids: set[str] = set()
    total_weight = Decimal("0")
    for spec in specs:
        if not spec.slot_id.strip():
            raise InvalidTrafficSpecError("slot_id must not be empty")
        if spec.slot_id in seen_ids:
            raise InvalidTrafficSpecError(
                "duplicate slot_id in quota allocation request",
                {"slot_id": spec.slot_id},
            )
        seen_ids.add(spec.slot_id)
        if spec.weight.is_nan() or spec.weight.is_infinite() or spec.weight < Decimal("0"):
            raise InvalidTrafficSpecError(
                "slot weight must be a finite non-negative Decimal",
                {"slot_id": spec.slot_id, "weight": str(spec.weight)},
            )
        total_weight += spec.weight
    if total_weight <= Decimal("0"):
        raise InvalidTrafficSpecError(
            "sum of slot weights must be strictly positive",
            {"total_weight": str(total_weight)},
        )


def allocate_largest_remainder(
    layer_id: str,
    specs: Sequence[SlotWeightSpec],
    total_buckets: int,
) -> QuotaAllocationPlan:
    """Partition total_buckets across slots via Hamilton largest-remainder method."""
    validate_slot_specs(specs, total_buckets)
    ordered_specs = sorted(specs, key=lambda item: item.slot_id)
    total_weight = sum((item.weight for item in ordered_specs), Decimal("0"))
    bucket_decimal = Decimal(total_buckets)

    exact_quotas: list[tuple[SlotWeightSpec, Decimal, Decimal, int, Decimal]] = []
    floor_sum = 0
    for item in ordered_specs:
        share = item.weight / total_weight
        exact = (item.weight * bucket_decimal) / total_weight
        floored = int(exact.to_integral_value(rounding=ROUND_DOWN))
        remainder = exact - Decimal(floored)
        floor_sum += floored
        exact_quotas.append((item, share, exact, floored, remainder))

    remaining = total_buckets - floor_sum
    if remaining < 0:
        raise InvalidTrafficSpecError(
            "internal remainder underflow during bucket allocation",
            {"remaining": remaining},
        )

    # Deterministic tie-breaking: largest remainder DESC, larger weight DESC, slot_id ASC
    ranked_for_remainder = sorted(
        range(len(exact_quotas)),
        key=lambda idx: (
            -exact_quotas[idx][4],
            -exact_quotas[idx][0].weight,
            exact_quotas[idx][0].slot_id,
        ),
    )
    bonus_indices = set(ranked_for_remainder[:remaining])

    ranges: list[AllocatedSlotRange] = []
    cursor = 0
    allocated_sum = 0
    for idx, (item, share, _exact, floored, _remainder) in enumerate(exact_quotas):
        got_bonus = idx in bonus_indices
        count = floored + (1 if got_bonus else 0)
        start_b = cursor
        end_b = cursor + count
        cursor = end_b
        allocated_sum += count
        ranges.append(
            AllocatedSlotRange(
                slot_id=item.slot_id,
                experiment_id=item.experiment_id,
                requested_weight=item.weight,
                normalized_share=share.quantize(Decimal("0.000001")),
                bucket_count=count,
                start_bucket=start_b,
                end_bucket=end_b,
                remainder_used=got_bonus,
                priority_tier=item.priority_tier,
                is_breaker_shield=item.is_breaker_shield,
            )
        )

    conservation_ok = allocated_sum == total_buckets and cursor == total_buckets
    if not conservation_ok:
        raise InvalidTrafficSpecError(
            "bucket conservation invariant violated",
            {"allocated_sum": allocated_sum, "total_buckets": total_buckets},
        )

    return QuotaAllocationPlan(
        layer_id=layer_id,
        total_buckets=total_buckets,
        allocated_sum=allocated_sum,
        conservation_ok=conservation_ok,
        remainder_buckets_distributed=remaining,
        ranges=ranges,
    )


def verify_plan_conservation(plan: QuotaAllocationPlan) -> tuple[bool, str]:
    """Verify contiguous non-overlapping half-open coverage [0, total_buckets)."""
    if plan.total_buckets <= 0:
        return False, "NON_POSITIVE_TOTAL_BUCKETS"
    expected_cursor = 0
    total_seen = 0
    for slot_range in plan.ranges:
        if slot_range.start_bucket != expected_cursor:
            return False, f"GAP_OR_OVERLAP_AT_{slot_range.slot_id}"
        span = slot_range.end_bucket - slot_range.start_bucket
        if span != slot_range.bucket_count or span < 0:
            return False, f"SPAN_MISMATCH_AT_{slot_range.slot_id}"
        expected_cursor = slot_range.end_bucket
        total_seen += span
    if total_seen != plan.total_buckets or expected_cursor != plan.total_buckets:
        return False, "CONSERVATION_SUM_MISMATCH"
    return True, "OK"
