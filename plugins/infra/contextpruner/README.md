# ContextPruner

ContextPruner 在代码 Agent 的原生工具返回结果中保留与当前任务、读取目的有关的定义及其直接依赖，将其他可删除的完整定义替换为带名称和行号的省略标记。支持 Python、C、C++ 及可识别语言的头文件；不修改项目源码、不生成源码摘要、不重复执行命令，也不新增模型工具。

每个会话默认 **OFF**。开启后才加载裁剪配置、解析服务和辅助模型；无法可靠映射、解析或交付时保留原始结果。关闭不会展开已有历史，完整内容需重新读取。

## 安装与配置

需要 Bash、Python 3、Node.js ≥22.19.0、npm，以及已配置主模型的宿主。解析环境支持 Python 3.10–3.12，推荐 3.12；安装器优先用 `uv` 准备独立环境，否则使用当前 Python 或 `--python` 指定的解释器。安装不会升级宿主或修改主模型配置。

从 Muyuan 仓库根目录执行 `cd plugins/infra/contextpruner`，然后运行以下命令，先填写 [配置示例](contextpruner.example.json) 中的 URL、模型名和 key，再选择宿主：

```bash
cp contextpruner.example.json contextpruner.local.json
bash install.sh --harness opencode
# 也可选择 pi、claude、codex
bash install.sh --config /path/to/deployment.json --harness pi
# 命令行参数可覆盖文件配置
bash install.sh --selector-base-url https://your-model-service.example/v1 \
  --selector-model your-selector-model --api-key 'your-api-key'
```

`selector` 是定义选择服务，`gate` 是目的判断服务；Gate 按字段继承 Selector 的设置，也可独立填写 `baseUrl`、`modelId`、`apiKey`、`apiKeyEnv`。服务根 URL 应包含 `/v1` 等 API 前缀，不包含 `/chat/completions`。辅助服务需支持 Chat Completions、目的判断的非流式 JSON、定义选择的 SSE，以及 `thinking`、`chat_template_kwargs` 请求字段。

安装器自动读取组件目录的 `contextpruner.local.json`；优先级为 **命令行 > 本次配置文件 > 已保存配置 > 默认值**。文件支持 `harness`、`selector`、`gate`、`tokenizer`、`tokenizerUrl`、`python`、`node`、`timeouts`、`mapping`、`prefix`、`configDir` 和四个宿主的可执行路径字段；相对路径以配置文件目录为基准，未知字段会报错。使用 `bash install.sh --help` 查看完整参数，包括独立 Gate 的 `--gate-base-url`、`--gate-model` 和 `--gate-api-key`。

`apiKey` 保存密钥，`apiKeyEnv` 指定启动宿主时读取的环境变量；默认变量为 `CONTEXTPRUNER_API_KEY`，环境变量优先于文件密钥。Gate 显式指定自己的密钥环境变量时不回退到 Selector 的文件密钥。重新安装时，本次文件或命令行仅指定 `apiKeyEnv` 会移除原有 `apiKey`；仅指定 `apiKey` 会移除原有自定义 `apiKeyEnv`。需要清除 Gate 覆写、重新继承 Selector 时，使用 `"gate": null` 或 `--reset-gate`；未填写的字段保持原值。无认证服务可使用占位值 `local`。本地配置已被 Git 忽略；安装配置以 `0600` 权限保存，安装日志不打印密钥。

安装器将代码、依赖和 tokenizer 放入独立运行目录，再注册宿主入口。默认运行根目录为 `${XDG_DATA_HOME:-$HOME/.local/share}`，OpenCode 使用其下的 `contextpruner`，其他宿主使用 `contextpruner-pi`、`contextpruner-claude`、`contextpruner-codex`。自定义 `--prefix` 时，各宿主也应使用不同目录；`--config-dir` 覆盖宿主配置目录，`--opencode`、`--pi`、`--claude`、`--codex` 指定对应可执行文件。`node` / `--node` 可指定 Node 入口，安装器保留 shim 和符号链接；删除其底层 Node 版本后需重新指定有效入口。安装中断后可直接重试：只重建未完成版本的虚拟环境，校验通过后才切换注册。相同注册内容复用原目录，失败尝试不留下未发布的注册目录。

### Tokenizer

首次安装自动下载固定的 [Qwen/QwQ-32B tokenizer](https://huggingface.co/Qwen/QwQ-32B)，校验大小和 SHA-256 后使用，之后复用已校验副本或缓存。只下载 tokenizer，不下载模型；源地址、revision、校验值和上游许可证见 [资源清单](config/tokenizer-source.json)。它在本地统一计算可删预算与最终净收益，不要求与宿主主模型相同。

自定义 tokenizer 可在文件中配置 `"tokenizer": "/path/to/tokenizer.json"`，或使用 `bash install.sh --tokenizer /path/to/tokenizer.json`；恢复默认使用 `--tokenizer default`。`--tokenizer-url` 或 `tokenizerUrl` 可指定提供同一固定文件的 HTTPS 镜像，仍必须通过原校验值。首次安装需要网络；离线部署需预先准备依赖及已校验缓存，或提供自定义 tokenizer。

## 四个宿主的接入与会话控制

| 宿主 | 开启 / 关闭 / 状态 | 默认注册位置 | 已验证版本 |
| --- | --- | --- | --- |
| OpenCode | `/prune on` / `/prune off` / `/prune status` | `${XDG_CONFIG_HOME:-$HOME/.config}/opencode/plugins/contextpruner` | 2.2.7 |
| Pi | 同上 | `${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/extensions/contextpruner` | 0.84.2 |
| Claude Code | 同上 | `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/contextpruner` | 2.1.337 |
| Codex CLI | `/prune/on` / `/prune/off` / `/prune/status` | `${CODEX_HOME:-$HOME/.codex}/hooks.json` | 0.166.0、0.172.0 |

安装后重启宿主。命令给出明确的 ON/OFF 状态，不进入模型上下文，也不调用辅助模型；重复开关和状态查询均可使用。状态按会话隔离，关闭或重开会清理本次裁剪状态。需要启动时连命令入口也禁用，可设置 `CONTEXTPRUNER_ENABLED=0`。

**兼容性按接口能力判断，不设置精确宿主版本允许列表。** 必要 API 缺失会在加载或开启时报告错误；不能确认的新工具声明或输出保留原文。上表是验证记录，不代表所有旧版或未来版本均兼容；依赖和 tokenizer 的版本固定用于重现运行环境，与宿主版本无关。

**OpenCode** 使用插件 RPC、命令变换、工具变换、执行及会话 context/HTTP 钩子，保留原生字段和 Effect Struct 约束。**Pi** 使用 `registerCommand`、`getAllTools`、`before_provider_request`、`tool_call`、`tool_result` 和会话生命周期接口，不调用 `registerTool`；其他扩展已替换原生 read/bash 时拒绝开启。两者开启后为原有 read/shell 工具加入 `purpose`，原生执行前取出；缺少有效目的会报错，普通 shell 命令也需填写，但仅可映射源码的输出会裁剪。OpenCode 容许 Provider 规范化描述性 Schema 约束；必要的 `purpose` 合约丢失或请求 JSON 无法检查时，该轮回退原生工具，不中断主模型请求。支持会话删除事件的宿主会同步释放对应 worker 和状态。

**Claude Code** 使用 [Mods 事件](https://code.claude.com/docs/en/plugins/mods/events)及进程 API：`tool.call` 记录任务和参数，`session.append` 在输出进入上下文前处理原生 Read/Bash 结果。Read 支持 LF/CRLF；Bash 先检查原生结构化结果，截断、输出落盘、后台执行、中断或未知结果形态均保留原文。注册的是自动发现的插件清单和模块，不增加模型技能或工具，不改写 `settings.json`。Bash 使用原生 `description`，Read 使用同轮助手对该调用的说明；缺少目的则保留原文。权限检查、执行和原生错误由宿主负责；后台任务、子代理、图片/PDF 不裁剪。关闭、`/clear` 或退出会销毁辅助进程，状态查询会检测进程存活；终端或 SDK 的即时执行预览可能仍显示原文。

**Codex CLI** 使用 [原生 Hooks](https://learn.chatgpt.com/docs/hooks)。首次安装或更新后，在 `/hooks` 中审阅并信任处理器，再重启会话；安装器不代写信任记录。`UserPromptSubmit` 消费控制命令，`PreToolUse`/`PostToolUse` 接入直接调用的 `exec_command`，目的来自 `justification` 或紧邻助手说明。CLI 不支持插件注册任意斜杠命令，因此使用表中的路径形式；App-server 同时接受空格形式。执行中先按 Esc 中断再关闭；中断会取消在途辅助请求。

Codex 只裁剪已确认成功、未截断且与会话完成记录完全一致的输出；Code Mode、子代理、持续运行及 `write_stdin` 续读保持原文。裁剪结果超过 **2,000 UTF-8 字节**也保留原文，避免宿主将 hook 反馈另存文件。安装不改变工具模式、沙箱、审批或其他 hooks；关闭时仍执行轻量入口，但不启动解析或模型请求。每个开启会话使用独立进程，恢复会话默认关闭；异常遗留进程在 8 小时无活动后退出。状态文件位于 `<prefix>/state/`。

## 算法与重读保护

任务自动取自宿主会话中的最新真实用户输入，每次工具调用捕获不可变快照，目的判断与定义选择使用同一任务。OpenCode/Pi 的 `purpose` 由模型填写，例如“核对失败路径是否释放缓冲区”；Claude/Codex 使用上述原生说明。没有真实任务时所有宿主都保留完整结果，不请求辅助模型。

1. **验证真实源码窗口。** 原生工具只执行一次；读取结果核对路径、起始行、编号、截断信息和文本。Shell 在执行前捕获可识别命令涉及的源码快照，再核对实际输出；支持部分 `cat`、`sed`、`head`、`tail`、`nl`、`grep`/`rg`、`awk` 形式。工作区外文件、非源码、二进制、失败或中断、不能可靠映射的输出保持原文；不足 500 个 Unicode 字符的窗口跳过。
2. **建立文件内结构并检查预算。** 基于内容哈希解析定义、词法绑定、继承和调用关系；Python 包括部分方法和 `super()` 解析，模式捕获变量按动态绑定处理，`match`、`try/except*` 中的定义不视为无条件绑定；C/C++ 直接解析原始字节，不按项目或宏名重写。只允许删除窗口中完整、按行隔离的定义；不完整定义、包含关系冲突、解析错误影响范围及重读保护范围保留。C/C++ 可局部定位的错误保护相关定义；Python 错误或无法安全局部处理的错误回退整个窗口。扣除保护后不足 **2 个可删单元或 300 token**，或任意有效选择都会覆盖全部候选时，跳过辅助模型。
3. **判断目的并选择定义。** Gate 仅接收任务、purpose、调用参数和结构元数据，不接收源码或历史；默认上限 64 token、超时 30 秒，只接受 `{"prune":true}` 或 `{"prune":false}`。允许裁剪后，Selector 接收同一任务、purpose、工具参数、真实源码窗口、候选声明和名称提示，返回候选整数 ID 或保留全部。Gate 和 Selector 共用关闭思考、`temperature: 0` 和 `seed: 0` 的请求选项，实际可复现性仍取决于模型服务。程序沿文件内调用边保留所选定义的直接被调用定义，只扩展一跳，不递归展开或反向扩展，再省略剩余完整定义。名称提示仅供模型参考，不能替代语义选择；动态分派、宏及跨文件依赖不保证完整解析。
4. **检查实际交付。** 保留行逐字输出，省略处标注名称和原始行范围，每个标记最多列出 6 个名称。用同一 tokenizer 比较原始与含标记、尾注的实际输出，只有净节省大于 0 才交付。选择无效、文件变化、服务失败、超时、交付限制或标记抵消收益时返回原文；源码窗口外的输出保持不变。

省略标记如 `[omitted lines 120-180: parse_headers (120-150), cleanup (152-180)]`。需要完整内容时，用原生 read/Read 指定对应文件、offset 和 limit 重新读取；OpenCode/Pi 同时填写恢复目的，Claude/Codex 不增加参数。只有实际交付的省略范围才记录到内存，同一会话、同一文件内容下的后续重读受保护；文件变化、关闭或重启会重置记录，不从审计恢复。Codex 同一会话的自动压缩保留当前开关和重读保护；新会话仍默认关闭。

四个 harness 共用 `runtime/` 中的预检查、Gate、Selector、交付检查与回退流程；适配目录负责宿主工具格式、任务获取和会话控制。策略默认值统一来自 `config/defaults.json`，JavaScript 与 Python 使用同一份配置。解析保护会考虑读窗口外、但可能影响窗口内定义的相邻错误。

资源预算可在安装文件的 `mapping`、`timeouts` 中覆盖，未知字段、非正整数和超过一小时的时间设置会被拒绝。源码快照默认限制单文件 4 MiB、每次捕获总计 16 MiB，每个读取或映射阶段最多 2 秒；Bash 额外限制最多检查 64 个候选路径。read 的明显短输出在加载源码前跳过，其余读取及裁剪后的内容一致性校验也使用有上限的快照读取，文件读取中增长同样受限。Bash 预算覆盖执行前捕获和执行后补映射；超限或取消时整次映射回退，不根据残缺候选集合裁剪。

Selector 默认超时 60 秒，整个裁剪处理默认最多 120 秒，从原生工具返回后开始计算，不限制原生命令运行时间。多窗口共享整体预算；Claude/Codex 的外层桥接超时由同一配置推导并留出清理时间。Codex 的交付上限仍是插件采用的 2,000 UTF-8 字节保守阈值，不是宿主永久协议常数；超限记录 `delivery_rejected` 与输入输出字节数并保留原文，不提前拒绝可能压缩到阈值内的大窗口，也不硬截断选中代码。

后台 worker 按会话串行处理请求；取消会终止对应 worker 和辅助请求，进程退出或协议损坏后，下次请求重新启动。内存只缓存最近使用的文件图，最多 32 个、对应源码总量最多 64 MiB；大文件仍可处理，只是不进入缓存。淘汰缓存不会清除会话中的重读保护记录。

## 配置、审计与卸载

算法参数在 [config/defaults.json](config/defaults.json)，组件版本在 `package.json`，安装配置在 `<prefix>/config.json`；配置格式号与组件、宿主版本独立。修改安装输入后重新运行 `install.sh` 即可更新并保留未覆盖的连接设置。`CONTEXTPRUNER_CONFIG` 可指定其他已安装运行配置。自定义安装位置应保存在同一配置文件，更新和卸载时复用。

审计位于 `<prefix>/audit/<project-hash>/`：宿主级 `*-integration.jsonl` 记录启用、跳过和交付事件，`<session-hash>/<activation-id>/read-pruning.jsonl` 记录选择及净收益，其下 `reads/NNNN/` 保存输入输出，`entity-index/` 保存图结构审计快照。审计索引与 `input.json` 只保留元数据、源码哈希和原文文件引用，不再重复保存 base64 快照或窗口正文；shell 多窗口共用 `sources/<source-sha256>.txt` 原文快照，各窗口记录行号、哈希和相对引用。模型请求审计仍包含送给 Selector 的源码。目录和文件分别使用 `0700`、`0600`，Python 文本读写与 worker 协议固定 UTF-8。取消后不再发起源码审计写入，已经交给操作系统的写入不保证回滚。每次重新开启使用独立标识。`judge_yes` 只表示允许尝试，是否交付以 `view_decision.prunedWindows` 和实际 token 净收益为准。

开启后没有裁剪，先检查状态、窗口语言/长度及审计中的跳过原因；服务报错检查 URL、认证、JSON/SSE 和扩展请求字段；下载失败可重试、使用同文件镜像或自定义 tokenizer。避免重复包装同名工具的其他裁剪插件。辅助服务会接收对应任务和源码，审计也包含这些内容；按项目数据要求管理，审计写入失败只产生进程内限次的诊断提示，不改变原生工具的结果、异常或裁剪判断。

```bash
bash uninstall.sh --harness opencode
# 自定义安装时传回原配置，并选择原宿主
bash uninstall.sh --config /path/to/deployment.json --harness pi
```

历史代码版本可能仍被已启动的宿主引用，升级不会自动删除这些版本；审计也不自动按时间删除，退出相关宿主后再按保留需求清理。

卸载后重启宿主。卸载只移除本安装器拥有的注册，保留运行目录、配置、依赖、tokenizer 缓存和审计，可重复执行；不删除项目源码或其他插件。

## 运行测试

在组件目录中执行，需 Linux、Bash、`rg`、Node.js ≥22.19.0 和 Python 3.10–3.12。以下使用 `uv` 准备 Python 3.12；依赖安装需要网络，测试本身使用本地文件、模拟响应和本地进程通信：

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
npm ci
npm test
```

`npm test` 依次运行 Node.js 测试和 Python `unittest`，任一部分失败都会返回非零退出码。默认使用组件的 `.venv`；也可以通过 `CONTEXTPRUNER_PYTHON=/path/to/python npm test` 指定已有的依赖环境。测试不会修改真实宿主配置或下载生产 tokenizer。四个宿主的公开测试验证适配器协议与行为，不能替代真实 CLI 端到端测试或模型效果评测。

## 验证边界与目录

仓库提供精选回归测试，覆盖调用依赖与一跳选择、解析错误保护、预算与重读保护、Gate/Selector 协议、取消与回退、四个宿主的适配契约，以及安装更新和卸载。测试使用临时目录、手写短样例、模拟模型响应和小型合成 tokenizer，不需要模型密钥、生产 tokenizer 或已安装的宿主 CLI。完整的固定样例集和原生 CLI 探针继续保留在本地，不包含在本次 PR 中。原生验证使用 Linux 和本地模拟模型，不代表模型准确率或任务成功率；macOS、Windows 和 DeepSeek 尚未验证。Pi 的真实链路覆盖 Chat Completions，其余声明格式有协议测试；Claude 会话恢复/分叉和 Codex 恢复尚未单独验证，Claude SDK 命令可能排队。Python 直接依赖固定，间接依赖尚未完全锁定。`tree-sitter-languages` 上游已标记为 [不再维护](https://github.com/grantjenks/py-tree-sitter-languages)；迁移到分别维护的语言 grammar 需要独立的解析与选择差分验证，不与本次行为修复混合。

`runtime/` 是公共配置、源码路由、目的协议、模型传输、解析、结构、选择、渲染和预算核心；`opencode/`、`pi/`、`claude/`、`codex/` 仅负责各自宿主的原生接口、结果格式、会话及状态提示；`scripts/manage.py` 实现安装卸载，`config/` 保存算法参数及 tokenizer 来源。其他 harness 可复用核心并实现原生参数、结果、任务、会话和生命周期接口。
