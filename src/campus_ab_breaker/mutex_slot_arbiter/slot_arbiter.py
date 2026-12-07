"""Explicit priority slot arbitration and overlap conflict resolution engine."""

from __future__ import annotations

from typing import Sequence

from ..core import InvalidTrafficSpecError
from .contracts import (
    MutexConflictRecord,
    MutexLayerTable,
    MutexSlotRule,
)


def rule_priority_sort_key(rule: MutexSlotRule) -> tuple[int, int, str]:
    """Canonical deterministic arbitration key independent of input list order."""
    return (
        -int(rule.priority_tier),
        -int(bool(rule.is_breaker_shield)),
        rule.rule_id,
    )


def validate_slot_rule(rule: MutexSlotRule, total_buckets: int) -> None:
    """Validate half-open interval bounds [start_bucket, end_bucket) within [0, total_buckets]."""
    if not rule.rule_id.strip() or not rule.experiment_id.strip():
        raise InvalidTrafficSpecError(
            "rule_id and experiment_id must be non-empty",
            {"rule_id": rule.rule_id, "experiment_id": rule.experiment_id},
        )
    if rule.start_bucket < 0 or rule.end_bucket > total_buckets or rule.start_bucket >= rule.end_bucket:
        raise InvalidTrafficSpecError(
            "slot rule must satisfy 0 <= start_bucket < end_bucket <= total_buckets",
            {
                "rule_id": rule.rule_id,
                "start_bucket": rule.start_bucket,
                "end_bucket": rule.end_bucket,
                "total_buckets": total_buckets,
            },
        )


def detect_overlap_conflicts(
    layer_id: str,
    rules: Sequence[MutexSlotRule],
) -> list[MutexConflictRecord]:
    """Detect all bucket interval overlaps and record deterministic winners."""
    if len(rules) < 2:
        return []
    sorted_rules = sorted(rules, key=rule_priority_sort_key)
    boundaries: set[int] = set()
    for rule in sorted_rules:
        boundaries.add(rule.start_bucket)
        boundaries.add(rule.end_bucket)
    points = sorted(boundaries)

    conflicts: list[MutexConflictRecord] = []
    for idx in range(len(points) - 1):
        seg_start = points[idx]
        seg_end = points[idx + 1]
        if seg_start >= seg_end:
            continue
        matching = [
            rule
            for rule in sorted_rules
            if rule.start_bucket <= seg_start and seg_end <= rule.end_bucket
        ]
        if len(matching) >= 2:
            winner = matching[0]
            suppressed = tuple(item.rule_id for item in matching[1:])
            reason = (
                "BREAKER_SHIELD_PREEMPTION"
                if winner.is_breaker_shield
                else "EXPLICIT_PRIORITY_TIER_ARBITRATION"
            )
            conflicts.append(
                MutexConflictRecord(
                    layer_id=layer_id,
                    bucket_start=seg_start,
                    bucket_end=seg_end,
                    winning_rule_id=winner.rule_id,
                    winning_experiment_id=winner.experiment_id,
                    suppressed_rule_ids=suppressed,
                    resolution_reason=reason,
                )
            )
    return conflicts


def compile_mutex_layer_table(
    layer_id: str,
    salt: str,
    total_buckets: int,
    rules: Sequence[MutexSlotRule],
    epoch_version: int,
    config_hash: str,
) -> MutexLayerTable:
    """Compile rules into canonical priority-ordered table with overlap audit records."""
    for rule in rules:
        validate_slot_rule(rule, total_buckets)
    ordered = tuple(sorted(rules, key=rule_priority_sort_key))
    conflicts = tuple(detect_overlap_conflicts(layer_id, ordered))
    return MutexLayerTable(
        layer_id=layer_id,
        salt=salt,
        total_buckets=total_buckets,
        epoch_version=epoch_version,
        config_hash=config_hash,
        ordered_rules=ordered,
        conflicts=conflicts,
    )


def select_rule_for_bucket(
    table: MutexLayerTable,
    bucket_id: int,
    degree_level: str,
    halted_experiments: dict[str, dict[str, str]],
    fallback_experiment_id: str = "exp_campus_control_baseline",
) -> tuple[MutexSlotRule | None, list[str], bool, str]:
    """Select single highest-priority eligible rule for bucket_id and apply breaker preemption."""
    deg = degree_level.lower().strip() or "all"
    candidates = [
        rule
        for rule in table.ordered_rules
        if rule.start_bucket <= bucket_id < rule.end_bucket
        and (rule.target_degree == "all" or rule.target_degree == deg)
    ]
    if not candidates:
        return None, [], False, "UNALLOCATED_BUCKET_FALLBACK"

    winner = candidates[0]
    suppressed = [item.rule_id for item in candidates[1:]]
    if winner.experiment_id in halted_experiments:
        return (
            MutexSlotRule(
                rule_id=f"breaker_fallback_{winner.rule_id}",
                experiment_id=fallback_experiment_id,
                layer_id=winner.layer_id,
                start_bucket=winner.start_bucket,
                end_bucket=winner.end_bucket,
                priority_tier=500,
                is_breaker_shield=True,
                target_degree=winner.target_degree,
            ),
            [winner.rule_id, *suppressed],
            True,
            "CIRCUIT_BREAKER_PREEMPTED",
        )
    reason = "CONFLICT_RESOLVED_BY_PRIORITY" if suppressed else "OK"
    return winner, suppressed, False, reason
