"""Largest-remainder traffic quota allocation and conservation guard subpackage."""

from .contracts import (
    AllocatedSlotRange,
    QuotaAllocationPlan,
    SlotWeightSpec,
)
from .service import QuotaRemainderGuardService

__all__ = [
    "AllocatedSlotRange",
    "QuotaAllocationPlan",
    "QuotaRemainderGuardService",
    "SlotWeightSpec",
]
