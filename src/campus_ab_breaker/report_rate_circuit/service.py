"""Public facade for fake-job report circuit breaker synchronized with epoch config_hash."""

from __future__ import annotations

from ..campus_exp_epoch_db.contracts import EpochSnapshot
from ..core import StaleConfigHashError
from .contracts import (
    BreakerEvaluationResult,
    BreakerPolicyConfig,
    ReportSignalWindow,
)
from .report_breaker import (
    stable_logsumexp,
    stable_softmax,
    transition_breaker_state,
)


class ReportRateCircuitService:
    """Evaluates fake-job report signals and tracks per-epoch breaker state."""

    def __init__(self, policy: BreakerPolicyConfig | None = None) -> None:
        self.policy = policy or BreakerPolicyConfig()
        self._epoch_version: int = 0
        self._config_hash: str = ""
        self._state_by_experiment: dict[str, str] = {}
        self._cached_evaluations: dict[str, BreakerEvaluationResult] = {}

    @property
    def active_epoch_version(self) -> int:
        return self._epoch_version

    @property
    def active_config_hash(self) -> str:
        return self._config_hash

    def sync_from_epoch(self, snapshot: EpochSnapshot) -> None:
        """Refresh breaker policy, halted states, and invalidate stale evaluation cache on config_hash change."""
        if snapshot.config_hash == self._config_hash and snapshot.epoch_version == self._epoch_version:
            return
        self._epoch_version = snapshot.epoch_version
        self._config_hash = snapshot.config_hash
        if snapshot.breaker_policy:
            self.policy = BreakerPolicyConfig.from_dict(snapshot.breaker_policy)
        # Invalidate cached evaluations and synchronize persisted halt states from epoch DB
        self._cached_evaluations.clear()
        self._state_by_experiment.clear()
        for exp_id, halt_info in snapshot.halted_experiments.items():
            state = str(halt_info.get("state", "OPEN"))
            self._state_by_experiment[exp_id] = state

    def get_experiment_state(self, experiment_id: str) -> str:
        """Return tracked circuit-breaker state for experiment_id."""
        return self._state_by_experiment.get(experiment_id, "CLOSED")

    def score_category_logits(
        self,
        logits_by_cat: dict[str, float],
    ) -> tuple[dict[str, float], float]:
        """Expose numerically stable Softmax posteriors and LogSumExp for external verification."""
        return stable_softmax(logits_by_cat)

    def compute_logsumexp(self, values: list[float]) -> float:
        """Expose max-shifted LogSumExp."""
        return stable_logsumexp(values)

    def evaluate_window(
        self,
        window: ReportSignalWindow,
        expected_config_hash: str | None = None,
    ) -> BreakerEvaluationResult:
        """Evaluate report signal window using tracked state and active epoch config_hash."""
        if expected_config_hash and expected_config_hash != self._config_hash:
            raise StaleConfigHashError(
                "breaker evaluation rejected due to stale config_hash",
                {
                    "expected_config_hash": expected_config_hash,
                    "active_config_hash": self._config_hash,
                    "active_epoch_version": self._epoch_version,
                },
            )
        effective_state = (
            window.current_state
            if window.current_state != "CLOSED"
            else self._state_by_experiment.get(window.experiment_id, "CLOSED")
        )
        effective_window = ReportSignalWindow(
            experiment_id=window.experiment_id,
            impressions=window.impressions,
            reports_total=window.reports_total,
            category_logits=window.category_logits,
            current_state=effective_state,
            elapsed_cooldown_seconds=window.elapsed_cooldown_seconds,
        )
        result = transition_breaker_state(
            window=effective_window,
            policy=self.policy,
            epoch_version=self._epoch_version,
            config_hash=self._config_hash,
        )
        self._state_by_experiment[window.experiment_id] = result.new_state
        self._cached_evaluations[window.experiment_id] = result
        return result
