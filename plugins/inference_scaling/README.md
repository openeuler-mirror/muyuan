# inference_scaling

自回归语言模型的 **training-free 推理期扩展**框架。主线采用**精确推演条件重要性采样（Exact-Rollout Conditional IS）**，无需更新模型权重即可在数学、代码与科学推理任务上稳定放大基座能力；统一管道（`arllm/pipeline.py`）同时驱动 CLI 评测与 OpenAI / Anthropic 流式 HTTP 服务，支持 NVIDIA CUDA vLLM、昇腾 `vllm-ascend`、Transformers 与远程 OpenAI 引擎。

## 数学原理

给定提示 $`x`$、冻结基座分布 $`p(y\mid x)`$、序列奖励 $`r(x,y)`$ 与温度 $`\tau>0`$，推理期扩展求解 KL 正则化对齐目标：

```math
\max_{\pi(\cdot\mid x)}
\left\{\mathbb{E}_{y\sim\pi(\cdot\mid x)}[r(x,y)]
-\tau\, D_{\mathrm{KL}}\!\left(\pi(\cdot\mid x)\,\|\,p(\cdot\mid x)\right)\right\},
\qquad
\pi_r(y\mid x)=\frac{p(y\mid x)\exp\{r(x,y)/\tau\}}{\sum_{y'}p(y'\mid x)\exp\{r(x,y')/\tau\}}.
```

- **精确推演条件重要性采样（Exact-Rollout CIS）**：Stage 0 从 $`p(\cdot\mid x)`$ 并行采 $`W`$ 条完整轨迹，按重要性权重 $`w_i \propto \exp\{r(x,y^{(i)})/\tau_{\mathrm{eff}}\}`$ 做置换不变分类采样（含自然终止优先、ESS 校准温控与流式 Soft Cap 长尾软封顶）；在后续阶段 $`s=1,\dots,S-1`$，仅在未校准归一化离散度高于阈值且剩余长度充足时触发升级，依据观测长度自适应锁定前缀 $`y_{1:t_s}`$ 并对条件后验分布并行重采样新后缀（零额外算力复用已保留轨迹）：

```math
\pi_r\!\left(y_{t_s+1:}\,\middle|\,x,y_{1:t_s}\right)
\;\propto\;
p\!\left(y_{t_s+1:}\,\middle|\,x,y_{1:t_s}\right)\exp\!\left\{\frac{r(x, y_{1:t_s}\oplus y_{t_s+1:})}{\tau}\right\}.
```

- **奖励函数 $`r(x,y)`$（算法层奖励无关）**：
  - `self_certainty`：评分段上全词表 $`\frac{1}{|T|}\sum_{t\in T} D_{\mathrm{KL}}(U\Vert p_t)`$ 均值（生成期零前向标量统计）；
  - `consilience`：末段 top-$`K`$ 置信度均值减去加权首段窗口均值（零额外前向，适合超长 32K CoT）；
  - `verifier`：离线参考答案裁判（`source=dataset`）或冻结参照池多数投票一致率（`source=vote`）。

完整推导、MH / 幂分布采样核与实现细节见 [算法原理与实现](docs/methods/ALGORITHMS.md)。

<a id="安装"></a>
## 快速开始与默认配置

```bash
python -m pip install -e ".[vllm,serve,evaluation]"   # 昇腾用 .[serve,evaluation]；Transformers 用 .[gpu,evaluation]
python -m inference_scaling.serve --settings settings/presets/cuda_gpu_bf16.json
INFERENCE_SCALING_SETTINGS=settings/presets/cuda_gpu_bf16.json python -m inference_scaling --dataset math500 --reward self_certainty
```

- **默认配置**：[`settings/inference.json`](settings/inference.json) 与 5 套硬件预设（`settings/presets/`：CUDA BF16 / FP8 / 24G mxfp4、Ascend TP2、OpenAI Remote）统一默认 **`W=4, S=2`**（`candidate_count=4, rollout_count=1, stages=2`；可按次覆盖为轻量 `W=2, S=4` 或重型 `W=8, S=4`）、采样 `T=0.7, top_p=0.95, top_k=20`、原生无截断上下文（`max_new_tokens=null`）与零前向标量统计（`scalar_self_certainty=true`）。
- **奖励选型**：当前默认文件及 BF16/FP8/昇腾/远程预设为 `consilience`，24G 预设为 `self_certainty`；实测建议短中答与非思考/低中思考用 `--reward self_certainty`，32K 纯长 CoT 用 `--reward consilience`。

### IS 可配置参数（`ar.algorithms.is`）

| 参数 | 必填/可选 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `candidate_count` | 必填 | 正整数 | `4` | Stage 0 并行候选宽度（$`W`$ / $`M`$） |
| `rollout_count` | 必填 | 正整数 | `1` | 每前缀前瞻推演数（`1` 为 Exact-Rollout CIS；`>= 2` 启用衰减选择性前瞻） |
| `stages` | 必填 | 正整数 | `2` | 最大渐进后缀重采样阶段数（`1` 为纯并行单阶段） |
| `straggler_quorum` | 可选 | `(0, 1]` 或 `null` | `0.75` | 流式长尾软封顶的干净完成法定人数比例，`q = max(2, floor(pool * quorum))`；设 `null` 或 `1.0` 关闭 |
| `straggler_grace` | 可选 | `>= 1.0` | `1.15` | 相对第 `q` 条干净完成长度的宽限倍率，宽限窗内保留、超限极端长尾经原生 `session.stop` 中止 |
| `straggler_min_tokens` | 可选 | 正整数 | `256` | 软封顶最低生效长度下限（短答不触发） |
| `escalation_min_dispersion` | 可选 | `[0.0, 1.0]` | `0.25` | 进入 Stage $`s \ge 1`$ 所需的最小未校准归一化离散度 $`d_{\mathrm{raw}}=(1-\mathrm{ESS}(\tau)/n)/(1-1/n)`$；设 `0.0` 关闭离散度早退 |

- **按请求覆盖与联动项**：HTTP 接口支持在请求体 `scaling` 中按次覆盖 `candidate_count` / `rollout_count` / `stages`，`serve.max_seconds` 控制阶段间超时；奖励与温度在 `run.reward` 与 `rewards.{self_certainty,consilience,verifier}` 配置，采样/思考/流式调度在 `ar.sampling`、`ar.thinking`、`ar.output.{sampling_scope,finish_sampling}` 与 `ar.engine.rollout_scheduler` 配置。
- 其余算法（`sample / greedy / beam / best_of_n / mh / mh_power`）、完整预设字段及 `scripts/benchmark_is_gpu.py`（`--study latency|rewards`）见 [配置说明](docs/SETTINGS.md) 与 [HTTP 服务文档](src/inference_scaling/serve/README.md)。

## 代码与文档导航

- **源码**（`src/inference_scaling/`）：`app/`（CLI 与计量）、`arllm/`（算法、多后端与管道）、`serve/`（HTTP 服务）、`datasets/`（`gsm8k`/`math500`）、`shared/`（概率核与思考切分）。
- **文档**：[算法文档](docs/methods/ALGORITHMS.md) · [配置说明](docs/SETTINGS.md) · [Rollout 调度](docs/methods/ROLLOUT_SCHEDULING.md) · [服务部署](src/inference_scaling/serve/README.md)。
- **归档与独立分支**：早期报告归档于 `archive/legacy-reports-202611`，早期 dLLM/训练归档于 [`archive/legacy-dllm-training-is`](https://github.com/xchang1121/inference_scaling/tree/archive/legacy-dllm-training-is)，`online-speculation` 独立维护于 [`codex/online-speculation`](https://github.com/xchang1121/inference_scaling/tree/codex/online-speculation)。
