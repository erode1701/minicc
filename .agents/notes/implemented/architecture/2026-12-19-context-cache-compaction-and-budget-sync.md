# Agent Note: 上下文静动分离、持久化压缩与模型窗口同步

Status: implemented

## Problem（问题与动机）

1. **前缀缓存频繁失效**：`messages[0]` 将静态指令与高频变化的 `mode`、`task_state`、`skills`、`rag`、`memories`、`history_summary` 混装，且 `TOOL_CIRCUIT_OPEN` 中途从 `offered` 列表删除工具，导致 KV Cache 前缀失配。
2. **工具输出双重截断与伪原文**：`executor.py` 已保留关键错误行并落盘真实原文 `.log`，但 `assembler.py` 触发压缩后会二次硬截断并把残本重新落盘为 `tool-*-*.txt`。
3. **无持久化摘要**：未接入 LLM 摘要器且压缩结果不落盘，长会话超阈值后每步重复计算。
4. **`MINICC.md` 漏读与静默截断**：子目录启动时未沿 `.git` 回溯到仓库根目录，截断时也无显式提示。
5. **模型上下文窗口失真**：未按模型配置真实窗口，默认 `32,768` 导致 `glm-4.7` 仅问一句就显示 `ctx:14%`，且 `/model` 切换未同步更新 `ContextBudget`。
6. **TUI 可读性与流式体验**：启动直接恢复旧会话、标题/加粗全白无层次、`●` 单独换行、Trace 路径被缩写无法复制、流式吐字挤在底部思考栏。

## Proposal / Decision（已落地决策）

1. **静态前缀与动态尾注分离**：
   - `messages[0]`（`role="system"`）仅保留 `system_prompt`（含静态 `workspace`/`cwd`/`os`）、`priority_policy`、`input_system`、`instructions`，并附带 `cache_control: {"type": "ephemeral"}` 元数据；`litellm_model._wire_message()` 仅在 `prompt_caching=True`（或 `anthropic/` 路由）时发送 content block，兼容 OpenAI/DeepSeek/GLM 网关。
   - 动态段（`runtime_info` 含当前模型名、`mode_guidance`、`task_state`、`skills`、`rag`、`memories`）放入末尾 `role="user"` 的 `<system-reminder>`，始终追加在尾随 `tool` 消息之后；`_shed_to_budget()` 仅裁剪动态段，不碰 `messages[0]`。
2. **锁定 `tools` 列表与单一截断权**：
   - `run_turn.py` 的 `available_tools()` 不再过滤 `tripped_tools`，改为在 `execute_batch()` 入口拦截并返回 `TOOL_CIRCUIT_OPEN`。
   - `assembler.py` 通过 `_already_trimmed_by_executor()` 跳过已由 `executor.py` 截断/落盘的 `tool` 消息，保持单一原文 `.log` 与错误行摘要。
3. **`MINICC.md` 双位置发现**：
   - 复用 `repo_root(workspace)`，仅加载 `~/.minicc/MINICC.md` 与 `<repo_root>/MINICC.md`（非 git 回退 `<workspace>/MINICC.md`），缺失时静默跳过；超限截断时在正文末尾显式追加截断告警。
4. **非破坏性持久化压缩 + `/compact` + 实时 `ctx:%`**：
   - `session.json` 新增向后兼容的 `compactions` 字段，原始 `turns` 完整保留；摘要只算一次不每步重算，失败降级为正则抽取。
   - `app/chat.py` 注入轻量独立摘要调用（支持可选 `compaction_model`），`/compact [重点]` 手动触发强制压缩。
   - 状态栏实时显示 `ctx:%`，`llm_response` 后优先使用 API 返回的 `actual_input_tokens`。
5. **一次解析、持久化回填模型窗口**：
   - 新增 `minicc --sync-budgets`，基于 LiteLLM 本地 `model_cost` 表一次回填 `models.json` 中缺失的 `context_budget`（不覆盖手填值、未命中不编造），启动零额外开销；切换 `/model` 时同步更新 `session.set_context_budget()`。
6. **TUI 交互与视觉收敛**：
   - 启动传入 `start_fresh=True` 归档旧会话，`/resume` 改为交互式会话/断点选择器（放行 `_handle_inline_submit()` 中的 `/resume`，并修正 `run_interactive_menu()` 参数名）；退出全屏 TUI 与菜单统一 `erase_when_done=True`，退出非空会话时打印 `minicc --resume <8位ID>` 并支持 `--resume <SESSION_ID>` CLI 续跑（完整 ID 或唯一前缀）。
   - `restore_session()` 切换 `session_id` 时同步重建 `SessionTraceLogger`（避免事件写进旧空会话 Trace）；`compaction_model` 改为首次压缩时懒加载并失败回退当前模型；`sync_model_context_budgets()` 原子重写时保留原文件权限；预计算 `model_labels(config)`；`assembler.py` 使用 `UTC` 别名消除 `dead_code` 告警。
   - 标题/加粗/表头改为金黄 `#e5c07b`，`●` 用 `Table.grid` 行内对齐，每轮末尾追加 `✻ 完成 · 耗时 Xs · HH:MM`。
   - `_format_trace_display()` 显示完整路径；流式正文经 `update_streaming_markdown()` 直接输出到上方对话区，底部仅保留简洁状态提示。

## Alternatives considered（曾考虑的备选方案及落选原因）

- **在 `MINICC.md` 中间子目录逐层叠加**：复杂度偏高，只保留全局与项目根两处更清晰克制。
- **每次启动时动态查 `litellm.get_model_info()`**：会增加冷启动耗时且隐式依赖内部表；改为 `minicc --sync-budgets` 一次回填 `models.json`，透明可控。
- **让摘要请求复用主会话前缀缓存**：需要严格对齐 `reasoningEffort`、`tools` 等全部前缀参数，稍有遗漏就会失配；改用独立短摘要调用并持久化 `compactions` 节点更稳妥。

## Consequences / Risks（收益、代价与验证方式）

- **收益**：`tools` 与 `messages[0]` 在整个会话内字节稳定；长会话压缩零重复调用且可回溯原文；`ctx:%` 分母与分子均贴近真实 API 数值。
- **下次排障锚点**：⚠️ 待补齐（快速归档，建议后续结合真实长会话 Trace 回填）。
- **验证方式**：
  - 新增 `tests/test_context_step1.py`、`tests/test_context_step2.py`、`tests/test_context_step3.py`、`tests/test_ux_polish.py` 共 17 个回归用例（含 `restore_session()` 重建 `trace_logger` 及 `restore_session_by_id()` 前缀匹配/报错断言）。
  - 运行 `.venv/bin/python scripts/verify_repo.py` 全项门禁通过（含 `dead_code: PASS` 零告警）。
  - 本地发布 `v0.1.6` 并执行 `minicc --sync-budgets` 完成真实模型窗口回填。
