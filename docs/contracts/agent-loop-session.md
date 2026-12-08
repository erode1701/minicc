# Agent Loop、会话模式、HITL 与持久化存储契约

系统架构：[架构与拓扑](../architecture.md) · 总索引：[契约目录](README.md)

## 一、行为规格与安全边界（Spec）

### 1. 核心职责

本契约定义 MiniCC 将用户输入推进为受控模型调用、工具调度、人工交接（HITL）、多步计划推进与跨进程断点恢复的核心状态机，以及底层模型协议适配与原子 JSON 存储底座：

1. **单协程 Agent Loop（`run_turn`）**：以 Python Generator 驱动 `Context 装配 -> 模型请求 -> 工具校验与执行 -> HITL 暂停/恢复 -> 结果回填` 闭环。
2. **三种会话运行模式（`ChatSession`）**：
   - `normal`：暴露全部启用工具，按会话权限策略（`default` 逐次审批 / `auto` 自动批准非提权操作）执行单轮推进。
   - `plan`：只读探索与方案规划模式，工具边界仅暴露只读工具及 `update_plan`、`ask_user`、`delegate_subagent`（仅限只读角色）；模型调用 `update_plan(submit_for_approval=True)` 时发起 `ApprovalRequest(kind="plan")` 确认，获批后写入 `TaskState.plan_approved=True` 并支持转入执行模式。
   - `goal`：围绕 `TaskState`（`goal`、`plan_steps`、`verification_command`）自动串联多轮 `run_turn`（默认单次最多连续推进 `max_goal_rounds=8` 轮），直至全部步骤 `completed` 且验证完成、触发 HITL 暂停或达到轮次预算上限。
3. **结构化 HITL 交接、任务状态与动态 Re-plan（`AskUserTool`、`UpdatePlanTool`、`TaskStateStore`）**：支持模型发起带候选选项的澄清提问（`ClarificationRequest`）、维护带版本号（CAS）的有序计划步骤（`pending` / `in_progress` / `completed` / `failed` / `blocked`，含可选 `note` 与 `replan_count` / `max_replans` / `replan_history`），在 `update_plan` 重规划时默认保护已完成步骤不被静默清空，以及在模型异常时进入可原地重试的 `RetryRequest`。
4. **模型流式调用与本地向量适配（`litellm_model`）**：从 `models.json` 解析模型别名配置，封装 OpenAI 函数调用兼容的 `Complete` 接口（含 Token 与 `cost_usd` 用量采集）；支持传入 `on_text_delta` 回调启用 `stream=True` 增量流式输出并准确重组文本与 `tool_calls`；懒加载本机 CPU FastEmbed 向量器（`create_memory_embedder`）具备**首次加载失败即熔断缓存（进程内不再重复联网重试）**与 `local_files_only` 零阻塞离线模式。
5. **统一原子 JSON 存储、单写者租约与校验和快照底座（`json_file`）**：提供全局统一状态根目录 `state_root()`（`~/.minicc`）、`0o700` 私有目录、`fcntl.flock` 排他文件锁、`fsync + os.replace` 原子写入、版本号乐观锁 `cas_write_json()`（冲突抛 `StateVersionConflictError`）、单写者租约 `FileLease`（含心跳续约与 TTL 过期抢占）、带 `sha256` 校验和的双槽滚动快照 `write_verified_snapshot()` / `read_verified_snapshot()` 以及通用启停集合持久化（`load_disabled` / `save_disabled`）。
6. **LLM 全链路交互 Trace 日志与 HTML 可视化（`SessionTraceLogger`）**：每个会话自动落盘结构化 JSONL 日志至 `<history_dir>/traces/YYYY-MM-DD_HH-MM-SS_<short_id>.jsonl`（`0o700` 目录 / `0o600` 文件，逐行即时 `flush` 防止崩溃丢日志，且天然隔离单元测试临时目录），并同步生成同名离线单文件 `.html` 可视化页面；完整记录 `turn_start`、`llm_request`（完整 `messages` 与挂载 `tools`）、`llm_response`（完整 `content`、`tool_calls`、`usage` 与 `latency_ms`）、`llm_error`、`tool_start`、`tool_result`（含入参、输出、错误码与耗时）、`hitl_pause`、`turn_end`；写入异常静默降级不阻塞主对话；终端启动时打印 `.html` 可视化路径。

### 2. 输入输出与状态流转契约

- **`run_turn` 签名、显式状态机与暂停协议**：
  - 输入：`history: list[Message]`、`turn: TurnRecord`、`complete: Complete`、`registry: ToolRegistry | None`、`limits: TurnLimits`、可选工具观测回调、`assemble_context`、`approval_policy`、`mode: str = "normal"`、`resume_pause: TurnPause | None = None`、`cancel_token: CancellationToken | None = None`、`artifact_dir: Path | None = None`、`on_step_checkpoint: Callable[[TurnRecord], None] | None = None`。
  - `TurnRecord` 显式维护恢复执行所需最小全集：`state`（`running` / `paused` / `failed` / `done`）、`current_step`、`retry_count`、`messages`、`usage`（含 `cost_usd`）与 WAL `tool_ledger`（记录 `call_id`、`name`、`idempotency_key`、`status: started|completed`、`result`）。
  - 产出：`TurnDriver`（`Generator[TurnPause, Any, str]`），其中 `TurnPause = ApprovalRequest | ClarificationRequest | RetryRequest`；正常结束时通过 `StopIteration.value` 返回最终助手回复文本。
- **每步 Checkpoint、崩溃抢占恢复与 WAL 幂等重放（`session.json` + `checkpoint.json` + `FileLease`）**：
  - 项目级状态按 `project_identity(workspace)` 存于 `~/.minicc/projects/<project_id>/`：`session.json`（已完成轮次历史与当前 `mode`）、`task.json`（带 `version` 的 `TaskState`）、`checkpoint.json`（带 `sha256` 校验和与 `.bak` 双槽备份的活动轮次完整状态）及单写者租约文件 `run.lease.json`。
  - 每步模型返回、工具预写登记（`started`）、工具结算（`completed`）及 HITL 暂停点均原子落盘校验和快照；运行期间持有并续约 `FileLease`。
  - 进程崩溃重启后，若检测到 `checkpoint.json` 处于 `paused`，或处于 `running` 且 `FileLease` 心跳超时过期，`_restore_checkpoint()` 自动校验完整性（主文件损坏时回退 `.bak` 合法快照）并重建 `messages + TaskState + tool_ledger` 供 `resume()` 从 `current_step` 幂等续跑：
    - `tool_ledger` 中 `status == "completed"` 的调用直接复用登记结果，绝不重复执行；
    - `status == "started"`（执行中途崩溃）的调用：若工具 `read_only=True` 或 `idempotent=True` 则安全重放；否则 `yield ApprovalRequest` 交人工确认，绝不静默重复执行不可幂等副作用。
  - 轮次完成或 `cancel()` 后立即释放租约并清理 `checkpoint.json`。

### 3. 安全与异常边界（不变量）

- **单轮预算、Token/Cost 熔断与等待时间扣除**：默认 `TurnLimits(requests=40, tool_attempts=80, seconds=900, max_total_tokens=None, max_cost_usd=None)`；当累计 Token 或 `cost_usd` 达到预算上限时立即触发预算熔断（进入 `final_only` 强制收尾或终止）；任何 HITL 暂停期间的人工等待耗时必须从 `deadline` 中全额扣除，不计入 `seconds` 执行超时。
- **提权审批不可绕过**：凡 `ApprovalRequest.elevated == True`（如 `bash` 请求 `allow_unsandboxed=True`），即使宿主 `approval_policy()` 返回 `"approve"`（`Auto` 模式），`run_turn` 也必须强制 `yield` 暂停等待人类显式批准。
- **去重、震荡检测与防死循环**：
  - 同一轮内被用户拒绝的调用键 `(name, fingerprint_arguments(arguments))` 记入 `denied`，模型本轮原样重提时直接返回 `[APPROVAL_DENIED]`，不再重复弹窗骚扰。
  - `write` / `edit` 成功后记入 `active_approved_writes` 拦截紧邻无间隔的原样重复写，但一旦执行 `bash` 即清空该集合，确保“跑测试 -> 改代码 -> 再跑同一测试”研发闭环畅通。
  - 同一调用连续 3 次返回相同结果时附加重复警告，第 4 次直接以 `[REPEATED_CALL]` 阻断；滑动窗口检测周期为 2 或 3 的多步震荡循环（如 `A→B→A→B`），命中时以 `[OSCILLATION_LOOP]` 阻断并强制推进。
- **动态 Re-plan 与兜底**：
  - `UpdatePlanTool` 与 `TaskStateStore.update_plan()` 默认保留已 `completed` 步骤，仅重排未完成部分并递增 `replan_count`。
  - Goal 模式检测到存在 `failed`/`blocked` 步骤或连续两轮零进展时，若 `replan_count < max_replans` 则回喂当前计划、已完成成果与失败原因触发局部 Re-plan；若反复 Re-plan 达到 `max_replans` 上限则停止空转，诚实返回结构化失败说明或交回人工决策。
- **多 Worker 并发与权限隔离**：`ChatSession` 通过非阻塞 `_turn_lock` 与跨进程 `FileLease` 单写者租约防止并发重入，`TaskStateStore` 通过 `cas_write_json` 版本号乐观锁防止多 Worker Lost Update（版本冲突抛出 `StateVersionConflictError`）；所有状态目录权限保持 `0o700`、落盘文件权限尝试设为 `0o600`。

## 二、真实源码映射与验证命令（Implementation Map）

### 1. 归属源码文件映射（7 个文件）

| 源码路径 | 所属层 | 核心类 / 函数与真实职责 |
| --- | --- | --- |
| [`src/harness/agent_loop/run_turn.py`](../../src/harness/agent_loop/run_turn.py) | `harness` | `Message`、`RequestUsage`（含 `cost_usd`）、`ModelReply`、`ModelRequestError`、`invoke_complete()`、`ApprovalRequest`、`ClarificationRequest`、`RetryRequest`、`TurnLimits`（含 `max_total_tokens`/`max_cost_usd`）、`TurnRecord`（显式 `state`/`current_step`/`retry_count`/`tool_ledger`）、`_is_oscillation_loop()`、`run_turn()`：核心 ReAct 生成器状态机、流式 `on_text_delta` 透传（向下兼容 3 参 `complete`）、`on_trace_event` 全链路事件埋点（`llm_request`/`llm_response`/`llm_error`/`tool_start`/`tool_result`/`hitl_pause`）、Token/Cost 预算熔断、多步震荡循环检测（`OSCILLATION_LOOP`）、按工具维度连续 3 次非法参数熔断（`TOOL_CIRCUIT_OPEN`）、WAL `tool_ledger` 预写与崩溃幂等/审批重放、每步 `on_step_checkpoint` 回调、`cancel_token` 取消传播、`artifact_dir` 透传与 `resume_pause` 恢复。 |
| [`src/runtime/session/chat_session.py`](../../src/runtime/session/chat_session.py) | `runtime` | `ChatSession`、`_format_replan_exhausted()`：管理 `normal`/`plan`/`goal` 模式切换、流式 `on_text_delta` / `set_on_text_delta()` 回调透传、`SessionTraceLogger` 绑定与 `trace_path`/`trace_logger` 暴露（记录 `turn_start`/`turn_end` 并在 `new_chat()` 自动轮换）、Goal 多轮自动推进与局部 Re-plan/`max_replans` 熔断兜底、HITL 应答与 `resume()` 崩溃续跑（`answer_approval` / `answer_clarification` / `retry` / `request_cancel` 无锁取消 / `cancel` / `new_chat`）、`FileLease` 单写者租约与心跳续约、`artifact_dir` 透传及 `session.json` / `checkpoint.json` 校验和双槽快照原子同步。 |
| [`src/runtime/task/state.py`](../../src/runtime/task/state.py) | `runtime` | `PLAN_STEP_STATUSES`、`PlanStep`（支持 `pending`/`in_progress`/`completed`/`failed`/`blocked` 与 `note`）、`TaskState`（含 `version`/`replan_count`/`max_replans`/`replan_history`/`failed_or_blocked_steps`）、`TaskStateStore`：独立于聊天历史的 Goal、有序计划步骤、`save()` CAS 版本乐观锁、`update_plan()` 默认保护已完成步骤与重规划历史持久化。 |
| [`src/runtime/hitl/contracts.py`](../../src/runtime/hitl/contracts.py) | `runtime` | `AskUserTool`（触发 `ClarificationPause` 暂停提问）与 `UpdatePlanTool`（支持 `failed`/`blocked`、`note`、`replan_reason`、`preserve_completed` 更新 `TaskState`，并在 `submit_for_approval=True` 时返回 `ApprovalSpec(kind="plan")`）。 |
| [`src/adapters/models/litellm_model.py`](../../src/adapters/models/litellm_model.py) | `adapters` | `load_model_config()`、`model_labels()`、`_extract_cost_usd()`、`create_model()`、`create_memory_embedder()`：基于 LiteLLM 的同步与原生流式（`stream=True` + `on_text_delta` 增量文本与分片 `tool_calls` 重组）对话补全、Token/Cache/`cost_usd` 用量采集、错误归一，以及本地 FastEmbed 懒加载与首次失败即熔断（支持 `local_files_only` 零阻塞离线模式）。 |
| [`src/adapters/storage/json_file.py`](../../src/adapters/storage/json_file.py) | `adapters` | `StateVersionConflictError`、`LeaseBusyError`、`state_root()`、`ensure_private_dir()`、`file_lock()`、`atomic_write_json()`、`read_json()`、`update_json()`、`cas_write_json()`、`FileLease`、`write_verified_snapshot()`、`read_verified_snapshot()`、`load_disabled()`、`save_disabled()`：全仓共享的无跨层依赖原子 JSON、CAS 乐观锁、单写者租约与 `sha256` 双槽快照持久化底座。 |
| [`src/adapters/storage/trace_log.py`](../../src/adapters/storage/trace_log.py) | `adapters` | `SessionTraceLogger`、`_format_event_line()`：追加写 JSONL 会话全链路 Trace 日志器，提供 `0o700`/`0o600` 私有权限保护、逐行即时 `flush`、超长字段安全截断（32,768 字符）、异常静默降级及 `read_events()` / `format_recent_summary()` 摘要渲染。 |

### 2. 验证与评测命令

```bash
# 轮次预算、工具循环、流式与 FastEmbed 熔断、全链路 Trace 日志、模式切换、WAL 崩溃恢复、CAS/租约与动态 Re-plan 单测
.venv/bin/python -B -m unittest tests/test_loop_state_recovery.py tests/test_turn_budget.py tests/test_tool_turn.py tests/test_refactor_harness.py tests/test_state_root.py tests/test_usability_and_web.py tests/test_trace_log.py -v

# L2 多阶段状态机与跨进程 checkpoint 恢复基准（无需 API Key）
.venv/bin/python -B -m evals.tools.run_tool_eval --layers l1,l2
```
