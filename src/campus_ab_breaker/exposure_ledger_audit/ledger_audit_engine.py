"""Pure audit engine: epoch-quota-aware SRM chi-square, fallback attribution, and stop-loss verdict.

Design invariants:
- Monitoring only consumes *actual* exposures recorded in the ledger.
- The expected share always comes from the effective quota of the exposure's own
  epoch; mixed-generation ledgers are evaluated epoch by epoch and then pooled.
- ``FALLBACK_DIVERTED`` exposures (sent to the baseline after a report breaker
  trip) are attributed separately and never enter the original control counts.
- No stop-loss conclusion is allowed below the minimum sample size, so late but
  small samples cannot be mistaken for an experiment anomaly.
"""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from typing import Callable, Iterable, Sequence

from ..core import utc_now_iso
from .contracts import (
    DriftReviewEvidence,
    EpochExpectedQuota,
    ExposureDriftFinding,
    ExposureDriftReview,
    LedgerExposureRow,
)


# Type of the optional metric-drift evaluator provided by the service facade
# (kept injectable so this engine stays free of sibling-package imports).
MetricEvaluator = Callable[[str, str, list[float], list[float], float], object]


def epoch_chi_square(
    observed_treatment: int,
    observed_control: int,
    expected_treatment_share: float,
) -> tuple[float, float, float]:
    """Return (chi2, expected_treatment_count, expected_control_count) for one epoch."""
    total = observed_treatment + observed_control
    if total <= 0 or not (0.0 < expected_treatment_share < 1.0):
        return 0.0, 0.0, 0.0
    expected_t = float(total) * expected_treatment_share
    expected_c = float(total) * (1.0 - expected_treatment_share)
    chi2 = (
        ((observed_treatment - expected_t) ** 2) / expected_t
        + ((observed_control - expected_c) ** 2) / expected_c
    )
    return chi2, expected_t, expected_c


def _quota_key(row: LedgerExposureRow) -> tuple[str, str, int]:
    return (row.experiment_id, row.control_id, row.epoch_version)


def review_experiment_pair(
    experiment_id: str,
    control_id: str,
    rows: Sequence[LedgerExposureRow],
    quota_index: dict[tuple[str, str, int], EpochExpectedQuota],
    *,
    min_samples_per_side: int,
    srm_chi2_threshold: float,
    critical_chi2_threshold: float,
    z_threshold: float,
    metric_evaluator: MetricEvaluator | None = None,
) -> ExposureDriftFinding:
    """Review one experiment/control pair across every generation its exposures touch."""
    fallback_rows = [r for r in rows if r.attribution == "FALLBACK_DIVERTED"]
    routed_rows = [r for r in rows if r.attribution == "ROUTED"]

    missing_quota_ids: list[str] = []
    rows_by_epoch: dict[int, list[LedgerExposureRow]] = defaultdict(list)
    for row in routed_rows:
        if _quota_key(row) in quota_index:
            rows_by_epoch[row.epoch_version].append(row)
        else:
            missing_quota_ids.append(row.ledger_row_id)

    evidence_items: list[DriftReviewEvidence] = []
    pooled_chi2 = 0.0
    pooled_obs_t = 0
    pooled_obs_c = 0
    pooled_expected_t = 0.0
    pooled_total = 0

    for epoch_version in sorted(rows_by_epoch.keys()):
        epoch_rows = rows_by_epoch[epoch_version]
        quota = quota_index[(experiment_id, control_id, epoch_version)]
        share = quota.expected_treatment_share
        obs_t = sum(1 for r in epoch_rows if r.assigned_arm == "TREATMENT")
        obs_c = sum(1 for r in epoch_rows if r.assigned_arm == "CONTROL")
        chi2, exp_t, exp_c = epoch_chi_square(obs_t, obs_c, share)
        epoch_total = obs_t + obs_c
        pooled_chi2 += chi2
        pooled_obs_t += obs_t
        pooled_obs_c += obs_c
        pooled_expected_t += exp_t
        pooled_total += epoch_total
        epoch_missing = [
            r.ledger_row_id
            for r in routed_rows
            if r.epoch_version == epoch_version and _quota_key(r) not in quota_index
        ]
        evidence_items.append(
            DriftReviewEvidence(
                epoch_version=epoch_version,
                config_hash=quota.config_hash,
                expected_treatment_share=share,
                observed_treatment=obs_t,
                observed_control=obs_c,
                fallback_diverted=sum(
                    1 for r in fallback_rows if r.epoch_version == epoch_version
                ),
                expected_treatment_count=exp_t,
                expected_control_count=exp_c,
                epoch_chi_square=chi2,
                ledger_row_ids=tuple(sorted(r.ledger_row_id for r in epoch_rows)),
                fallback_row_ids=tuple(
                    sorted(
                        r.ledger_row_id
                        for r in fallback_rows
                        if r.epoch_version == epoch_version
                    )
                ),
                missing_quota_row_ids=tuple(sorted(epoch_missing)),
            )
        )

    fallback_total = len(fallback_rows)
    pooled_share = (pooled_expected_t / pooled_total) if pooled_total > 0 else 0.0
    touched_versions = tuple(sorted(rows_by_epoch.keys()))

    # Metric-level Welch Z-test over genuine routed exposures only.
    z_score = 0.0
    metric_status = "NOT_EVALUATED"
    metric_reason = "NO_ELIGIBLE_ROUTED_EXPOSURES"
    metric_alert = False
    if metric_evaluator is not None and pooled_total > 0:
        eligible_rows = [
            r for r in routed_rows if _quota_key(r) in quota_index
        ]
        t_values = [
            r.exposure_metric for r in eligible_rows if r.assigned_arm == "TREATMENT"
        ]
        c_values = [
            r.exposure_metric for r in eligible_rows if r.assigned_arm == "CONTROL"
        ]
        metric_report = metric_evaluator(
            experiment_id, control_id, t_values, c_values, pooled_share
        )
        z_score = float(getattr(metric_report, "z_score", 0.0))
        metric_status = str(getattr(metric_report, "status", "NOT_EVALUATED"))
        metric_reason = str(getattr(metric_report, "reason_code", "OK"))
        metric_alert = bool(getattr(metric_report, "drift_alert", False))

    # Verdict: unquoted ledgers cannot justify any stop-loss action.
    if pooled_total <= 0:
        return ExposureDriftFinding(
            experiment_id=experiment_id,
            control_id=control_id,
            severity="UNQUOTED",
            status="UNQUOTED",
            reason_code="MISSING_EPOCH_QUOTA",
            breaker_trigger_recommended=False,
            pooled_chi_square=0.0,
            srm_chi2_threshold=srm_chi2_threshold,
            observed_treatment_total=pooled_obs_t,
            observed_control_total=pooled_obs_c,
            fallback_diverted_total=fallback_total,
            pooled_expected_treatment_share=pooled_share,
            min_samples_per_side=min_samples_per_side,
            z_score=z_score,
            z_threshold=z_threshold,
            metric_drift_alert=metric_alert,
            metric_status=metric_status,
            metric_reason_code=metric_reason,
            touched_epoch_versions=touched_versions,
            evidence=tuple(evidence_items),
            missing_quota_row_ids=tuple(sorted(missing_quota_ids)),
            stop_loss_action="HOLD_NO_ACTION",
        )

    # Minimum-sample guard: never conclude on underpowered ledgers.
    if min(pooled_obs_t, pooled_obs_c) < min_samples_per_side:
        return ExposureDriftFinding(
            experiment_id=experiment_id,
            control_id=control_id,
            severity="INSUFFICIENT_SAMPLE",
            status="INSUFFICIENT_SAMPLE",
            reason_code="BELOW_MIN_SAMPLE_THRESHOLD",
            breaker_trigger_recommended=False,
            pooled_chi_square=pooled_chi2,
            srm_chi2_threshold=srm_chi2_threshold,
            observed_treatment_total=pooled_obs_t,
            observed_control_total=pooled_obs_c,
            fallback_diverted_total=fallback_total,
            pooled_expected_treatment_share=pooled_share,
            min_samples_per_side=min_samples_per_side,
            z_score=z_score,
            z_threshold=z_threshold,
            metric_drift_alert=metric_alert,
            metric_status=metric_status,
            metric_reason_code=metric_reason,
            touched_epoch_versions=touched_versions,
            evidence=tuple(evidence_items),
            missing_quota_row_ids=tuple(sorted(missing_quota_ids)),
            stop_loss_action="HOLD_WAIT_FOR_LATE_EXPOSURES",
        )

    if pooled_chi2 >= critical_chi2_threshold:
        severity = "CRITICAL"
        status = "SRM_CRITICAL"
        reason = "SRM_CRITICAL_DRIFT"
        recommend = True
        action = "ROUTE_TO_SHIELD_FALLBACK"
    elif pooled_chi2 >= srm_chi2_threshold:
        severity = "WARNING"
        status = "SRM_WARNING"
        reason = "SRM_CHI2_EXCEEDED"
        recommend = False
        action = "HOLD_MONITOR"
    elif metric_alert:
        severity = "WARNING"
        status = "METRIC_DRIFT_WARNING"
        reason = "METRIC_MEAN_SHIFT_ALLOCATIONS_BALANCED"
        recommend = False
        action = "HOLD_MONITOR"
    else:
        severity = "HEALTHY"
        status = "DRIFT_OK"
        reason = "OK"
        recommend = False
        action = "SERVE_EXPERIMENT"

    return ExposureDriftFinding(
        experiment_id=experiment_id,
        control_id=control_id,
        severity=severity,
        status=status,
        reason_code=reason,
        breaker_trigger_recommended=recommend,
        pooled_chi_square=pooled_chi2,
        srm_chi2_threshold=srm_chi2_threshold,
        observed_treatment_total=pooled_obs_t,
        observed_control_total=pooled_obs_c,
        fallback_diverted_total=fallback_total,
        pooled_expected_treatment_share=pooled_share,
        min_samples_per_side=min_samples_per_side,
        z_score=z_score,
        z_threshold=z_threshold,
        metric_drift_alert=metric_alert,
        metric_status=metric_status,
        metric_reason_code=metric_reason,
        touched_epoch_versions=touched_versions,
        evidence=tuple(evidence_items),
        missing_quota_row_ids=tuple(sorted(missing_quota_ids)),
        stop_loss_action=action,
    )


def build_review_id(rows: Iterable[LedgerExposureRow], reviewed_at: str) -> str:
    """Deterministic review id binding the consumed ledger rows and review timestamp."""
    digest_src = "|".join(sorted(r.ledger_row_id for r in rows)) + f"@{reviewed_at}"
    return f"review_{hashlib.sha256(digest_src.encode('utf-8')).hexdigest()[:16]}"


def review_ledger(
    rows: Sequence[LedgerExposureRow],
    quotas: Sequence[EpochExpectedQuota],
    *,
    min_samples_per_side: int = 30,
    srm_chi2_threshold: float = 6.635,
    critical_chi2_threshold: float = 15.0,
    z_threshold: float = 2.576,
    metric_evaluator: MetricEvaluator | None = None,
) -> ExposureDriftReview:
    """Review every experiment/control pair found in an exposure ledger."""
    reviewed_at = utc_now_iso()
    quota_index = {
        (q.experiment_id, q.control_id, q.epoch_version): q for q in quotas
    }
    pairs: dict[tuple[str, str], list[LedgerExposureRow]] = defaultdict(list)
    for row in rows:
        pairs[(row.experiment_id, row.control_id)].append(row)

    findings: list[ExposureDriftFinding] = []
    for experiment_id, control_id in sorted(pairs.keys()):
        pair_rows = pairs[(experiment_id, control_id)]
        findings.append(
            review_experiment_pair(
                experiment_id=experiment_id,
                control_id=control_id,
                rows=pair_rows,
                quota_index=quota_index,
                min_samples_per_side=min_samples_per_side,
                srm_chi2_threshold=srm_chi2_threshold,
                critical_chi2_threshold=critical_chi2_threshold,
                z_threshold=z_threshold,
                metric_evaluator=metric_evaluator,
            )
        )

    routed_without_quota = sum(
        1
        for r in rows
        if r.attribution == "ROUTED" and _quota_key(r) not in quota_index
    )
    return ExposureDriftReview(
        review_id=build_review_id(rows, reviewed_at),
        reviewed_at=reviewed_at,
        min_samples_per_side=min_samples_per_side,
        srm_chi2_threshold=srm_chi2_threshold,
        critical_chi2_threshold=critical_chi2_threshold,
        findings=tuple(findings),
        total_ledger_rows=len(rows),
        total_fallback_diverted=sum(1 for r in rows if r.attribution == "FALLBACK_DIVERTED"),
        rows_without_quota=routed_without_quota,
    )
