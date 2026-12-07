"""Validated configuration of the autoregressive sampling algorithms.

The model-level sampling policy lives in :mod:`inference_scaling.arllm.config`;
these dataclasses fix the external scaling dimensions and horizons of each
algorithm.
"""

from __future__ import annotations

from dataclasses import dataclass

from inference_scaling.shared.config import (
    require_finite,
    require_positive,
)


@dataclass(frozen=True, slots=True)
class MHConfig:
    """Suffix MH toward ``p(y)**alpha * exp(r(y) / reward_temperature)`` (see ``mh``).

    Without a reward the outputs grow in stages of ``block_size`` tokens with
    ``steps_per_block`` updates each; a reward needs complete outputs, so a
    rewarded chain runs as many updates in one full-length stage.
    ``iterations`` runs that many updates in one full-length stage.
    """

    alpha: float
    # None: the target has no reward term.
    reward_temperature: float | None
    total_length: int
    block_size: int
    steps_per_block: int
    suffix_schedule: str
    iterations: int | None
    # Replay the current suffix as a draft of each base proposal (same proposals, fewer model calls).
    suffix_replay: bool
    # Stop generating a proposal once it can no longer be accepted (same chain, fewer tokens).
    early_rejection: bool

    def __post_init__(self) -> None:
        require_finite("alpha", self.alpha)
        if self.alpha < 1:
            raise ValueError("alpha must be at least one")
        if self.reward_temperature is not None:
            require_positive("reward_temperature", self.reward_temperature)
        for name in ("total_length", "block_size", "steps_per_block"):
            require_positive(name, getattr(self, name))
        if self.block_size > self.total_length:
            raise ValueError("block_size cannot exceed total_length")
        if self.suffix_schedule not in {"uniform", "inverse_length", "multiscale", "log_uniform"}:
            raise ValueError("unknown MH suffix_schedule")
        if self.iterations is not None:
            require_positive("iterations", self.iterations)

    @property
    def stages(self) -> tuple[tuple[int, int], ...]:
        """The length limit and the update count of each stage."""

        if self.iterations is not None:
            return ((self.total_length, self.iterations),)
        limits = (*range(self.block_size, self.total_length, self.block_size), self.total_length)
        if self.reward_temperature is not None:
            return ((self.total_length, len(limits) * self.steps_per_block),)
        return tuple((limit, self.steps_per_block) for limit in limits)


@dataclass(frozen=True, slots=True)
class ConditionalISConfig:
    """Left-shifted Exact-Rollout Conditional IS parameterized by ``(M, K, S)``.

    External dimensions:
    - ``candidate_count`` (M): parallel Stage-0 candidate width.
    - ``rollout_count`` (K): lookahead rollouts per prefix (default ``1`` for
      exact parallel full-trajectory rollouts; ``K >= 2`` enables decaying
      selective lookahead).
    - ``stages`` (S): maximum number of progressive suffix refinement stages.

    Internal scheduling automatically binds:
    - parallel streaming rollouts with parameterized reward-agnostic Soft Cap
      straggler bounding (``straggler_quorum``, ``straggler_grace``,
      ``straggler_min_tokens``) plus backend verbatim-loop guards;
    - clean-termination priority (preferring natural ``stop``/``eos`` completions
      over context-truncated ``length`` or ``loop`` trajectories when available);
    - scale-safe permutation-invariant Categorical IS selection with calibrated
      ESS across ``M >= 2``;
    - observed-length-adaptive single-chain progressive suffix refinement with
      stage-scaled length gating, uncalibrated normalized dispersion gating
      (``escalation_min_dispersion``), and geometric fresh-suffix decay.
    """

    candidate_count: int
    rollout_count: int
    stages: int
    total_length: int
    reward_temperature: float
    # Internal hardware KV-page base quantum; None derives from total_length and stages.
    base_block_size: int | None = None
    # Internal admission cap from the streaming scheduler; None leaves fanout uncapped.
    final_pool_limit: int | None = None
    # Plan A latency controls (all optional, reward-agnostic):
    # Clean-completion quorum fraction in (0, 1] before Soft Cap bounds streaming stragglers; None or 1.0 disables.
    straggler_quorum: float | None = 0.75
    # Grace multiplier >= 1.0 over the quorum-th clean completion length before cancelling stragglers.
    straggler_grace: float = 1.15
    # Minimum token length before Soft Cap engages (prevents interrupting short replies).
    straggler_min_tokens: int = 256
    # Minimum uncalibrated normalized pool dispersion in [0, 1] required to escalate into Stage s >= 1.
    escalation_min_dispersion: float = 0.25

    def __post_init__(self) -> None:
        for name in ("candidate_count", "rollout_count", "stages", "total_length"):
            require_positive(name, getattr(self, name))
        require_positive("reward_temperature", self.reward_temperature)
        if self.base_block_size is not None:
            require_positive("base_block_size", self.base_block_size)
        if self.final_pool_limit is not None:
            require_positive("final_pool_limit", self.final_pool_limit)
        if self.straggler_quorum is not None:
            require_finite("straggler_quorum", self.straggler_quorum)
            if not (0.0 < self.straggler_quorum <= 1.0):
                raise ValueError("straggler_quorum must be in (0, 1] or None")
        require_finite("straggler_grace", self.straggler_grace)
        if self.straggler_grace < 1.0:
            raise ValueError("straggler_grace must be at least 1.0")
        require_positive("straggler_min_tokens", self.straggler_min_tokens)
        require_finite("escalation_min_dispersion", self.escalation_min_dispersion)
        if not (0.0 <= self.escalation_min_dispersion <= 1.0):
            raise ValueError("escalation_min_dispersion must be in [0, 1]")

    @property
    def stage0_block_size(self) -> int:
        """Initial Stage-0 prefix checkpoint width in tokens."""
        if self.stages == 1:
            return self.total_length
        if self.base_block_size is not None:
            return min(self.base_block_size, self.total_length)
        divisor = 2 ** min(self.stages - 1, 10)
        return min(1024, max(1, self.total_length // divisor))

    @property
    def beam_particles(self) -> int:
        """Active chain count: single-chain progressive suffix refinement."""
        return 1


__all__ = ["ConditionalISConfig", "MHConfig"]
