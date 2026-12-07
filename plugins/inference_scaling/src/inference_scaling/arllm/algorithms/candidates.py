"""Exact-rollout parallel sampling and single-chain candidate-tree evaluation.

Parallel streaming rollouts optionally apply reward-agnostic Soft Cap straggler
bounding (clean-completion quorum + grace cap) to release KV cache on extreme
tail outliers while preserving close completions. Degenerate verbatim
repetition loops are aborted cleanly by the backend with ``finish_reason="loop"``,
and candidate selection applies reward-agnostic clean-termination priority with
scale-safe ESS temperature calibration.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from math import ceil, isfinite
from typing import TYPE_CHECKING, NamedTuple

from inference_scaling.arllm.backends.scheduling import GenerationSession, SampleBuffer
from inference_scaling.arllm.backends.streaming import BatchGenerationSession
from inference_scaling.arllm.types import AutoregressiveBackend, GenerationRequest, SequenceSample
from inference_scaling.shared.rng import SeedStream
from inference_scaling.shared.sampling.conditional_is import (
    RolloutEvaluation,
    calibrate_pool_temperature,
    weigh,
)

if TYPE_CHECKING:
    from inference_scaling.arllm.algorithms.conditional_is import ConditionalISAdapter, RetainedSequence


class Block(NamedTuple):
    token_ids: tuple[int, ...]
    finish_reason: str


def eligible_candidate_indices(reasons: Sequence[str]) -> list[int]:
    """Reward-agnostic clean-termination priority over candidate finish reasons.

    Prefers candidates that terminated naturally (neither ``"loop"`` nor
    context-truncated ``"length"``); if none finished cleanly, falls back to
    non-loop trajectories, and finally to all candidates.
    """
    clean = [idx for idx, reason in enumerate(reasons) if reason not in {"loop", "length"}]
    if clean:
        return clean
    non_loop = [idx for idx, reason in enumerate(reasons) if reason != "loop"]
    return non_loop if non_loop else list(range(len(reasons)))


def sample_parallel(
    backend: AutoregressiveBackend,
    requests: Sequence[GenerationRequest],
    *,
    phase: str = "rollout",
    straggler_quorum: float | None = None,
    straggler_grace: float = 1.15,
    straggler_min_tokens: int = 256,
    seed_clean_lengths: Sequence[int] = (),
) -> list[SequenceSample]:
    """Execute independent generation requests in parallel over batch or streaming backends.

    On streaming-capable backends (e.g. ``AsyncVLLMBackend`` with rollout
    scheduling enabled), submits all requests in one sealed generation session
    so first-token prefill release, multi-token scope boundaries, and backend
    loop-guard telemetry operate natively.

    When ``straggler_quorum`` is set in ``(0, 1)`` on a streaming backend with
    ``max_new_tokens > straggler_min_tokens`` and quorum ``q < pool_size``,
    enables Soft Cap straggler bounding: once ``q`` clean completions arrive
    (including any ``seed_clean_lengths`` from a retained trajectory, with at
    least one fresh completion), remaining active stragglers reaching
    ``max(straggler_min_tokens, ceil(L_(q) * straggler_grace))`` tokens are
    cancelled cleanly via ``session.stop`` to free KV cache and cut tail latency.
    """
    if not requests:
        return []
    if not bool(getattr(backend, "supports_streaming_generation", False)):
        return list(backend.sample_batch(requests))

    pool_size = len(requests) + len(seed_clean_lengths)
    quorum = (
        max(2, int(pool_size * straggler_quorum))
        if (straggler_quorum is not None and 0.0 < straggler_quorum < 1.0)
        else pool_size
    )
    max_budget = max(req.max_new_tokens for req in requests)
    use_soft_cap = quorum < pool_size and len(requests) >= 2 and max_budget > straggler_min_tokens
    active_requests = (
        [req if req.intermediate_events else replace(req, intermediate_events=True) for req in requests]
        if use_soft_cap
        else list(requests)
    )

    session: GenerationSession = getattr(backend, "open_generation_session")()
    buffers: dict[str, SampleBuffer] = {req.request_id: SampleBuffer() for req in active_requests}
    submitted: dict[str, GenerationRequest] = {req.request_id: req for req in active_requests}
    finished: set[str] = set()
    aborted: set[str] = set()
    clean_lengths: list[int] = [int(length) for length in seed_clean_lengths if length > 0]
    soft_cap: int | None = None
    try:
        session.submit(active_requests, phase=phase, checkpoint=None)
        session.seal()
        while len(finished) + len(aborted) < len(active_requests):
            event = session.next_event()
            sample = event.delta
            key = sample.request_id
            if key in aborted:
                continue
            if key not in submitted or key in finished:
                raise RuntimeError("stream returned an unknown or completed request")
            job = submitted[key]
            if (
                sample.prefix != job.prefix
                or sample.model_id != backend.model_id
                or sample.policy_id != job.sampling.policy_id
            ):
                raise RuntimeError("stream changed the requested base policy or prefix")
            buf = buffers[key]
            buf.append(sample)
            if len(buf.tokens) > job.max_new_tokens:
                raise RuntimeError("stream exceeded its generation limit")
            if event.finished:
                if not buf.tokens:
                    raise RuntimeError("generation produced an empty sequence")
                if sample.finish_reason == "length" and len(buf.tokens) != job.max_new_tokens:
                    raise RuntimeError("generation ended before its length limit without a stop")
                finished.add(key)
                if use_soft_cap and sample.finish_reason not in {"loop", "length"}:
                    clean_lengths.append(len(buf.tokens))
                    if soft_cap is None and len(clean_lengths) >= quorum:
                        q_len = sorted(clean_lengths)[quorum - 1]
                        soft_cap = max(straggler_min_tokens, ceil(q_len * straggler_grace))
                        for other_req in active_requests:
                            other = other_req.request_id
                            if other not in finished and other not in aborted and len(buffers[other].tokens) >= soft_cap:
                                session.stop(other)
                                aborted.add(other)
            elif soft_cap is not None and len(buf.tokens) >= soft_cap:
                session.stop(key)
                aborted.add(key)
        return [buffers[req.request_id].sample() for req in active_requests if req.request_id in finished]
    finally:
        session.close()


def evaluate_candidates(
    adapter: ConditionalISAdapter,
    state: RetainedSequence,
    step: int,
    seeds: SeedStream,
    *,
    block_width: int | None = None,
    candidate_count: int | None = None,
    rollout_count: int | None = None,
    is_final: bool = False,
):
    """Evaluate one single-chain candidate tree (used by ``ConditionalISAdapter.step`` and ``K >= 2``).

    Returns ``(candidates, forward_slots, sources, evaluations, eligible_indices)``.
    """
    config, prompt = adapter.config, adapter.prompt
    m = config.candidate_count if candidate_count is None else candidate_count
    k_plan = config.rollout_count if rollout_count is None else rollout_count
    fixed = state.token_ids[:state.fixed]
    remaining = config.total_length - state.fixed
    width = remaining if is_final else min(
        config.stage0_block_size if block_width is None else block_width,
        remaining,
    )
    selective_k = k_plan > 1 and m > 1 and width < remaining and not is_final

    blocks: list[Block | None] = [None] * m
    leaves: list[dict[int, RolloutEvaluation]] = [{} for _ in range(m)]
    leaf_reasons: list[dict[int, str]] = [{} for _ in range(m)]
    planned_rollouts: list[int | None] = [None] * m
    routes: dict[str, tuple[int, int, bool]] = {}
    buffers: dict[str, list[int]] = {}
    submitted: dict[str, GenerationRequest] = {}
    finished: set[str] = set()
    evaluations = 0
    pending: dict[tuple[int, int], tuple[int, ...]] = {}

    streaming = bool(getattr(adapter.backend, "supports_streaming_generation", False))
    need_intermediate = k_plan > 1 and width < remaining
    session: GenerationSession = (
        getattr(adapter.backend, "open_generation_session")() if streaming else BatchGenerationSession(adapter.backend)
    )
    siblings_dispatched = not selective_k

    def request(index: int, rollout: int, prefix: tuple[int, ...], length: int, *, root: bool = False):
        stem = f"conditional-is:step:{step}:candidate:{index}"
        seed = (
            seeds.derive("conditional_is", step, "candidate", index)
            if root
            else seeds.derive("conditional_is", step, "candidate", index, "rollout", rollout)
        )
        key = stem if root else f"{stem}:rollout:{rollout}"
        routes[key] = (index, rollout, root)
        buffers[key] = []
        job = GenerationRequest(
            prompt + fixed + prefix,
            length,
            adapter.sampling,
            seed,
            key,
            intermediate_events=need_intermediate,
            phase="prefix" if (root and k_plan > 1 and width < remaining) else "rollout",
        )
        submitted[key] = job
        return job

    def branch(index: int, *, count: int | None = None) -> None:
        blk = blocks[index]
        assert blk is not None
        length = remaining - len(blk.token_ids)
        target_k = k_plan if count is None else count
        if blk.finish_reason != "length" or length <= 0 or target_k <= 1:
            planned_rollouts[index] = 1
            return
        planned_rollouts[index] = target_k
        jobs = [request(index, k, blk.token_ids, length) for k in range(1, target_k)]
        if jobs:
            session.submit(jobs, phase="rollout")

    def dispatch_selective_siblings() -> None:
        """Assign K rollouts to the top ceil(active/2) prefixes and 1 to the rest."""
        nonlocal siblings_dispatched
        if siblings_dispatched:
            return
        active = [
            idx for idx, blk in enumerate(blocks)
            if blk is not None and blk.finish_reason == "length" and len(blk.token_ids) < remaining
        ]
        for idx, blk in enumerate(blocks):
            if blk is not None and idx not in active:
                planned_rollouts[idx] = 1
        top_set: set[int]
        if len(active) > 1 and adapter.prefix_reward is not None:
            scored_prefixes: list[tuple[float, int]] = []
            for idx in active:
                blk = blocks[idx]
                assert blk is not None
                val = adapter.prefix_reward(prompt, fixed + blk.token_ids)
                if val is None or not isfinite(val):
                    scored_prefixes.clear()
                    break
                scored_prefixes.append((float(val), idx))
            if scored_prefixes:
                keep_count = max(1, ceil(len(active) / 2))
                scored_prefixes.sort(key=lambda item: (-item[0], item[1]))
                top_set = {idx for _, idx in scored_prefixes[:keep_count]}
            else:
                top_set = set(active)
        else:
            top_set = set(active)
        for idx in active:
            branch(idx, count=k_plan if idx in top_set else 1)
        siblings_dispatched = True

    def score(items: list[tuple[int, int, tuple[int, ...]]]) -> None:
        nonlocal evaluations
        values = tuple(adapter.reward(prompt, [
            fixed + blocks[index].token_ids + suffix  # type: ignore[union-attr]
            for index, _, suffix in items
        ]))
        if len(values) != len(items) or any(not isfinite(float(value)) for value in values):
            raise ValueError("reward must return one finite value per completion")
        for (index, rollout, suffix), value in zip(items, values, strict=True):
            fval = float(value)
            leaves[index][rollout] = RolloutEvaluation(suffix, fval, fval / config.reward_temperature)
        evaluations += len(items)

    def evaluate(index: int, rollout: int, suffix: tuple[int, ...]) -> None:
        if not streaming:
            pending[index, rollout] = suffix
            return
        score([(index, rollout, suffix)])

    def expected(index: int, blk: Block | None) -> int:
        planned = planned_rollouts[index]
        if planned is not None:
            return planned
        if blk is None:
            return k_plan if width < remaining else 1
        return k_plan if blk.finish_reason == "length" and len(blk.token_ids) < remaining else 1

    try:
        carried = int(bool(state.token_ids))
        slots = 0
        measured = True
        if carried:
            end = state.fixed + width
            carried_block = Block(state.token_ids[state.fixed:end], "length" if end < len(state.token_ids) else "stop")
            blocks[0] = carried_block
            leaves[0][0] = RolloutEvaluation(state.token_ids[end:], state.reward, state.reward / config.reward_temperature)
            leaf_reasons[0][0] = state.finish_reason
            planned_rollouts[0] = 1 if carried_block.finish_reason != "length" or end >= len(state.token_ids) else k_plan

        roots = [request(index, 0, (), remaining, root=True) for index in range(carried, m)]
        if roots:
            checkpoint = width if k_plan > 1 and width < remaining else None
            root_phase = "prefix" if checkpoint is not None else "rollout"
            session.submit(roots, phase=root_phase, checkpoint=checkpoint)
        if not selective_k:
            for index in range(carried):
                branch(index)
        elif not roots:
            dispatch_selective_siblings()
        sealed = k_plan == 1 or width >= remaining
        if sealed:
            session.seal()

        while len(finished) < len(routes):
            if not sealed and siblings_dispatched and all(blk is not None for blk in blocks):
                session.seal()
                sealed = True
            event = session.next_event()
            sample = event.delta
            key = sample.request_id
            if key not in routes or key in finished:
                raise RuntimeError("stream returned an unknown or completed request")
            job = submitted[key]
            if (
                sample.prefix != job.prefix
                or sample.model_id != adapter.backend.model_id
                or sample.policy_id != job.sampling.policy_id
            ):
                raise RuntimeError("stream changed the requested base policy or prefix")
            index, rollout, root = routes[key]
            tokens = buffers[key]
            tokens.extend(sample.token_ids)
            if len(tokens) > job.max_new_tokens:
                raise RuntimeError("stream exceeded its generation limit")

            if event.finished:
                if not tokens:
                    raise RuntimeError("generation produced an empty sequence")
                if sample.finish_reason == "length" and len(tokens) != job.max_new_tokens:
                    raise RuntimeError("generation ended before its length limit without a stop")
                finished.add(key)
                if sample.forward_token_slots is None:
                    measured = False
                else:
                    slots += sample.forward_token_slots

            if root and blocks[index] is None and (len(tokens) >= width or event.finished):
                terminal = event.finished and len(tokens) <= width
                blk_reason = str(sample.finish_reason) if terminal else "length"
                blocks[index] = Block(tuple(tokens[:width]), blk_reason)
                if selective_k:
                    if all(blk is not None for blk in blocks):
                        dispatch_selective_siblings()
                else:
                    branch(index)

            if event.finished:
                blk = blocks[index]
                assert blk is not None
                leaf_reasons[index][rollout] = str(sample.finish_reason)
                evaluate(index, rollout, tuple(tokens[len(blk.token_ids):] if root else tokens))
                del buffers[key]

        if pending:
            score([(index, rollout, suffix) for (index, rollout), suffix in sorted(pending.items())])
            pending.clear()

        if any(blk is None for blk in blocks):
            raise RuntimeError("stream omitted a candidate prefix")

        canonical: list[list[RolloutEvaluation]] = []
        canonical_blocks: list[Block] = []
        group_reasons: list[str] = []
        for index, (blk, group, reasons_map) in enumerate(zip(blocks, leaves, leaf_reasons, strict=True)):
            complete = set(group) == set(range(expected(index, blk)))
            if not complete:
                raise RuntimeError("stream omitted a required completion")
            assert blk is not None
            canonical_blocks.append(blk)
            ordered_keys = sorted(group)
            canonical.append([group[k] for k in ordered_keys])
            rsns = [reasons_map.get(k, "stop") for k in ordered_keys]
            if any(r not in {"loop", "length"} for r in rsns):
                group_reasons.append("stop")
            elif any(r != "loop" for r in rsns):
                group_reasons.append("length")
            else:
                group_reasons.append("loop")

        eligible = eligible_candidate_indices(group_reasons)
        if len(eligible) >= 2:
            raw_groups = [[item.reward for item in canonical[i]] for i in eligible]
            tau_eff = calibrate_pool_temperature(raw_groups, config.reward_temperature)
            if tau_eff != config.reward_temperature:
                canonical = [
                    [replace(item, log_weight=item.reward / tau_eff) for item in group]
                    for group in canonical
                ]

        result = weigh([blk.token_ids for blk in canonical_blocks], canonical)
        if len(finished) != len(routes):
            measured = False
        sources = tuple(eligible) if len(eligible) < len(canonical) else None
        return result, (slots if measured else None), sources, evaluations, tuple(eligible)
    finally:
        session.close()


__all__ = ["Block", "eligible_candidate_indices", "evaluate_candidates", "sample_parallel"]
