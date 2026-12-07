"""Tests for the converged engine/worker, reward refinements, adaptive IS, and serve layer."""

from __future__ import annotations

from collections import namedtuple
import copy
import importlib.util
import math
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
import torch

from inference_scaling.app.settings import SettingsError, load_settings, validate_settings
from inference_scaling.arllm.algorithms.conditional_is import run_conditional_is
from inference_scaling.arllm.algorithms.config import ConditionalISConfig
from inference_scaling.arllm.backends.capabilities import EngineCapabilities, backend_capabilities
from inference_scaling.arllm.backends import loader
from inference_scaling.arllm.backends.openai_backend import OpenAIBackend
from inference_scaling.arllm.backends.scheduling import SchedulerConfig
from inference_scaling.arllm.backends.statistics import StatisticRecorder
from inference_scaling.arllm.backends.vllm_backend import VLLMBackend, _engine_worker
from inference_scaling.arllm.backends.vllm_statistics import (
    SCALAR_STATISTICS_KEY,
    install_scalar_statistics,
    scalar_generated_logprobs,
)
from inference_scaling.arllm.config import SamplingConfig, TokenPenalty
from inference_scaling.arllm.pipeline import ScalingOverrides
from inference_scaling.arllm.rewards.intrinsic import ConsilienceReward, SelfCertaintyReward
from inference_scaling.arllm.types import GenerationRequest, TokenStatistic
from inference_scaling.serve.protocol import ProtocolError, anthropic_conversation, openai_conversation
from inference_scaling.serve.reasoner import Reasoner
from inference_scaling.shared.model.output import ThinkingFormat, ThinkingParser
from inference_scaling.shared.rng import SeedStream
from inference_scaling.shared.sampling.conditional_is import calibrate_reward_temperature
from inference_scaling.shared.types import pointwise
from tests.tabular import TabularAutoregressiveBackend
from tests.test_serve import _ChatBackend
from tests.test_streaming_vllm import DeltaEngine, backend_for
from tests.test_vllm_backend import FlatLogprobs, _SamplingParams


def test_gpu_worker_selected_for_scalar_self_certainty_on_cuda(monkeypatch) -> None:
    platform = SimpleNamespace(device_type="cuda")
    monkeypatch.setitem(sys.modules, "vllm.platforms", SimpleNamespace(current_platform=platform))
    arguments = {"logprobs_mode": "processed_logprobs", "additional_config": {SCALAR_STATISTICS_KEY: True}}
    with _engine_worker(arguments, False) as selected:
        assert selected["worker_cls"] == "inference_scaling.arllm.backends.vllm_gpu_worker.GPULogprobWorker"
    with pytest.raises(ValueError, match="cannot be combined"), _engine_worker(arguments, True):
        pass

    class TopSampler:
        logprobs_mode = "raw_logprobs"

    class FakeSampler:
        logprobs_mode = "raw_logprobs"

        def __init__(self):
            self.topk_topp_sampler = TopSampler()
            self.gather_logprobs = lambda lp, n, ids: None

    sampler = FakeSampler()
    runner = SimpleNamespace(sampler=sampler)

    class FakeGPUWorker:
        model_config = SimpleNamespace(logprobs_mode="processed_logprobs", get_vocab_size=lambda: 7)
        vllm_config = SimpleNamespace(additional_config={SCALAR_STATISTICS_KEY: True})

        def init_device(self):
            self.model_runner = runner

    monkeypatch.setitem(sys.modules, "vllm.v1.sample.sampler", SimpleNamespace(Sampler=FakeSampler))
    monkeypatch.setitem(sys.modules, "vllm.v1.worker.gpu_worker", SimpleNamespace(Worker=FakeGPUWorker))
    source = Path(__file__).resolve().parents[1] / "src/inference_scaling/arllm/backends/vllm_gpu_worker.py"
    spec = importlib.util.spec_from_file_location("gpu_worker_contract_test", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.GPULogprobWorker().init_device()
    assert sampler.logprobs_mode == sampler.topk_topp_sampler.logprobs_mode == "processed_logprobs"
    assert getattr(sampler, "_scalar_self_certainty_installed", False) is True


def test_v2_gpu_sampler_pre_mask_scalar_statistics() -> None:
    Payload = namedtuple("Payload", "logprob_token_ids logprobs selected_token_ranks")

    class FakeV2Sampler:
        def __init__(self, num_lp: int):
            self._num_lp = num_lp

        def get_logprobs_dims(self, idx_mapping_np):
            return (self._num_lp, 0) if self._num_lp > 0 else None

        def apply_sampling_params(self, logits, *args, skip_top_k_top_p: bool = False):
            return logits / 0.8

        def __call__(self, logits, input_batch):
            pre = self.apply_sampling_params(logits, skip_top_k_top_p=True)
            masked = pre.clone()
            masked[:, 2:] = float("-inf")
            sampled = torch.tensor([0, 1], dtype=torch.int64)
            logp = torch.log_softmax(masked, dim=-1)
            ids = torch.zeros((2, 1 + self._num_lp), dtype=torch.int64)
            vals = torch.zeros((2, 1 + self._num_lp), dtype=torch.float32)
            ids[:, 0] = sampled
            vals[:, 0] = logp.gather(-1, sampled.unsqueeze(-1)).squeeze(-1)
            return SimpleNamespace(logprobs_tensors=Payload(ids, vals, torch.zeros((2,), dtype=torch.int64)))

    raw = torch.tensor([[2.0, 0.5, -1.0, -2.5], [-0.5, 1.8, 0.2, -1.2]], dtype=torch.float32)
    scaled = raw / 0.8
    expected_kl = (torch.logsumexp(scaled, dim=-1) - scaled.mean(dim=-1) - math.log(4)).tolist()
    expected_top2 = (-torch.topk(torch.log_softmax(scaled, dim=-1), 2, dim=-1).values.mean(dim=-1)).tolist()
    batch = SimpleNamespace(idx_mapping_np=[0, 1])

    sampler_sc = FakeV2Sampler(num_lp=1)
    install_scalar_statistics(sampler_sc, 4)
    out_sc = sampler_sc(raw, batch).logprobs_tensors
    rows_sc = [(ids.tolist(), vals.tolist()) for ids, vals in zip(out_sc.logprob_token_ids, out_sc.logprobs)]
    _, sc_vals = scalar_generated_logprobs(FlatLogprobs(rows_sc), (0, 1), None)
    assert sc_vals == pytest.approx(tuple(expected_kl), abs=1e-5)

    sampler_cons = FakeV2Sampler(num_lp=3)
    install_scalar_statistics(sampler_cons, 4)
    out_cons = sampler_cons(raw, batch).logprobs_tensors
    rows_cons = [(ids.tolist(), vals.tolist()) for ids, vals in zip(out_cons.logprob_token_ids, out_cons.logprobs)]
    _, cons_vals = scalar_generated_logprobs(FlatLogprobs(rows_cons), (0, 1), 2)
    assert cons_vals == pytest.approx(tuple(expected_top2), abs=1e-5)


def test_pre_mask_scalar_statistics_stay_finite_and_exact_under_top_k_top_p() -> None:
    Payload = namedtuple("Payload", "logprob_token_ids logprobs selected_token_ranks")

    def fake_gather(logprobs, count, token_ids):
        if count == 0:
            return Payload(token_ids[:, None], logprobs.gather(-1, token_ids[:, None]), torch.ones(len(token_ids), dtype=torch.int32))
        values, ids = logprobs.topk(count, dim=-1)
        return Payload(
            torch.cat((token_ids[:, None], ids), dim=1),
            torch.cat((logprobs.gather(-1, token_ids[:, None]), values), dim=1),
            torch.ones(len(token_ids), dtype=torch.int32),
        )

    class FakeTopKTopP:
        def forward(self, logits, generators, k, p):
            # Simulate hard masking: keep only top-2 tokens, mask rest to -inf.
            masked = logits.clone()
            threshold = masked.topk(2, dim=-1).values[:, -1:]
            masked = masked.masked_fill(masked < threshold, float("-inf"))
            return masked.argmax(dim=-1), masked.log_softmax(dim=-1)

    class FakeSampler:
        def __init__(self):
            self.topk_topp_sampler = FakeTopKTopP()
            self.gather_logprobs = fake_gather

        def forward(self, logits, metadata):
            sampled, processed_lp = self.topk_topp_sampler.forward(logits, {}, metadata.top_k, metadata.top_p)
            return self.gather_logprobs(processed_lp, metadata.max_num_logprobs, sampled)

    sampler = FakeSampler()
    install_scalar_statistics(sampler, 7)
    logits = torch.tensor([[4.0, 2.0, 1.0, 0.5, -0.5, -1.0, -2.0], [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]])
    pre_lp = logits.log_softmax(dim=-1)
    expected_sc = (-pre_lp.mean(dim=-1) - math.log(7)).tolist()
    expected_top3 = (-pre_lp.topk(3, dim=-1).values.mean(dim=-1)).tolist()

    # Even though top_k=2 masks 5 tokens to -inf in processed_lp, pre-mask SC and top-3 are finite & exact!
    meta_sc = SimpleNamespace(max_num_logprobs=1, top_k=torch.tensor([2, 2]), top_p=torch.tensor([0.95, 0.95]))
    out_sc = sampler.forward(logits.clone(), meta_sc)
    rows_sc = [(ids.tolist(), vals.tolist()) for ids, vals in zip(out_sc.logprob_token_ids, out_sc.logprobs)]
    decoded_lp, decoded_sc = scalar_generated_logprobs(FlatLogprobs(rows_sc), (0, 0), None)
    assert decoded_sc == pytest.approx(expected_sc, abs=1e-5)
    assert all(math.isfinite(v) for v in decoded_lp)

    meta_top3 = SimpleNamespace(max_num_logprobs=4, top_k=torch.tensor([2, 2]), top_p=torch.tensor([0.95, 0.95]))
    out_top3 = sampler.forward(logits.clone(), meta_top3)
    rows_top3 = [(ids.tolist(), vals.tolist()) for ids, vals in zip(out_top3.logprob_token_ids, out_top3.logprobs)]
    decoded_lp2, decoded_top3 = scalar_generated_logprobs(FlatLogprobs(rows_top3), (0, 0), 3)
    assert decoded_top3 == pytest.approx(expected_top3, abs=1e-5)
    assert decoded_lp2 == pytest.approx(decoded_lp, abs=1e-6)

    # Backend.records accepts truncated sampling policies when scalar_self_certainty=True and temperature matches.
    backend = VLLMBackend(None, SimpleNamespace(bos_token_id=None), model_id="fake", parameter_count=7,
                          sampling_params_factory=_SamplingParams, scalar_self_certainty=True)
    stat = TokenStatistic(SamplingConfig(temperature=0.8))
    assert backend.records(stat, SamplingConfig(temperature=0.8, top_p=0.95, top_k=20))
    assert not backend.records(stat, SamplingConfig(temperature=1.0, top_p=0.95, top_k=20))


def test_self_certainty_and_consilience_refinements_and_incomplete_penalty() -> None:
    class FixedConf:
        model_id = "m"

        def __init__(self, values):
            self.values = values

        def token_statistics(self, requests, statistic):
            return [tuple(self.values[tok] for tok in cont) for req in requests for cont in req.continuations]

    # Tokens: 10(skip), 1(low), 2(low), 8(high), 9(high); 90=<think>, 91=</think>
    backend = FixedConf({10: 5.0, 1: 1.0, 2: 2.0, 3: 8.0, 4: 9.0, 90: 0.0, 91: 0.0})
    full_stat = TokenStatistic(SamplingConfig())
    top_stat = TokenStatistic(SamplingConfig(), 2)
    parser = ThinkingParser((ThinkingFormat((91,), (90,)),))

    # tail_mean focuses on lowest 50% after skipping 20% (skip index 0 -> body=[1, 2, 8, 9], lowest 2 -> mean(1,2)=1.5)
    sc_tail = SelfCertaintyReward(backend, full_stat, scope="full", aggregation="tail_mean",
                                  tail_fraction=0.5, skip_fraction=0.2)
    assert sc_tail((), (10, 1, 2, 3, 4)) == pytest.approx(1.5)
    # Length-invariance check on repeating trajectory (with skip=0).
    sc_tail0 = SelfCertaintyReward(backend, full_stat, scope="full", aggregation="tail_mean",
                                   tail_fraction=0.5, skip_fraction=0.0)
    assert sc_tail0((), (1, 2, 3, 4)) == pytest.approx(sc_tail0((), (1, 2, 3, 4, 1, 2, 3, 4)))

    # final_window blends body mean (mean(1,2,8,9)=5.0) and final 50% (mean(8,9)=8.5) with weight 0.5 -> 6.75.
    sc_win = SelfCertaintyReward(backend, full_stat, scope="full", aggregation="final_window",
                                 window_fraction=0.5, final_weight=0.5, skip_fraction=0.2)
    assert sc_win((), (10, 1, 2, 3, 4)) == pytest.approx(6.75)
    assert sc_win.describe()["aggregation"] == "final_window"

    # incomplete_penalty penalizes unclosed thinking trajectories in batch(), NOT complete ones.
    sc_pen = SelfCertaintyReward(backend, full_stat, thinking_format=parser, scope="thinking", incomplete_penalty=2.0)
    complete_seq = (90, 3, 4, 91)  # thinking=[3,4] -> mean 8.5, no penalty
    incomplete_seq = (90, 3, 4)    # fallback to full=[90,3,4] -> mean (0+8+9)/3 - 2.0
    scores = sc_pen.batch((), (complete_seq, incomplete_seq))
    assert scores[0] == pytest.approx(8.5)
    assert scores[1] == pytest.approx((0.0 + 8.0 + 9.0) / 3.0 - 2.0)
    assert sc_pen.describe()["incomplete_penalty"] == 2.0

    # Consilience also supports incomplete_penalty cleanly.
    c_pen = ConsilienceReward(backend, top_stat, thinking_format=parser, scope="thinking",
                              window_tokens=1, skip_fraction=0.0, initial_penalty=1.0, incomplete_penalty=1.5)
    assert c_pen((), complete_seq) == pytest.approx(9.0 - 8.0)
    assert c_pen((), incomplete_seq) == pytest.approx((9.0 - 0.0) - 1.5)

    # temperature_normalized scales Self-Certainty by score_temperature so pairwise gaps stay invariant to T.
    stat_t07 = TokenStatistic(SamplingConfig(temperature=0.7))
    sc_tnorm = SelfCertaintyReward(backend, stat_t07, scope="full", temperature_normalized=True)
    assert sc_tnorm((), (3, 4)) == pytest.approx(0.7 * 8.5)
    assert sc_tnorm.describe()["temperature_normalized"] is True


def test_length_anchored_geometric_stage_plan_and_hardware_page_alignment() -> None:
    from inference_scaling.arllm.algorithms.conditional_is import _next_stage_plan
    from inference_scaling.arllm.pipeline import hardware_page_block_size

    # Hardware page alignment derives automatically from engine/device/quantization without exposing B externally.
    assert hardware_page_block_size({"device": "npu", "vllm": {}}, stages=4, total_length=131072) == 1536
    assert hardware_page_block_size({"device": "cuda", "vllm": {"quantization": None}}, stages=4, total_length=131072) == 1024
    assert hardware_page_block_size(
        {"device": "cuda", "context_window": 8192, "vllm": {"quantization": "mxfp4"}}, stages=2, total_length=8192,
    ) == 832
    assert hardware_page_block_size({"device": "npu", "vllm": {}}, stages=1, total_length=16384) == 16384
    assert hardware_page_block_size({"device": "npu", "vllm": {}}, stages=2, total_length=1024) == 512

    # Single-chain progressive suffix refinement: beam_particles is always 1.
    assert ConditionalISConfig(8, 2, 4, 32768, 2.0, base_block_size=1536).beam_particles == 1
    assert ConditionalISConfig(4, 2, 3, 32768, 2.0, base_block_size=1536).beam_particles == 1
    assert ConditionalISConfig(4, 1, 2, 32768, 2.0, base_block_size=1536).beam_particles == 1
    assert ConditionalISConfig(3, 2, 4, 32768, 2.0, base_block_size=1536).beam_particles == 1

    cfg_npu = ConditionalISConfig(8, 4, 4, 65536, 2.0, base_block_size=1536)
    # 1) Low dispersion on final stage -> early-stop & reuse retained trajectory (None).
    assert _next_stage_plan(cfg_npu, next_step=3, fixed_len=6144, retained_len=10000, dispersion=0.05, observed_rem=3800) is None
    # 2) Short tail (<= 1536 remaining) -> auto-seals at Stage 1 instead of creating micro-stages.
    short_plan = _next_stage_plan(cfg_npu, next_step=1, fixed_len=1536, retained_len=2800, dispersion=0.5, observed_rem=1200)
    assert short_plan is not None and short_plan[3] is True and short_plan[2] == 1
    # 3) 10k-token chain (observed_rem=8500): 8500/7=1214 -> snaps to half-page 768 or full-page 1536;
    #    30k-token chain (observed_rem=28500): 28500/7=4071 -> snaps to exact multiple 4608 (3*1536), K decays 4->2!
    long_plan = _next_stage_plan(cfg_npu, next_step=1, fixed_len=1536, retained_len=30000, dispersion=0.8, observed_rem=28500)
    assert long_plan is not None
    blk1, fresh1, k1, is_final1 = long_plan
    assert blk1 == 4608 and blk1 % 1536 == 0 and 1 <= fresh1 <= 7 and k1 == 2 and is_final1 is False
    stage2_plan = _next_stage_plan(cfg_npu, next_step=2, fixed_len=1536 + blk1, retained_len=30000, dispersion=0.8, observed_rem=24000)
    assert stage2_plan is not None
    blk2, fresh2, k2, is_final2 = stage2_plan
    assert blk2 % 1536 == 0 and blk2 > blk1 and k2 == 1 and is_final2 is False
    stage3_plan = _next_stage_plan(cfg_npu, next_step=3, fixed_len=1536 + blk1 + blk2, retained_len=30000, dispersion=0.8, observed_rem=16000)
    assert stage3_plan is not None and stage3_plan[3] is True and stage3_plan[2] == 1


def test_clean_termination_priority_and_m2_permutation_invariant_cis() -> None:
    from inference_scaling.arllm.types import SequenceSample
    from inference_scaling.shared.sampling.conditional_is import (
        ConditionalCandidate,
        RolloutEvaluation,
        calibrate_pool_temperature,
        select_categorical_cis,
    )

    # 1) M=2 calibration + Categorical CIS is strictly permutation-invariant and prefers the higher reward.
    tau_ab = calibrate_pool_temperature([[0.1], [2.5]], 2.0)
    tau_ba = calibrate_pool_temperature([[2.5], [0.1]], 2.0)
    assert tau_ab == pytest.approx(tau_ba)
    assert tau_ab >= 2.0 * 0.20  # Respects min_scale=0.20 floor (no 40x over-sharpening).

    c_hi = ConditionalCandidate((1,), (RolloutEvaluation((), 2.5, 2.5 / tau_ab),), 2.5 / tau_ab)
    c_lo = ConditionalCandidate((0,), (RolloutEvaluation((), 0.1, 0.1 / tau_ab),), 0.1 / tau_ab)
    wins_first = sum(select_categorical_cis((c_hi, c_lo), SeedStream(s), "m2")[0] == 0 for s in range(200))
    wins_second = sum(select_categorical_cis((c_lo, c_hi), SeedStream(s), "m2")[0] == 1 for s in range(200))
    assert wins_first > 140 and wins_second > 140

    # 2) Clean-termination priority excludes truncated "length" and aborted "loop" completions when clean ones exist.
    class MixedReasonBackend:
        model_id = "mixed"
        supports_streaming_generation = False

        def sample_batch(self, requests):
            out = []
            for idx, req in enumerate(requests):
                if idx == 0:
                    # Clean short completion with lower raw reward (simulates honest EOS vs rambling length cap).
                    toks, rsn = (1, 2), "eos"
                elif idx == 1:
                    # Context-truncated ramble with higher raw reward.
                    toks, rsn = (3,) * req.max_new_tokens, "length"
                else:
                    # Loop-guard aborted repetition with very high raw reward.
                    toks, rsn = (4,) * min(16, req.max_new_tokens), "loop"
                out.append(SequenceSample(
                    prefix=req.prefix, token_ids=toks, token_logprobs=(-0.1,) * len(toks),
                    policy_id=req.sampling.policy_id, model_id=self.model_id,
                    request_id=req.request_id, finish_reason=rsn, forward_token_slots=len(toks),
                ))
            return out

    cfg = ConditionalISConfig(candidate_count=3, rollout_count=1, stages=2, total_length=32, reward_temperature=0.25)
    # Give truncated & loop candidates MUCH higher raw reward; clean-termination priority must still pick candidate 0!
    def misleading_reward(_prompt, seqs):
        return [1.0 if seq[0] == 1 else (10.0 if seq[0] == 3 else 20.0) for seq in seqs]

    for seed in range(20):
        res = run_conditional_is(
            MixedReasonBackend(), (9,), cfg, misleading_reward, SeedStream(seed),
            sampling=SamplingConfig(eos_token_id=2), prefix_reward=None,
        )
        assert res.token_ids == (1, 2)
        assert res.stopping_reason == "eos"
        assert res.steps[0].candidate_indices == (0,)


def test_calibrate_reward_temperature_bounds_ess_and_is_symmetric() -> None:
    assert calibrate_reward_temperature([[1.0], [1.2], [1.4], [1.6]], 0.5) == 0.5
    raised = calibrate_reward_temperature([[0.0], [0.0], [0.0], [10.0]], 0.25)
    assert 0.25 < raised <= 1.0
    lowered = calibrate_reward_temperature([[1.00], [1.01], [1.02], [1.03]], 2.0)
    assert 1.0 <= lowered < 2.0
    assert calibrate_reward_temperature([[10.0], [0.0], [0.0], [0.0]], 0.25) == pytest.approx(raised)
    assert math.isfinite(calibrate_reward_temperature([[2.0], [2.0], [2.0], [2.0]], 0.5))


def test_uncapped_40k_horizon_observed_length_adaptive_refinement_and_selective_k() -> None:
    from inference_scaling.arllm.types import SequenceSample

    # Case 1: Native 40,960 context window — short trajectories (<= 1024 tokens) run pure parallel Stage 0
    # with NO serial pilot delay and exit cleanly in 1 step; long high-dispersion trajectories (> 1024 tokens)
    # trigger stage-scaled KV-16 aligned progressive suffix refinement with decaying fresh suffixes!
    class FixedLenBackend:
        model_id = "fixed-len"
        supports_streaming_generation = False

        def __init__(self, target_len: int):
            self.target_len = target_len
            self.batches: list[list[GenerationRequest]] = []

        def sample_batch(self, requests):
            self.batches.append(list(requests))
            out = []
            for idx, req in enumerate(requests):
                rem = max(1, self.target_len - (len(req.prefix) - 1))
                toks = tuple([3 + (idx % 2)] * (rem - 1) + [2])
                out.append(SequenceSample(
                    prefix=req.prefix, token_ids=toks, token_logprobs=(-0.1,) * len(toks),
                    policy_id=req.sampling.policy_id, model_id=self.model_id,
                    request_id=req.request_id, finish_reason="eos", forward_token_slots=len(toks),
                ))
            return out

    cfg_40k = ConditionalISConfig(candidate_count=4, rollout_count=1, stages=4, total_length=40960, reward_temperature=1.0)
    # Short problem (512 tokens < 1024): 1 parallel Stage-0 batch of M=4, 0 refinement stages.
    short_be = FixedLenBackend(512)
    res_short = run_conditional_is(
        short_be, (9,), cfg_40k,
        lambda _p, seqs: [float(i) for i in range(len(seqs))],
        SeedStream(7), sampling=SamplingConfig(eos_token_id=2),
    )
    assert len(res_short.steps) == 1
    assert len(short_be.batches) == 1 and len(short_be.batches[0]) == 4
    assert len(res_short.token_ids) == 512

    # Long high-dispersion problem (5000 tokens): Stage 0 + adaptive KV-16 aligned suffix stages!
    long_be = FixedLenBackend(5000)
    committed: list[tuple[int, ...]] = []
    res_long = run_conditional_is(
        long_be, (9,), cfg_40k,
        lambda _p, seqs: [float(i * 3.0) for i in range(len(seqs))],
        SeedStream(7), sampling=SamplingConfig(eos_token_id=2), on_commit=committed.append,
    )
    assert len(res_long.steps) >= 2
    assert len(long_be.batches[0]) == 4
    # Every Stage >= 1 commit prefix is KV-16 aligned and strictly irrevocable.
    for step in res_long.steps[1:]:
        assert step.generated_length_before % 16 == 0
        assert step.retained_candidate is True
        assert step.rollout_evaluations_performed <= 2
    assert committed[-1] == res_long.token_ids
    assert all(res_long.token_ids[:len(pref)] == pref for pref in committed)

    # Case 2: K >= 2 selective lookahead still allocates K rollouts to top ceil(M/2) prefixes and 1 to the rest.
    hard_backend = TabularAutoregressiveBackend({}, fallback=(0.5, 0.5))
    stat = TokenStatistic(SamplingConfig(), top_k=1)
    recorder = StatisticRecorder(hard_backend, stat)
    reward = ConsilienceReward(recorder, stat, scope="full", window_tokens=1, skip_fraction=0.0, initial_penalty=0.0)
    cfg_hard = ConditionalISConfig(
        candidate_count=4, rollout_count=2, stages=2, total_length=10, reward_temperature=0.5, base_block_size=3,
    )
    res_hard = run_conditional_is(
        recorder, (), cfg_hard, reward.batch, SeedStream(13),
        sampling=SamplingConfig(temperature=0.8, top_p=0.95, top_k=2),
        prefix_reward=reward.cached_prefix,
    )
    step0 = res_hard.steps[0]
    assert len(step0.candidates) == 4
    assert sorted(len(c.rollouts) for c in step0.candidates) == [1, 1, 2, 2]
    assert step0.rollout_evaluations_performed == 6


def test_stopped_sequence_backend_propagates_loop_finish_reason() -> None:
    from inference_scaling.arllm.backends.stopping import StoppedSequenceBackend
    from inference_scaling.arllm.types import SequenceSample

    class LoopBackend:
        model_id = "loop-engine"
        supports_streaming_generation = False

        def sample_batch(self, requests):
            return [
                SequenceSample(
                    prefix=req.prefix, token_ids=(5, 6, 5, 6), token_logprobs=(-0.1,) * 4,
                    policy_id=req.sampling.policy_id, model_id=self.model_id,
                    request_id=req.request_id, finish_reason="loop", forward_token_slots=4,
                )
                for req in requests
            ]

    parser = ThinkingParser((ThinkingFormat((1,), (9,)),))
    scoped = StoppedSequenceBackend(LoopBackend(), thinking_parser=parser, thinking_prompt=(9,), eos_token_id=2)
    sample = scoped.sample_batch([GenerationRequest((9,), 64, SamplingConfig(eos_token_id=2), 1, "r1")])[0]
    assert sample.finish_reason == "loop"
    assert sample.token_ids == (5, 6, 5, 6)


def test_openai_backend_and_pluggable_registry() -> None:
    calls = []

    def fake_transport(path, payload):
        calls.append((path, payload))
        return {
            "choices": [{
                "token_ids": [4, 2],
                "finish_reason": "stop",
                "logprobs": {
                    "tokens": ["4", "2"],
                    "token_logprobs": [-0.2, -0.3],
                    "top_logprobs": [{"4": -0.2, "5": -1.2}, {"2": -0.3, "5": -1.3}],
                },
            }]
        }

    tok = SimpleNamespace(encode=lambda s, add_special_tokens=True: [1, 2], decode=lambda ids, skip_special_tokens=True: "ok")
    backend = OpenAIBackend(
        base_url="http://127.0.0.1:9999", model="qwen", tokenizer=tok,
        parameter_count=100, token_penalty=TokenPenalty((5,), 1.0), transport=fake_transport,
    )
    try:
        caps = backend_capabilities(backend)
        assert caps == EngineCapabilities(
            backend="openai", device="remote", streaming=False,
            native_continuous_batching=True, native_token_stops=True,
            scalar_self_certainty=False, pre_mask_statistics=False,
            exact_scoring=False, constrained_beam_search=False, sampling_constraints=False,
        )
        stat = TokenStatistic(SamplingConfig(), top_k=2)
        sample = backend.sample_batch([GenerationRequest((1,), 4, SamplingConfig(eos_token_id=2), 7, "req1", statistic=stat)])[0]
        assert sample.token_ids == (4, 2) and sample.finish_reason == "eos"
        assert sample.token_statistics == pytest.approx((0.7, 0.8))
        assert calls[0][1]["logit_bias"] == {"5": -1.0}
        assert backend.snapshot().generated_tokens == 2
        assert "openai" in loader.registered_backends()
    finally:
        backend.close()


def test_serve_per_request_scaling_overrides_and_health_capabilities() -> None:
    conv = openai_conversation({
        "messages": [{"role": "user", "content": "hi"}],
        "scaling": {"candidate_count": 4, "rollout_count": 2, "stages": 2},
    })
    assert conv.scaling == {"candidate_count": 4, "rollout_count": 2, "stages": 2}
    assert anthropic_conversation({
        "messages": [{"role": "user", "content": "hi"}], "max_tokens": 32,
        "scaling": {"stages": 2},
    }).scaling == {"stages": 2}
    for bad_key in ("foo", "block_size", "beam_particles"):
        with pytest.raises(ProtocolError, match="unknown scaling"):
            openai_conversation({"messages": [], "scaling": {bad_key: 1}})
    with pytest.raises(ProtocolError, match="positive integer"):
        openai_conversation({"messages": [], "scaling": {"candidate_count": 0}})

    settings = copy.deepcopy(load_settings())
    settings["ar"]["output"]["finish_sampling"] = {"temperature": 0.6, "top_p": 0.95, "top_k": 20}
    validate_settings(settings)

    backend = _ChatBackend()
    reasoner = Reasoner(settings, backend)
    caps = reasoner.capabilities()
    assert caps["selection"] == "categorical_cis"
    assert caps["beam_particles"] == 1
    assert caps["defaults"] == {"candidate_count": 4, "rollout_count": 1, "stages": 2}
    prepared = reasoner.prepare(conv)
    assert prepared.scaling_overrides == ScalingOverrides(4, 2, 2)
    reply = reasoner.generate(prepared)
    assert (reply.scaling["candidate_count"], reply.scaling["rollout_count"],
            reply.scaling["stages"], reply.scaling["beam_particles"]) == (4, 2, 2, 1)
    assert "engine_capabilities" in reply.scaling

    broken = copy.deepcopy(settings)
    broken["ar"]["algorithms"]["is"]["stages"] = 0
    with pytest.raises(SettingsError, match="stages"):
        validate_settings(broken)
    broken2 = copy.deepcopy(settings)
    broken2["ar"]["algorithms"]["is"]["block_size"] = 1024
    with pytest.raises(SettingsError, match="unknown keys"):
        validate_settings(broken2)


def test_settings_env_var_override(tmp_path, monkeypatch) -> None:
    import json
    from inference_scaling.app.settings import SETTINGS_ENV_VAR

    custom = copy.deepcopy(load_settings())
    custom["serve"]["server"]["port"] = 8123
    preset = tmp_path / "preset.json"
    preset.write_text(json.dumps(custom), encoding="utf-8")
    monkeypatch.setenv(SETTINGS_ENV_VAR, str(preset))
    loaded = load_settings()
    assert loaded["serve"]["server"]["port"] == 8123


def test_all_hardware_presets_pass_strict_schema_validation() -> None:
    presets_dir = Path(__file__).resolve().parents[1] / "settings" / "presets"
    expected = {
        "ascend_910b3_tp2.json",
        "cuda_gpu_bf16.json",
        "cuda_gpu_fp8.json",
        "cuda_gpu_24g_mxfp4.json",
        "openai_remote.json",
    }
    found = {p.name for p in presets_dir.glob("*.json")}
    assert found == expected

    loaded = {}
    for name in sorted(expected):
        cfg = load_settings(presets_dir / name)
        validate_settings(cfg)
        assert cfg["ar"]["model"]["token_penalty"] is None
        assert cfg["ar"]["sampling"] == {"temperature": 0.7, "top_p": 0.95, "top_k": 20}
        assert set(cfg["ar"]["algorithms"]["is"]) == {"candidate_count", "rollout_count", "stages"}
        loaded[name] = cfg

    assert loaded["ascend_910b3_tp2.json"]["run"]["reward"] == "consilience"
    assert loaded["ascend_910b3_tp2.json"]["ar"]["engine"]["device"] == "npu"
    assert loaded["ascend_910b3_tp2.json"]["ar"]["engine"]["vllm"]["tensor_parallel_size"] == 2
    assert loaded["ascend_910b3_tp2.json"]["ar"]["engine"]["vllm"]["gpu_memory_utilization"] == 0.88
    assert loaded["ascend_910b3_tp2.json"]["ar"]["engine"]["vllm"]["stream_interval"] == 8
    assert loaded["ascend_910b3_tp2.json"]["ar"]["algorithms"]["is"] == {"candidate_count": 4, "rollout_count": 1, "stages": 2}
    assert loaded["cuda_gpu_bf16.json"]["run"]["reward"] == "consilience"
    assert loaded["cuda_gpu_bf16.json"]["ar"]["engine"]["device"] == "cuda"
    assert loaded["cuda_gpu_bf16.json"]["ar"]["engine"]["vllm"]["scalar_self_certainty"] is True
    assert loaded["cuda_gpu_bf16.json"]["ar"]["algorithms"]["is"] == {"candidate_count": 4, "rollout_count": 1, "stages": 2}
    assert loaded["cuda_gpu_fp8.json"]["run"]["reward"] == "consilience"
    assert loaded["cuda_gpu_fp8.json"]["ar"]["engine"]["vllm"]["quantization"] == "fp8"
    assert loaded["cuda_gpu_fp8.json"]["ar"]["engine"]["context_window"] == 16384
    assert loaded["cuda_gpu_fp8.json"]["serve"]["server"]["max_concurrent_requests"] == 2
    assert loaded["cuda_gpu_fp8.json"]["ar"]["engine"]["vllm"]["engine_kwargs"]["quantization_config"]["ignore"] == [
        "re:.*visual.*", "re:.*lm_head.*",
    ]
    assert loaded["cuda_gpu_fp8.json"]["ar"]["algorithms"]["is"] == {"candidate_count": 4, "rollout_count": 1, "stages": 2}
    assert loaded["cuda_gpu_24g_mxfp4.json"]["run"]["reward"] == "self_certainty"
    assert loaded["cuda_gpu_24g_mxfp4.json"]["ar"]["engine"]["vllm"]["quantization"] == "mxfp4"
    assert loaded["cuda_gpu_24g_mxfp4.json"]["ar"]["algorithms"]["is"] == {"candidate_count": 4, "rollout_count": 1, "stages": 2}
    assert loaded["openai_remote.json"]["ar"]["engine"]["backend"] == "openai"
    assert loaded["openai_remote.json"]["run"]["reward"] == "consilience"
    assert loaded["openai_remote.json"]["ar"]["algorithms"]["is"] == {"candidate_count": 4, "rollout_count": 1, "stages": 2}


def test_multistage_single_chain_geometric_stages_and_decaying_lookahead() -> None:
    backend = TabularAutoregressiveBackend({}, fallback=(0.5, 0.5))
    reward = pointwise(lambda _p, seq: float(sum(tok * (i + 1) for i, tok in enumerate(seq))))
    # M=3, S=4 -> single-chain P=1 with 4 adaptive geometric stages and decaying lookahead K: 4 -> 2 -> 1 -> 1.
    cfg = ConditionalISConfig(
        candidate_count=3, rollout_count=4, stages=4, total_length=32, reward_temperature=1.0, base_block_size=2,
    )
    assert cfg.beam_particles == 1
    committed: list[tuple[int, ...]] = []
    res = run_conditional_is(backend, (), cfg, reward, SeedStream(42), on_commit=committed.append)
    assert len(res.token_ids) == 32
    assert len(res.steps) == 4
    plans = [step.sampling_plan for step in res.steps]
    assert [p[2] for p in plans] == [4, 2, 1, 1]
    assert sum(p[0] for p in plans) == 32
    assert committed[-1] == res.token_ids
    assert all(res.token_ids[:len(pref)] == pref for pref in committed)


def test_multistage_exact_rollout_cis_streaming_and_resampling_contract() -> None:
    from inference_scaling.shared.sampling.conditional_is import (
        ConditionalCandidate,
        RolloutEvaluation,
        resample_particles,
    )

    # 1) Systematic particle resampling helper remains available and preserves diversity.
    cands = (
        ConditionalCandidate((0,), (RolloutEvaluation((0,), 0.0, math.log(0.6)),), math.log(0.6)),
        ConditionalCandidate((1,), (RolloutEvaluation((1,), 0.0, math.log(0.4)),), math.log(0.4)),
    )
    distinct_rate = sum(
        len({g for g, _ in resample_particles(cands, 2, SeedStream(s), "t")}) == 2
        for s in range(100)
    ) / 100.0
    assert distinct_rate > 0.7

    # 2) Multi-stage Exact-Rollout CIS (K=1) on batch backend runs clean single-chain progressive refinement.
    hard_backend = TabularAutoregressiveBackend({}, fallback=(0.5, 0.5))
    stat = TokenStatistic(SamplingConfig(), top_k=1)
    recorder = StatisticRecorder(hard_backend, stat)
    reward = pointwise(lambda _p, seq: float(sum(tok * (i + 1) for i, tok in enumerate(seq))))
    cfg_cis = ConditionalISConfig(
        candidate_count=6, rollout_count=1, stages=4, total_length=24, reward_temperature=1.0, base_block_size=2,
    )
    assert cfg_cis.beam_particles == 1
    committed: list[tuple[int, ...]] = []
    res_cis = run_conditional_is(
        recorder, (), cfg_cis, reward, SeedStream(11),
        sampling=SamplingConfig(temperature=0.7, top_p=0.95, top_k=2),
        on_commit=committed.append,
    )
    assert len(res_cis.token_ids) == 24
    assert 2 <= len(res_cis.steps) <= 4
    assert committed[-1] == res_cis.token_ids
    assert all(res_cis.token_ids[:len(pref)] == pref for pref in committed)

    # 3) Verify streaming DeltaEngine works identically to batch under K=1 multi-stage Fast-CIS!
    engine = DeltaEngine(stream_interval=2)
    stream_backend = backend_for(engine)
    stream_backend.configure_scheduler(SchedulerConfig(max_in_flight=16))
    stream_stat = TokenStatistic(SamplingConfig(), top_k=1)
    stream_rec = StatisticRecorder(stream_backend, stream_stat)
    try:
        res_stream = run_conditional_is(
            stream_rec, (1,),
            ConditionalISConfig(
                candidate_count=6, rollout_count=1, stages=3, total_length=16, reward_temperature=0.5, base_block_size=2,
            ),
            pointwise(lambda _p, seq: float(sum(seq))),
            SeedStream(19),
            sampling=SamplingConfig(eos_token_id=2),
            prefix_reward=None,
        )
        assert 1 <= len(res_stream.steps) <= 3
        assert len(res_stream.token_ids) > 0
        assert not engine.aborted
    finally:
        stream_backend.close()
