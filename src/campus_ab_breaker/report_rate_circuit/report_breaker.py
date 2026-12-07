"""Numerically stable LogSumExp/Softmax risk posterior and circuit-breaker state machine."""

from __future__ import annotations

import hashlib
import math
from typing import Mapping, Sequence

from ..core import InvalidTrafficSpecError, utc_now_iso
from .contracts import (
    VALID_BREAKER_STATES,
    BreakerEvaluationResult,
    BreakerPolicyConfig,
    BreakerTripTicket,
    ReportSignalWindow,
)


def stable_logsumexp(logits: Sequence[float]) -> float:
    """Compute log(sum(exp(x_i))) safely by shifting by max(logits) to prevent overflow."""
    if not logits:
        return 0.0
    finite_vals = [float(x) for x in logits]
    for val in finite_vals:
        if not math.isfinite(val):
            raise InvalidTrafficSpecError(
                "category logit must be finite",
                {"logit": str(val)},
            )
    max_val = max(finite_vals)
    sum_exp = sum(math.exp(val - max_val) for val in finite_vals)
    return max_val + math.log(sum_exp)


def stable_softmax(logits_by_cat: Mapping[str, float]) -> tuple[dict[str, float], float]:
    """Compute normalized Softmax probabilities and LogSumExp without exp overflow/underflow."""
    if not logits_by_cat:
        return {}, 0.0
    ordered_keys = sorted(logits_by_cat.keys())
    ordered_vals = [float(logits_by_cat[k]) for k in ordered_keys]
    lse = stable_logsumexp(ordered_vals)
    probs: dict[str, float] = {}
    for key, val in zip(ordered_keys, ordered_vals):
        probs[key] = math.exp(val - lse)
    total_prob = sum(probs.values())
    if total_prob > 0.0:
        probs = {k: v / total_prob for k, v in probs.items()}
    return probs, lse


def compute_posterior_risk_score(
    report_rate: float,
    category_posteriors: Mapping[str, float],
    policy: BreakerPolicyConfig,
) -> float:
    """Combine report rate severity and Softmax category severity into bounded [0, 1] risk."""
    if report_rate <= 0.0:
        return 0.0
    weighted_severity = 0.0
    for cat, prob in category_posteriors.items():
        weight = policy.category_weights.get(cat, 1.0)
        weighted_severity += prob * weight
    if not category_posteriors:
        weighted_severity = 1.0
    rate_ratio = report_rate / max(policy.open_report_rate_threshold, 1e-6)
    raw_margin = (rate_ratio * weighted_severity) - 1.25
    # Numerically stable logistic sigmoid
    if raw_margin >= 0.0:
        z = math.exp(-raw_margin)
        return 1.0 / (1.0 + z)
    z = math.exp(raw_margin)
    return z / (1.0 + z)


def transition_breaker_state(
    window: ReportSignalWindow,
    policy: BreakerPolicyConfig,
    epoch_version: int,
    config_hash: str,
) -> BreakerEvaluationResult:
    """Evaluate report window and drive CLOSED/HALF_OPEN/OPEN/LOCKED_ROLLBACK state machine."""
    prev_state = window.current_state.upper().strip() or "CLOSED"
    if prev_state not in VALID_BREAKER_STATES:
        raise InvalidTrafficSpecError(
            "invalid current breaker state",
            {"current_state": window.current_state},
        )
    if window.impressions < 0 or window.reports_total < 0:
        raise InvalidTrafficSpecError(
            "impressions and reports_total must be non-negative",
            {"impressions": window.impressions, "reports_total": window.reports_total},
        )

    posteriors, lse = stable_softmax(window.category_logits)
    dominant_cat = (
        max(sorted(posteriors.keys()), key=lambda k: posteriors[k])
        if posteriors
        else "unspecified"
    )

    if window.impressions == 0:
        return BreakerEvaluationResult(
            experiment_id=window.experiment_id,
            previous_state=prev_state,
            new_state=prev_state,
            tripped=False,
            stop_loss_action="SERVE_EXPERIMENT" if prev_state == "CLOSED" else "ROUTE_TO_SHIELD_FALLBACK",
            report_rate=0.0,
            log_sum_exp=lse,
            category_posteriors=posteriors,
            posterior_risk_score=0.0,
            epoch_version=epoch_version,
            config_hash=config_hash,
            reason_code="ZERO_IMPRESSIONS_HOLD",
            ticket=None,
        )

    report_rate = min(1.0, float(window.reports_total) / float(window.impressions))
    risk_score = compute_posterior_risk_score(report_rate, posteriors, policy)

    breached = (
        report_rate >= policy.open_report_rate_threshold
        or risk_score >= policy.posterior_risk_threshold
    )

    new_state = prev_state
    action = "SERVE_EXPERIMENT"
    reason = "OK"
    tripped = False

    if prev_state == "LOCKED_ROLLBACK":
        action = "FREEZE_AND_ROLLBACK_EPOCH"
        reason = "LOCKED_MANUAL_RESET_REQUIRED"
    elif prev_state == "OPEN":
        if window.elapsed_cooldown_seconds >= policy.cooldown_seconds:
            new_state = "HALF_OPEN"
            action = "THROTTLE_CANARY_10PCT"
            reason = "COOLDOWN_ELAPSED_HALF_OPEN_PROBE"
        else:
            action = "ROUTE_TO_SHIELD_FALLBACK"
            reason = "OPEN_COOLDOWN_ACTIVE"
    elif prev_state == "HALF_OPEN":
        if window.impressions >= policy.half_open_probe_impressions and breached:
            new_state = "LOCKED_ROLLBACK"
            action = "FREEZE_AND_ROLLBACK_EPOCH"
            reason = "HALF_OPEN_PROBE_FAILED_LOCKED"
            tripped = True
        elif window.impressions >= policy.half_open_probe_impressions and not breached:
            new_state = "CLOSED"
            action = "SERVE_EXPERIMENT"
            reason = "HALF_OPEN_PROBE_RECOVERED"
        else:
            action = "THROTTLE_CANARY_10PCT"
            reason = "HALF_OPEN_COLLECTING_PROBE"
    else:  # CLOSED
        if window.impressions < policy.min_impressions_for_trip:
            action = "SERVE_EXPERIMENT"
            reason = "BELOW_MIN_IMPRESSIONS_FOR_TRIP"
        elif breached:
            new_state = "OPEN"
            action = "ROUTE_TO_SHIELD_FALLBACK"
            reason = "FAKE_JOB_REPORT_RATE_EXCEEDED"
            tripped = True

    ticket: BreakerTripTicket | None = None
    if tripped:
        issued = utc_now_iso()
        digest = hashlib.sha256(
            f"{window.experiment_id}|{new_state}|{epoch_version}|{config_hash}|{window.reports_total}".encode("utf-8")
        ).hexdigest()[:12]
        ticket = BreakerTripTicket(
            ticket_id=f"tkt_{digest}",
            experiment_id=window.experiment_id,
            previous_state=prev_state,
            new_state=new_state,
            stop_loss_action=action,
            report_rate=report_rate,
            posterior_risk_score=risk_score,
            dominant_category=dominant_cat,
            epoch_version=epoch_version,
            config_hash=config_hash,
            issued_at=issued,
            reason_code=reason,
        )

    return BreakerEvaluationResult(
        experiment_id=window.experiment_id,
        previous_state=prev_state,
        new_state=new_state,
        tripped=tripped,
        stop_loss_action=action,
        report_rate=report_rate,
        log_sum_exp=lse,
        category_posteriors=posteriors,
        posterior_risk_score=risk_score,
        epoch_version=epoch_version,
        config_hash=config_hash,
        reason_code=reason,
        ticket=ticket,
    )
