# 终端交互客户端与应用装配入口契约

系统架构：[架构与拓扑](../architecture.md) · 总索引：[契约目录](README.md)

## 一、行为规格与安全边界（Spec）

### 1. 核心职责

本契约定义 MiniCC 的顶层依赖装配入口（`app` 层）与本地终端交互界面（`client` 层）：

1. **顶层依赖装配与生命周期收口（`src/app/chat.py`）**：解析 CLI 启动参数（`--chat-only`、`--mode`），加载 `models.json`，按五层单向依赖装配 `TaskStateStore`、`MemoryManager`、`SkillRegistry`、`ToolRegistry`、`McpManager`、`ContextAssembler`、`ChatSession` 与 `SubAgentRunner`，并在进程退出时通过 `finally` 确保关闭全部 MCP 子进程。
2. **终端多轮对话与免 ID 交互面板（`src/client/terminal_chat.py`）**：启动横幅展示当前会话 `Trace 可视化` HTML 页面路径（启用持久化时），支持基于 `on_text_delta` 的**实时流式逐字输出**（首字到达即刻渲染，避免干等整段回复与收尾重复打印）、工具调用折叠摘要与详情检视器（`Ctrl+O` / `/expand`）、HITL 审批框/澄清提问框/重试提示，并提供面向 `/mode`、`/model`、`/hitl`、`/resume`、`/retry`、`/cancel`、`/new`、`/memory`、`/tools`、`/skill`、`/mcp`、`/task`、`/context`、`/help` 的统一命令路由。
3. **键鼠一体 TUI 选择器与命令补全（`src/client/tui_selector.py`）**：在交互式 TTY 下提供支持 `↑`/`↓`、快捷键、鼠标点选与 `Esc` 取消的通用菜单（`run_interactive_menu`）以及 `/` 斜杠命令实时补全器（`SlashCommandCompleter`）。

### 2. 输入输出与状态流转契约

- **CLI 启动参数契约（`python3 -B -m src.app.chat`）**：
  - `--mode {normal,plan,goal}`：指定初始会话模式（默认 `normal`；若未显式覆盖且 `session.json` 存有历史模式则自动恢复）。
  - `--chat-only`：纯对话与记忆模式；仅注册 `memory_remember`、`memory_search`、`search_skills`、`load_skill`、`ask_user`、`update_plan`，**物理不装配**工作区内置读写/命令工具、`install_skill`、`McpManager` 与 `delegate_subagent`。
  - 环境变量覆盖：`MINICC_MODELS_CONFIG` 指定模型配置文件路径，`MINICC_MODEL` 覆盖默认模型别名，`NO_COLOR` 关闭富文本 ANSI 色彩。
- **权限模式与 HITL 交互契约**：
  - `PermissionModeController` 维护当前会话审批档位 `default`（每次副作用弹窗确认 `yes` / `no` / `auto`）与 `auto`（沙箱内常规写/命令自动放行，可通过 `Shift+Tab` 或 `/hitl default|auto` 实时切换）。
  - 当启动检测到 `session.has_pending_checkpoint` 为真时，首屏醒目提示存在挂起断点（`checkpoint.json`），用户输入 `/resume` 即可接回挂起的审批、澄清或重试流程。
  - `/memory`、`/tools`、`/skill`、`/mcp` 均采用 `1..N` 连续编号交互与 TUI 面板双轨兼容设计，用户无需记忆内部 UUID 即可完成启停切换、编辑、删除、查看详情或冲突处理。

### 3. 安全与异常边界（不变量）

- **非交互终端（非 TTY）强制安全降级**：当 `sys.stdin.isatty()` 或 `sys.stdout.isatty()` 为 `False` 时，自动停用 `prompt_toolkit` 全屏/行编辑组件，强制将会话 `approval_policy` 绑定为 `lambda: "deny"`，并拒绝 `/hitl auto` 指令，严禁管道/后台脚本场景下自动放行未授权工具副作用。
- **防误触预授权**：当会话无挂起审批请求时，用户在主提示符直接输入 `y`、`yes`、`n`、`no` 会被客户端显式拦截并提示“当前没有待处理的工具审批”，既不发送给大模型，也不预先批准后续任何操作。
- **中断与资源清理**：在模型/工具执行期间捕获 `KeyboardInterrupt` 时，通过 `session.request_cancel()` 非阻塞触发当前轮 `CancellationToken` 安全中止当前 Tool/Turn 并回到主输入提示符（不直接退出 CLI）；在输入提示符捕获 `EOFError` 或退出指令时安全调用 `session.cancel()` 结束未完成轮次；`app.chat.main()` 在任何异常或正常退出路径下均保证调用 `mcp_manager.close()` 回收外部 `stdio` 子进程。

## 二、真实源码映射与验证命令（Implementation Map）

### 1. 归属源码文件映射（3 个文件）

| 源码路径 | 所属层 | 核心类 / 函数与真实职责 |
| --- | --- | --- |
| [`src/app/chat.py`](../../src/app/chat.py) | `app` | `main()`：CLI 参数解析、`models.json` 加载、全栈组件依赖注入装配（注册 `ForgetMemoryTool`、`--chat-only` 模式下额外注册只读免审批联网工具 `WebSearchTool`/`WebFetchTool`、按 `ContextBudget.for_model()` 绑定模型级上下文预算、配置 `artifact_dir` 超长工具输出落盘目录）与 `McpManager` 退出清理。 |
| [`src/client/terminal_chat.py`](../../src/client/terminal_chat.py) | `client` | `PermissionModeController`、`ToolLogEntry`、`ToolDisplayController`、`_StreamPrinter`（基于 `on_text_delta` 实时逐字流式渲染、工具/暂停前自动换行且收尾防重复打印）、`TerminalInput`、`choose_model()`、`show_result()`、`_safe_run_turn()`（运行中捕获 `Ctrl+C`/`KeyboardInterrupt` 调用 `session.request_cancel()` 单轮取消）、`run_terminal_chat()`（启动横幅打印 `Trace 可视化` HTML 页面路径）及 `/memory`、`/tools`、`/skill`、`/mcp`、`/task`、`/context`、`/help` 管理入口。 |
| [`src/client/tui_selector.py`](../../src/client/tui_selector.py) | `client` | `SlashCommandCompleter`、`MenuItem`、`MenuOutcome`、`is_interactive_tty()`、`transient_input()`、`run_interactive_menu()`：基于 `prompt_toolkit` 的 TUI 菜单与斜杠补全。 |

### 2. 验证与评测命令

```bash
# 终端流式输出、审批交互、权限模式切换、输入行边界与运行中 Ctrl+C 单轮取消单测
.venv/bin/python -B -m unittest tests/test_terminal_approval.py tests/test_terminal_input.py tests/test_permission_mode.py tests/test_tool_resilience.py tests/test_usability_and_web.py -v
```
