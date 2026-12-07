"""Fake-job report-rate circuit breaker with stable LogSumExp/Softmax risk scoring."""

from .contracts import (
    BreakerEvaluationResult,
    BreakerPolicyConfig,
    BreakerTripTicket,
    ReportSignalWindow,
)
from .service import ReportRateCircuitService

__all__ = [
    "BreakerEvaluationResult",
    "BreakerPolicyConfig",
    "BreakerTripTicket",
    "ReportRateCircuitService",
    "ReportSignalWindow",
]
