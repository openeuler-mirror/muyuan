"""Left-shifted Exact-Rollout Conditional IS parameterized by ``(M, K, S)``.

Candidate 0 reuses the retained complete sequence and reward without rescoring.
External inputs fix only candidate width ``M``, lookahead count ``K`` (default
``1``), and maximum stage count ``S``. Internal scheduling provides:
- pure parallel Stage-0 full-trajectory rollouts (zero serial pilot delay, zero
  artificial length-window discarding, zero heuristic straggler killing);
- reward-agnostic clean-termination priority (preferring natural ``stop``/``eos``
  completions over context-truncated ``length`` or backend-guarded ``loop``
  trajectories when available);
- scale-safe permutation-invariant Categorical IS selection with calibrated ESS
  across ``M >= 2``;
- observed-length-adaptive single-chain progressive suffix refinement with
  stage-scaled length gating and geometric fresh-suffix decay.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from math import ceil, exp, fsum, isfinite
from statistics import median

from inference_scaling.arllm.algorithms.candidates import (
    eligible_candidate_indices,
    evaluate_candidates,
    sample_parallel,
)
from inference_scaling.arllm.algorithms.config import ConditionalISConfig
from inference_scaling.arllm.config import SamplingConfig
from inference_scaling.arllm.types import AutoregressiveBackend, GenerationRequest, TokenSequence
from inference_scaling.shared.rng import SeedStream
from inference_scaling.shared.sampling.conditional_is import (
    CandidateSummary,
    ConditionalISResult,
    ConditionalISStep,
    RolloutEvaluation,
    RolloutSummary,
    calibrate_pool_temperature,
    select_categorical_cis,
    weigh,
)
from inference_scaling.shared.types import TokenBatchReward


@dataclass(frozen=True, slots=True)
class RetainedSequence:
    """Selected complete sequence; no older candidate pools."""

    token_ids: TokenSequence = ()
    reward: float = 0.0
    fixed: int = 0
    finish_reason: str = "stop"


@dataclass(frozen=True, kw_only=True)
class ConditionalISAdapter:
    backend: AutoregressiveBackend
    prompt: TokenSequence
    config: ConditionalISConfig
    sampling: SamplingConfig
    reward: TokenBatchReward
    # A cached prefix proxy; None means no usable observation, never a model rescore.
    prefix_reward: Callable[[TokenSequence, TokenSequence], float | None] | None = None

    @property
    def initial_state(self) -> RetainedSequence:
        return RetainedSequence()

    def is_terminal(self, state: RetainedSequence) -> bool:
        return bool(state.token_ids) and state.fixed >= len(state.token_ids)

    def step(
        self,
        state: RetainedSequence,
        step_index: int,
        seeds: SeedStream,
        *,
        block_width: int | None = None,
        candidate_count: int | None = None,
        rollout_count: int | None = None,
        is_final: bool = False,
    ) -> tuple[ConditionalISStep, RetainedSequence]:
        """Run one single-chain IS stage and return ``(step_record, next_state)``."""
        if self.is_terminal(state):
            raise ValueError("cannot advance a terminal generation state")
        m = self.config.candidate_count if candidate_count is None else candidate_count
        k_plan = self.config.rollout_count if rollout_count is None else rollout_count
        rem = self.config.total_length - state.fixed
        width = rem if is_final else min(
            self.config.stage0_block_size if block_width is None else block_width,
            rem,
        )
        candidates, forward_slots, sources, evaluations, eligible = evaluate_candidates(
            self,
            state,
            step_index,
            seeds,
            block_width=width,
            candidate_count=m,
            rollout_count=k_plan,
            is_final=is_final,
        )
        carried = bool(state.token_ids)
        selected, kept = select_categorical_cis(
            candidates, seeds, "conditional_is", step_index, eligible_indices=eligible,
        )
        candidate = candidates[selected]
        completion = candidate.rollouts[kept]
        record = ConditionalISStep(
            state.fixed,
            candidates,
            selected,
            kept,
            carried,
            evaluations,
            forward_slots,
            (width, m, k_plan),
            sources,
        )
        fixed = state.token_ids[:state.fixed] + candidate.token_ids
        full_tokens = fixed + completion.token_ids
        eos_id = self.sampling.eos_token_id
        finish_reason = (
            "eos" if (full_tokens and eos_id is not None and full_tokens[-1] == eos_id)
            else "length" if len(full_tokens) >= self.config.total_length
            else "stop"
        )
        updated = RetainedSequence(full_tokens, completion.reward, len(fixed), finish_reason)
        retain = getattr(self.backend, "retain_statistics", None)
        if retain is not None:
            retain(self.prompt, updated.token_ids)
        return record, updated


def _align_up(value: int, quantum: int) -> int:
    if quantum <= 1:
        return max(1, value)
    return max(quantum, ((value + quantum - 1) // quantum) * quantum)


def _pool_stats(
    seqs: Sequence[TokenSequence],
    log_weights: Sequence[float],
    reasons: Sequence[str],
    fixed_len: int,
) -> tuple[float | None, int | None]:
    """Return ``(normalized_dispersion, median_remaining_len)`` over the eligible pool.

    Normalized dispersion ``(1 - ESS / n) / (1 - 1 / n)`` lies in ``[0, 1]``
    independently of pool size ``n >= 2`` and should be evaluated on
    uncalibrated log-weights ``r / tau`` so ESS temperature calibration does
    not mask genuinely converged pools.
    """
    pool_idx = eligible_candidate_indices(reasons)
    rems = [len(seqs[i]) - fixed_len for i in pool_idx if len(seqs[i]) > fixed_len]
    if not rems:
        rems = [len(seq) - fixed_len for seq in seqs if len(seq) > fixed_len]
    med_rem = int(round(median(rems))) if rems else None
    n = len(pool_idx)
    if n < 2:
        return None, med_rem
    lws = [log_weights[i] for i in pool_idx]
    peak = max(lws)
    if not isfinite(peak):
        return None, med_rem
    ws = [exp(val - peak) for val in lws]
    mean_w = fsum(ws) / n
    sec_w = fsum(w * w for w in ws) / n
    if sec_w <= 0.0:
        return 0.0, med_rem
    raw_disp = 1.0 - (mean_w * mean_w) / sec_w
    max_disp = 1.0 - 1.0 / n
    return max(0.0, min(1.0, raw_disp / max_disp)), med_rem


def _unused_observations(
    record: ConditionalISStep,
    fixed_len: int,
    *,
    exclude_indices: set[int] | None = None,
) -> tuple[float | None, int | None]:
    """Return ``(dispersion, median_unused_remaining_len)`` from unused candidate groups."""
    excluded = {record.selected_index} if exclude_indices is None else exclude_indices
    unused_weights: list[list[float]] = []
    unused_rems: list[int] = []
    for index, candidate in enumerate(record.candidates):
        if index in excluded or not candidate.rollouts:
            continue
        unused_weights.append([leaf.log_weight for leaf in candidate.rollouts])
        cand_len = candidate.token_count if isinstance(candidate, CandidateSummary) else len(candidate.token_ids)
        for leaf in candidate.rollouts:
            leaf_len = leaf.token_count if isinstance(leaf, RolloutSummary) else len(leaf.token_ids)
            obs_rem = record.generated_length_before + cand_len + leaf_len - fixed_len
            if obs_rem > 0:
                unused_rems.append(obs_rem)

    median_rem = int(round(median(unused_rems))) if unused_rems else None
    if len(unused_weights) < 2:
        return None, median_rem
    peak = max(value for group in unused_weights for value in group)
    if not isfinite(peak):
        return None, median_rem
    means = [fsum(exp(value - peak) for value in group) / len(group) for group in unused_weights]
    seconds = [fsum(exp(2.0 * (value - peak)) for value in group) / len(group) for group in unused_weights]
    mean = fsum(means) / len(unused_weights)
    second = fsum(seconds) / len(unused_weights)
    if second <= 0.0:
        return 0.0, median_rem
    return max(0.0, min(1.0, 1.0 - mean * mean / second)), median_rem


def _snap_block_width(raw_block: int, target_rem: int, quantum: int, rem_total: int) -> tuple[int, bool]:
    """Snap an intermediate geometric block width to hardware KV-page granularity."""
    if quantum < 64:
        clamped = max(1, min(raw_block, rem_total))
        return clamped, clamped >= rem_total
    if target_rem <= quantum:
        return rem_total, True
    half_q = max(1, quantum // 2)
    if raw_block >= quantum:
        snapped = max(quantum, int(round(raw_block / quantum)) * quantum)
    else:
        snapped = half_q
    if snapped >= rem_total:
        return rem_total, True
    return snapped, False


def _next_stage_plan(
    config: ConditionalISConfig,
    *,
    next_step: int,
    fixed_len: int,
    retained_len: int,
    dispersion: float | None,
    observed_rem: int | None,
) -> tuple[int, int, int, bool] | None:
    """Return ``(block_width, fresh_count, rollout_count, is_final)`` or ``None`` to early-stop."""
    rem_total = config.total_length - fixed_len
    rem_stages = config.stages - next_step
    if rem_stages <= 0 or rem_total <= 0 or retained_len <= fixed_len:
        return None

    rem_retained = retained_len - fixed_len
    if rem_stages == 1:
        next_block, is_final = rem_total, True
    else:
        target_rem = observed_rem if (observed_rem is not None and observed_rem > 0) else rem_retained
        geom_denom = (2 ** rem_stages) - 1
        raw_block = max(1, int(round(target_rem / geom_denom)))
        next_block, is_final = _snap_block_width(raw_block, target_rem, config.stage0_block_size, rem_total)

    disp = 0.5 if dispersion is None else dispersion
    min_disp = config.escalation_min_dispersion
    if dispersion is not None and dispersion < min_disp and (is_final or rem_retained <= next_block):
        return None

    max_fresh = max(1, config.candidate_count - 1)
    if config.final_pool_limit is not None:
        max_fresh = min(max_fresh, config.final_pool_limit)
    fresh = 1 if (dispersion is not None and dispersion < min_disp) else min(max_fresh, max(1, ceil(max_fresh * disp)))
    next_k = 1 if is_final else max(1, ceil(config.rollout_count / (2 ** next_step)))
    return next_block, fresh, next_k, is_final


def _run_exact_rollout_cis(
    adapter: ConditionalISAdapter,
    config: ConditionalISConfig,
    seeds: SeedStream,
    *,
    deadline: float | None = None,
    on_commit: Callable[[TokenSequence], None] | None = None,
) -> ConditionalISResult:
    """Left-shifted Exact-Rollout Conditional IS for ``config.rollout_count == 1``.

    Stage 0 samples ``M`` full trajectories in parallel and selects a winner via
    clean-termination-prioritized, ESS-calibrated exact Categorical IS. When
    ``stages >= 2`` and the selected trajectory exceeds the stage-scaled
    remaining-length gate with non-trivial reward dispersion, subsequent stages
    commit an observed-length-adaptive geometric prefix and branch decaying
    fresh suffix rollouts in parallel while reusing the retained trajectory at
    zero extra compute.
    """
    backend = adapter.backend
    prompt = adapter.prompt
    policy = adapter.sampling
    m = config.candidate_count
    stages = config.stages
    tau = config.reward_temperature
    total_len = config.total_length
    eos_id = policy.eos_token_id
    retain = getattr(backend, "retain_statistics", None)

    steps: list[ConditionalISStep] = []
    total_slots = 0
    slots_measured = True
    stopped_by_deadline = False
    published_len = 0

    def _select_pool(
        seqs: list[TokenSequence],
        rews: list[float],
        reasons: list[str],
        fixed_len: int,
        step_idx: int,
    ) -> tuple[int, list[float], tuple, list[int]]:
        eligible = eligible_candidate_indices(reasons)
        tau_eff = (
            calibrate_pool_temperature([[rews[i]] for i in eligible], tau)
            if len(eligible) >= 2
            else tau
        )
        lws = [r / tau_eff for r in rews]
        cands = weigh(
            [seq[fixed_len:] for seq in seqs],
            [[RolloutEvaluation((), rews[i], lws[i])] for i in range(len(seqs))],
        )
        win_idx, _ = select_categorical_cis(
            cands, seeds, "conditional_is", step_idx, eligible_indices=eligible,
        )
        return win_idx, lws, cands, eligible

    # --- Stage 0: Pure parallel full-trajectory rollouts ---
    reqs0 = [
        GenerationRequest(
            prompt,
            total_len,
            policy,
            seeds.derive("conditional_is", 0, "candidate", i),
            f"conditional-is:step:0:candidate:{i}",
            intermediate_events=False,
            phase="rollout",
        )
        for i in range(m)
    ]
    samples0 = sample_parallel(
        backend,
        reqs0,
        phase="rollout",
        straggler_quorum=config.straggler_quorum,
        straggler_grace=config.straggler_grace,
        straggler_min_tokens=config.straggler_min_tokens,
    )
    min_expected0 = (
        max(2, int(m * config.straggler_quorum))
        if (
            bool(getattr(backend, "supports_streaming_generation", False))
            and config.straggler_quorum is not None
            and 0.0 < config.straggler_quorum < 1.0
            and m >= 3
            and total_len > config.straggler_min_tokens
        )
        else m
    )
    if len(samples0) < min_expected0 or len(samples0) > m:
        raise RuntimeError("backend returned an invalid sample count")
    if len(samples0) < m:
        slots_measured = False
    seqs0: list[TokenSequence] = []
    reasons0: list[str] = []
    stage0_slots = 0
    for smp in samples0:
        if not smp.token_ids:
            raise RuntimeError("generation produced an empty sequence")
        if len(smp.token_ids) > total_len:
            raise RuntimeError("generation exceeded its length limit")
        seqs0.append(tuple(smp.token_ids))
        reasons0.append(str(smp.finish_reason))
        if smp.forward_token_slots is None:
            slots_measured = False
        else:
            stage0_slots += smp.forward_token_slots
    if slots_measured:
        total_slots += stage0_slots

    n0 = len(seqs0)
    rews0 = [float(val) for val in adapter.reward(prompt, seqs0)]
    if len(rews0) != n0 or any(not isfinite(val) for val in rews0):
        raise ValueError("reward must return one finite value per completion")

    win0, lws0, cands0, eligible0 = _select_pool(seqs0, rews0, reasons0, 0, 0)
    sources0 = tuple(eligible0) if len(eligible0) < n0 else None
    steps.append(ConditionalISStep(
        0, cands0, win0, 0, False, n0, stage0_slots if slots_measured else None,
        (total_len, m, 1), sources0,
    ).compact())
    retained = RetainedSequence(seqs0[win0], rews0[win0], 0, reasons0[win0])
    if retain is not None and retained.token_ids:
        retain(prompt, retained.token_ids)

    disp, med_rem = _pool_stats(seqs0, [r / tau for r in rews0], reasons0, 0)

    # --- Progressive single-chain suffix refinement stages s = 1 .. stages - 1 ---
    for s in range(1, stages):
        if deadline is not None and time.monotonic() >= deadline:
            stopped_by_deadline = True
            break
        rem_retained = len(retained.token_ids) - retained.fixed
        if rem_retained <= 0:
            break

        if total_len >= 2048:
            stage_min_rem = 1024 * (2 ** (s - 1))
            quantum = 16
            min_tail = 64
        else:
            stage_min_rem = max(2, config.stage0_block_size)
            quantum = 16 if total_len >= 64 else 1
            min_tail = min(16, max(1, rem_retained // 4)) if total_len >= 64 else 1

        if rem_retained < stage_min_rem:
            break
        if disp is not None and disp < config.escalation_min_dispersion:
            break

        rem_stages = stages - s
        target_rem = med_rem if (med_rem is not None and med_rem >= stage_min_rem) else rem_retained
        raw_commit = max(quantum, int(round(target_rem / (2 ** rem_stages))))
        commit_w = _align_up(raw_commit, quantum)
        if commit_w >= rem_retained - min_tail:
            commit_w = _align_up(max(quantum, rem_retained // 2), quantum)
        if commit_w < quantum or commit_w >= rem_retained:
            break

        new_fixed = min(len(retained.token_ids), retained.fixed + commit_w)
        if new_fixed >= len(retained.token_ids) or new_fixed >= total_len:
            break
        retained = replace(retained, fixed=new_fixed)
        if on_commit is not None and new_fixed > published_len:
            published_len = new_fixed
            on_commit(retained.token_ids[:new_fixed])

        eff_disp = 0.5 if disp is None else disp
        max_fresh = min(max(1, m - 1), max(1, m // 2))
        if s >= 2:
            max_fresh = max(1, ceil(max_fresh / (2 ** (s - 1))))
        if config.final_pool_limit is not None:
            max_fresh = min(max_fresh, config.final_pool_limit)
        fresh_total = min(max_fresh, max(1, ceil(max_fresh * eff_disp)))

        fixed_prefix = retained.token_ids[:new_fixed]
        rem_budget = total_len - new_fixed
        reqs_s = [
            GenerationRequest(
                prompt + fixed_prefix,
                rem_budget,
                policy,
                seeds.derive("conditional_is", s, "candidate", 1 + f_i),
                f"conditional-is:step:{s}:candidate:{1 + f_i}",
                intermediate_events=False,
                phase="rollout",
            )
            for f_i in range(fresh_total)
        ]
        seed_clean = (
            (len(retained.token_ids) - new_fixed,)
            if retained.finish_reason not in {"loop", "length"}
            else ()
        )
        samples_s = sample_parallel(
            backend,
            reqs_s,
            phase="rollout",
            straggler_quorum=config.straggler_quorum,
            straggler_grace=config.straggler_grace,
            straggler_min_tokens=config.straggler_min_tokens,
            seed_clean_lengths=seed_clean,
        )
        pool_s = fresh_total + len(seed_clean)
        min_expected_s = (
            max(1, max(2, int(pool_s * config.straggler_quorum)) - len(seed_clean))
            if (
                bool(getattr(backend, "supports_streaming_generation", False))
                and config.straggler_quorum is not None
                and 0.0 < config.straggler_quorum < 1.0
                and fresh_total >= 2
                and rem_budget > config.straggler_min_tokens
                and max(2, int(pool_s * config.straggler_quorum)) < pool_s
            )
            else fresh_total
        )
        if len(samples_s) < min_expected_s or len(samples_s) > fresh_total:
            raise RuntimeError("backend returned an invalid sample count")
        stage_slots = 0
        stage_measured = len(samples_s) == fresh_total
        if not stage_measured:
            slots_measured = False
        fresh_seqs: list[TokenSequence] = []
        fresh_reasons: list[str] = []
        for smp in samples_s:
            if not smp.token_ids:
                raise RuntimeError("generation produced an empty sequence")
            if len(smp.token_ids) > rem_budget:
                raise RuntimeError("generation exceeded its length limit")
            fresh_seqs.append(fixed_prefix + tuple(smp.token_ids))
            fresh_reasons.append(str(smp.finish_reason))
            if smp.forward_token_slots is None:
                stage_measured = False
                slots_measured = False
            else:
                stage_slots += smp.forward_token_slots
        if stage_measured:
            total_slots += stage_slots

        n_fresh = len(fresh_seqs)
        fresh_rews = [float(val) for val in adapter.reward(prompt, fresh_seqs)]
        if len(fresh_rews) != n_fresh or any(not isfinite(val) for val in fresh_rews):
            raise ValueError("reward must return one finite value per completion")

        joint_seqs = [retained.token_ids, *fresh_seqs]
        joint_rews = [retained.reward, *fresh_rews]
        joint_reasons = [retained.finish_reason, *fresh_reasons]
        win_s, lws_s, cands_s, eligible_s = _select_pool(joint_seqs, joint_rews, joint_reasons, new_fixed, s)
        sources_s = tuple(eligible_s) if len(eligible_s) < len(joint_seqs) else None
        steps.append(ConditionalISStep(
            new_fixed, cands_s, win_s, 0, True, n_fresh,
            stage_slots if stage_measured else None,
            (commit_w, 1 + fresh_total, 1), sources_s,
        ).compact())
        retained = RetainedSequence(joint_seqs[win_s], joint_rews[win_s], new_fixed, joint_reasons[win_s])
        if retain is not None and retained.token_ids:
            retain(prompt, retained.token_ids)
        disp, med_rem = _pool_stats(joint_seqs, [r / tau for r in joint_rews], joint_reasons, new_fixed)

    win_tokens = retained.token_ids
    if on_commit is not None and len(win_tokens) > published_len:
        on_commit(win_tokens)
    reason = (
        "deadline" if stopped_by_deadline
        else "loop" if retained.finish_reason == "loop"
        else "eos" if (win_tokens and eos_id is not None and win_tokens[-1] == eos_id)
        else "length" if len(win_tokens) >= total_len
        else "stop"
    )
    return ConditionalISResult(prompt, win_tokens, tuple(steps), (total_slots if slots_measured else None), reason)


def run_conditional_is(
    backend: AutoregressiveBackend,
    prompt: TokenSequence,
    config: ConditionalISConfig,
    reward: TokenBatchReward,
    seeds: SeedStream,
    *,
    sampling: SamplingConfig | None = None,
    deadline: float | None = None,
    prefix_reward: Callable[[TokenSequence, TokenSequence], float | None] | None = None,
    on_commit: Callable[[TokenSequence], None] | None = None,
) -> ConditionalISResult:
    """Run Left-shifted Exact-Rollout Conditional IS and return the chosen sequence.

    Reports only irrevocable committed prefixes to ``on_commit``. Deadlines are
    checked strictly between stages, never mid-tree.
    """
    adapter = ConditionalISAdapter(
        backend=backend,
        prompt=prompt,
        config=config,
        sampling=sampling or SamplingConfig(),
        reward=reward,
        prefix_reward=prefix_reward,
    )
    if config.rollout_count == 1:
        return _run_exact_rollout_cis(adapter, config, seeds, deadline=deadline, on_commit=on_commit)

    state = adapter.initial_state
    steps: list[ConditionalISStep] = []
    stopped_by_deadline = False

    stage0_final = config.stages == 1 or config.stage0_block_size >= config.total_length
    record, state = adapter.step(
        state, 0, seeds,
        block_width=config.stage0_block_size,
        candidate_count=config.candidate_count,
        rollout_count=config.rollout_count,
        is_final=stage0_final,
    )
    if on_commit is not None:
        on_commit(state.token_ids[:state.fixed])
    dispersion, observed_rem = _unused_observations(record, state.fixed)
    steps.append(record.compact())
    del record

    while not adapter.is_terminal(state):
        if deadline is not None and time.monotonic() >= deadline:
            stopped_by_deadline = True
            break
        next_step = len(steps)
        plan = _next_stage_plan(
            config,
            next_step=next_step,
            fixed_len=state.fixed,
            retained_len=len(state.token_ids),
            dispersion=dispersion,
            observed_rem=observed_rem,
        )
        if plan is None:
            state = replace(state, fixed=len(state.token_ids))
            if on_commit is not None:
                on_commit(state.token_ids)
            break
        next_block, fresh, next_k, is_final = plan
        record, state = adapter.step(
            state,
            next_step,
            seeds,
            block_width=next_block,
            candidate_count=1 + fresh,
            rollout_count=next_k,
            is_final=is_final,
        )
        if on_commit is not None:
            on_commit(state.token_ids[:state.fixed])
        dispersion, observed_rem = _unused_observations(record, state.fixed)
        steps.append(record.compact())
        del record

    if on_commit is not None and state.fixed < len(state.token_ids):
        on_commit(state.token_ids)
    forward_slots = None if any(step.forward_token_slots is None for step in steps) else sum(
        step.forward_token_slots or 0 for step in steps
    )
    reason = (
        "deadline" if stopped_by_deadline or not adapter.is_terminal(state)
        else "loop" if state.finish_reason == "loop"
        else "eos" if (state.token_ids and adapter.sampling.eos_token_id is not None and state.token_ids[-1] == adapter.sampling.eos_token_id)
        else "length" if len(state.token_ids) >= config.total_length
        else "stop"
    )
    return ConditionalISResult(adapter.prompt, state.token_ids, tuple(steps), forward_slots, reason)


__all__ = ["ConditionalISAdapter", "RetainedSequence", "run_conditional_is"]
