# OpenCode 2.x

此适配面向 OpenCode 2.x，使用 V2 服务端插件接口。批读和组合工具执行前会调用 `ctx.permission.assert` 检查每一步的权限。OpenCode 2.0.0–2.0.28 缺少这个接口，从 2.0.29 起提供。[2.0.28 权限接口](https://github.com/anomalyco/opencode/blob/v2.0.28/packages/plugin/src/promise/permission.ts) · [2.0.29 权限接口](https://github.com/anomalyco/opencode/blob/v2.0.29/packages/plugin/src/promise/permission.ts)

在 meta-tool 插件根目录运行安装器。安装目标是要使用 OpenCode 的项目，已有的 OpenCode 配置可继续使用。

```bash
python3 install.py --opencode --project /absolute/path/to/project
cd /absolute/path/to/project
opencode
```

安装器写入 `.opencode/plugins/bate-meta-tool/`，OpenCode 启动时会发现这个项目插件。BATE Python 环境在 `.meta-tool/.venv/`，配置、目录和学习证据在 `.meta-tool/opencode/`。三个宿主可合并安装，例如 `python3 install.py --pi --codex --opencode --project /absolute/path/to/project`。

## Static、Online 和批读

- **Static** 是首次安装的默认模式。模型可以用 `meta_tool_read_batch` 一次指定 2–4 段已知范围，参数为 `{"ranges":[{"path":"a.txt","offset":1,"limit":3},{"path":"b.txt","offset":2,"limit":2}]}`。每段最多 300 行。已有组合通过 `meta_tool_search` 查询。`step_templates` 列出每步的固定参数、调用输入和前序结果引用，确认匹配后用名称、完整 fingerprint 和 inputs 调用 `meta_tool_run`。
- 插件通过 OpenCode 的 `context` hook 在每次 agent 模型请求前提供简短使用提示，工具续轮也会收到。模型只在已经确定要读 2–4 段相互独立的范围时使用批读；范围依赖前一步结果时仍逐段读取。组合工具需先搜索，并且只有完整步骤、顺序和输入都与当前工作完全一致时才运行；否则使用普通工具。提示只在对应工具出现在当前请求中时注入，不会强制模型调用。
- **Online** 使用 `python3 install.py --opencode --opencode-mode online --project /absolute/path/to/project`。重新启动 OpenCode 后，插件观察原生 `read`、`glob` 和 `grep`。一次执行成功结束后保存实际调用，交给 BATE 提取。准入需要至少 3 个样本、2 个独立会话及满足数据流等编译条件；一次完整的执行仅表示宿主成功结束。可用同一安装命令传入 `--opencode-mode static` 切回静态。省略模式的更新安装保留原设置。搜索与执行均从已发布且符合当前策略的检查点读取组合。即使刷新失败或写锁不可用，搜索仍会返回可读的有效目录及已审批的种子，并通过 `refresh_error` 报告错误。
- **Code Mode** 中实际触发回调的原子调用也能采集。串行内层调用即使共用外层调用 ID，仍保留各自的顺序和结果。同一个模型消息保持同一个 turn ID。并发调用缺少可验证的串行顺序，当前实现丢弃这次执行的学习证据。OpenCode 决定哪些原生工具在 Code Mode 下可见。BATE 的三个入口默认作为直接工具展示；在 `.meta-tool/opencode/config.json` 设置 `"codemode": true` 并重启，可让模型在 Code Mode 中调用它们。

组合仅调用 OpenCode 注册的上述三个只读工具。每一步调用前，插件都从当前注册表取得执行器，并在调用方会话中检查工具的资源权限。如果其他插件给原生工具指定了单独的权限组，调用还须通过该组的检查。后加载的插件移除 `read` 后，新提示对应的工具列表和使用说明会一并隐藏批读。其他插件如需约束内层资源，请使用 OpenCode 权限规则或 permission hook。取消信号传给原生工具。

## 导入历史并安装静态目录

从目标项目导出独立会话，或直接选用该插件已记录的成功执行文件。下面以三个会话导出为例。

```bash
opencode session export SESSION_ID > session-a.json
# 用另外两个真实的会话 ID 导出 session-b.json 和 session-c.json。
.meta-tool/.venv/bin/python -m bate.opencode import-traces \
  --input session-a.json session-b.json session-c.json --out traces.json
.meta-tool/.venv/bin/python -m bate extract --traces traces.json --out extracted \
  --min-support 3 --also-raw --naming stable-short
.meta-tool/.venv/bin/python -m bate.codex review --catalog extracted/active_meta_tools.json
```

检查候选的输入、步骤和输出，把选中的 spec 放入 `.meta-tool/opencode/catalog.json` 的 `meta_tools` 数组，在同目录 `config.json` 的 `approved_meta_tools` 中填写 `{"模板名":"完整 fingerprint"}`。只有宿主可执行且指纹相符的种子会被列出。相同的调用内容可使用相同的输入字段，后续步骤可以绑定到原生返回值的 `output` 或 `content`。

`opencode session export` 的外层 `execute` 有时只带内层参数摘要，缺少逐步输出；导入器保留可核实的直接工具调用。当导出带有宿主执行状态时，只收录有成功 `idle` 标记的执行。首轮仍在运行时导入结果为空。末轮尚未结束时，已成功结束的前序轮次仍可导入。只有同时缺少执行状态和 `idle` 标记的旧导出，才沿用 `finish=stop` 判断。要重放有内层结果的学习证据，可将 Online 模式保存的 `.meta-tool/opencode/evidence/*.json` 作为 `--input`。这些文件含项目工具输入与结果，应留在项目本地。

## 验证

已在官方 OpenCode 2.0.29、2.1.0、2.2.6 和 2.2.7 上通过以下端到端用例。

在插件根目录运行 `python3 tests/smoke_opencode.py --opencode /absolute/path/to/opencode`。这个用例在临时项目中安装插件，使用本机模拟模型检查三会话在线学习、新参数重放、静态目录、历史导入、批读和读取权限拒绝。

[OpenCode V2 服务端插件接口（2.2.7 文档）](https://github.com/anomalyco/opencode/blob/v2.2.7/services/site/src/docs/content/build/plugins/server.mdx)
