# 工具系统、工作区边界、OS 沙箱与 MCP 契约

关联决策：[Tool 模块设计与评审处置](../decisions/implemented/architecture/2026-11-22-tool-module-decisions.md) · [核心 Harness 统一重构记录](../decisions/implemented/architecture/2026-11-24-core-harness-refactor.md) · 专项评测：[仓库门禁与评测契约](repo-verification-evals.md)

## 一、行为规格与安全边界（Spec）

### 1. 核心职责

本契约定义模型可调用工具的统一协议、Schema 预算与参数校验执行器、7 个核心工作区内置工具、目录文件描述符级工作区隔离、macOS Seatbelt 进程沙箱以及轻量级 `stdio` MCP 协议接入：

1. **工具协议与注册中心（`BaseTool`、`ApprovalSpec`、`ToolRegistry`、`CancellationToken`）**：统一描述工具 Schema、`read_only`、`idempotent`、`requires_approval` 与单工具 `timeout_seconds` 属性，以及协作式取消原语 `CancellationToken` / `ToolCancelled`；`ToolRegistry` 保持稳定注册顺序，按运行模式过滤可见工具，并通过 `~/.minicc/tools.json` 持久化用户启停配置。
2. **安全执行边界（`ToolExecutor`）**：在暴露给模型前校验工具定义合法性并按字节预算裁剪（默认 `8,192` bytes）；在调用时执行严格 JSON 解析、Draft 2020-12 Schema 校验（附期望类型/枚举/非法字段提示）、审批预览长度检查、统一 Per-Tool Timeout 与 `CancellationToken` 传播、Read/Write 分层重试策略，以及超长结果的落盘引用与头尾结构化摘要。
3. **内置工作区与只读联网工具集（`builtins/`）**：提供只读探索工具（`read`、`glob`、`grep`、`tool_search`）、免审批只读联网调研工具（`web_search`、`web_fetch`）与需审批的副作用工具（`write`、`edit`、`bash`）。
4. **工作区文件权限与原子交换（`Workspace`）**：限制一切文件读写在工作区根目录内，支持安全创建嵌套子目录与防并发覆盖的平台级原子目录项交换。
5. **命令执行沙箱（`sandbox/executor.py`）与 MCP 适配（`mcp/client.py`）**：macOS 下默认以 `sandbox-exec` Seatbelt Profile 约束 `bash` 写入范围与网络访问；通过标准库 `subprocess` + JSON-RPC 2.0 over `stdio` 接入外部 MCP Server 并映射为统一受控的 `McpTool(BaseTool)`。

### 2. 输入输出与状态流转契约

| 工具 / 组件 | 模式可见性 | 审批契约（Default / Auto） | 核心输入输出契约 |
| --- | --- | --- | --- |
| `read` / `glob` / `grep` / `tool_search` | 全部模式（`read_only=True`） | 免审批 | UTF-8 有界行读取、相对路径通配、带单行 `50ms` 超时的 `regex` 搜索、注册表工具关键词检索；扫描达上限（`10,000` 文件 / `500` 条匹配）时显式附加截断提示。 |
| `web_search` / `web_fetch` | 全部模式（`read_only=True`、`idempotent=True`） | 免审批 | `web_search` 支持可选 API Key（Tavily / Bocha / Brave）与免 Key 免费搜索回退（Bing RSS / DuckDuckGo），返回结构化标题/URL/摘要；`web_fetch` 仅允许公网 `http(s)` 抓取并去标签提取精简正文（上限 `512 KiB` 读取、`max_chars` 裁剪），严格拦截内网/回环/元数据 SSRF 地址（`SSRF_BLOCKED`）。 |
| `write` | `normal` / `goal` | Default 每次；Auto 自动 | 支持创建新文件（安全逐级创建工作区内相对父目录）或覆盖现有文件，审批预览展示新建内容或 unified diff，获批后执行基线校验与原子交换。 |
| `edit` | `normal` / `goal` | Default 每次；Auto 自动 | 要求 `old_text` 在目标文件内**唯一精确匹配**（0 次或多于 1 次均报明确 `ToolFailure` 引导补充上下文消歧），展示 unified diff 并原子替换。 |
| `bash` | `normal` / `goal` | 沙箱内：Default 每条 / Auto 自动；`allow_unsandboxed=True`：**始终强制人工审批** | 默认在工作区进程组（macOS 套 `sandbox-exec`）运行，命令上限 `7,000` 字符、单次超时 `300s`、安全缓冲上限 `256 KiB`（超长输出由执行器统一落盘并做头尾结构化摘要）。 |
| `mcp__<server>__<tool>` | `read_only=True` 全模式；其余仅 `normal` / `goal` | 默认需审批（Server 配置 `read_only=True` 除外） | 完成 `initialize` -> `notifications/initialized` -> `tools/list` 握手，调用走 `tools/call`，启停状态持久化至 `~/.minicc/mcp.json`。 |

### 3. 安全与异常边界（不变量）

- **工作区防逃逸与防敏感泄露（`Workspace`）**：
  - 逐级通过 `os.open(..., dir_fd=fd, flags=O_NOFOLLOW)` 解析相对路径，严格拦截绝对路径、`..` 穿越、任何层级的符号链接以及敏感凭证路径（`.env`、`.env.*`、`.git`、`.ssh`、`*.pem`、`*.key`、`id_rsa` 等，返回 `INVALID_PATH` / `SENSITIVE_PATH`）。
  - 覆盖已有文件时，先在同目录写入临时文件并 `fsync`，再通过 macOS `renameatx_np(RENAME_SWAP)` 或 Linux `renameat2(RENAME_EXCHANGE)` 原子交换并核对换出文件的 `(dev, ino)` 与 SHA-256 基线；若审批期间文件已被外部修改则立即原子回滚并报冲突错误，绝不静默覆盖并发改动。
- **执行器输入输出防注入与预算硬限（`ToolExecutor`）**：
  - 工具名称必须匹配 `[A-Za-z0-9_-]{1,64}`；Schema 禁止任何非本地 `#` 开头的 `$ref` / `$dynamicRef` / `$recursiveRef`。
  - 工具参数字节数上限 `64 KiB`，JSON 解析拒绝重复键（`duplicate object key`）与 `NaN`/`Infinity`；Schema 校验失败时返回精简期望类型/枚举/额外字段提示；审批预览为空或超过 `8,000` UTF-8 字节返回 `APPROVAL_PREVIEW_INVALID`。
  - **三层参数非法防护**：校验拦截（`INVALID_JSON` / `INVALID_ARGUMENTS` / `ARGUMENTS_TOO_LARGE`）→ 结构化错误回喂 LLM 重试 → `run_turn` 按工具维度统计连续参数非法次数（即便参数每次略有变化），连续达到 `3` 次即触发 `TOOL_CIRCUIT_OPEN` 熔断并在本轮屏蔽该工具、引导换路（成功一次即清零）。
  - **ToolResult 超长四级治理**：当输出超过 `8,000` 字符时，先落盘原文至 `artifact_dir/<call_id>.log`（若已配置）返回文件路径引用，生成「总行数/总字符数 + 首部摘录 + 关键错误行 + 尾部摘录 + 落盘路径」的结构化摘要；若配置可选 `result_summarizer` 回调则优先执行二次摘要并保留落盘路径引用。
  - **Read vs Write 分层 Retry 铁律**：
    - `read_only=True` 工具遇到 `TOOL_TIMEOUT` 或 `ToolFailure(retryable=True)` 自动重试（默认最多 `2` 次，指数退避且退避期间持续响应 `checkpoint()` 取消与超时）。
    - `read_only=False`（Write 工具）与 `elevated=True` 高危操作**严禁自动重试**；超时或失败时返回显式状态核查指引，要求先检查目标状态或转人工确认后再决定是否重试。
  - **统一 Per-Tool Timeout 与取消传播**：每个工具调用受 `min(turn_deadline, now + tool.timeout_seconds)` 与 `CancellationToken` 双重约束；`CancellationToken` 触发时立即抛出 `ToolCancelled` 并传播至正在运行的 `BashTool`（回收整个进程组）与 `McpStdioClient`（`select` 循环即时响应并发送 `notifications/cancelled`）。
- **OS 沙箱与提权铁律（`SandboxPolicy` & `BashTool`）**：
  - 在 `sandbox_available()` 为真的 macOS 环境且 `allow_unsandboxed=False` 时，`build_seatbelt_profile()` 默认拒绝全局 `file-write*` 与远程 `network*`（仅放行本地 unix-socket），仅允许写入工作区、`state_root()`（`~/.minicc`）、系统临时目录（`/tmp`、`/private/tmp`、`/private/var/folders` 等）及终端设备节点。
  - 一旦模型传入 `allow_unsandboxed=True`，`ApprovalSpec.elevated` 必为 `True`，无论会话处于 `Default` 还是 `Auto` 模式均不可静默放行；命令超时或输出超限时向整个进程组发送 `SIGTERM -> SIGKILL` 回收子孙进程。
- **MCP 故障隔离**：单个 MCP Server 启动失败、超时或返回非法 JSON-RPC 响应时，仅记日志或对该调用返回 `MCP_ERROR` / `TOOL_TIMEOUT`，不得中断宿主启动或影响本地内置工具。

## 二、真实源码映射与验证命令（Implementation Map）

### 1. 归属源码文件映射（16 个文件）

| 源码路径 | 所属层 | 核心类 / 函数与真实职责 |
| --- | --- | --- |
| [`src/harness/tools/base.py`](../../src/harness/tools/base.py) | `harness` | `ToolFailure(retryable)`、`ToolTimeout`、`ToolCancelled`、`CancellationToken`、`ToolCall`、`ToolResult`、`ApprovalAction`、`ApprovalSpec`、`BaseTool(idempotent, timeout_seconds)`、`tool_definitions()`、`schema_size()`。 |
| [`src/harness/tools/registry.py`](../../src/harness/tools/registry.py) | `harness` | `ToolRegistry`：稳定顺序工具注册、`mode="plan"` 只读白名单过滤及 `~/.minicc/tools.json` 启停状态同步。 |
| [`src/harness/tools/executor.py`](../../src/harness/tools/executor.py) | `harness` | `PendingApproval`、`PendingClarification`、`ClarificationPause`、`fingerprint_arguments()`、`ToolExecutor`：Schema 预算筛选、严格 JSON 与类型/枚举/额外字段提示校验、审批暂停/恢复、Per-Tool Timeout、`CancellationToken` 传播、Read/Write/Elevated 分层重试与超长结果落盘（`artifact_dir`）/头尾错误行摘要及可选 `result_summarizer`。 |
| [`src/harness/tools/builtins/__init__.py`](../../src/harness/tools/builtins/__init__.py) | `harness` | `create_builtin_registry(workspace)`：装配 `Workspace` 与全部 9 个内置工具实例（含 `web_search`、`web_fetch`）。 |
| [`src/harness/tools/builtins/read.py`](../../src/harness/tools/builtins/read.py) | `harness` | `ReadTool`（`read`）：有界行号范围读取工作区 UTF-8 文本文件。 |
| [`src/harness/tools/builtins/write.py`](../../src/harness/tools/builtins/write.py) | `harness` | `WriteTool`（`write`）：生成新建/覆盖预览并通过 `Workspace.create` / `Workspace.replace` 原子落盘。 |
| [`src/harness/tools/builtins/edit.py`](../../src/harness/tools/builtins/edit.py) | `harness` | `EditTool`（`edit`）：校验 `old_text` 唯一匹配、生成 unified diff 预览并原子替换。 |
| [`src/harness/tools/builtins/bash.py`](../../src/harness/tools/builtins/bash.py) | `harness` | `BashTool`（`bash`）：对接 `SandboxPolicy` / `wrap_sandbox_command`、区分沙箱与 `elevated` 提权审批、管理进程组超时（`timeout_seconds=300.0`）、`CancellationToken` 取消回收与 `256 KiB` 输出缓冲截断。 |
| [`src/harness/tools/builtins/glob.py`](../../src/harness/tools/builtins/glob.py) | `harness` | `GlobTool`（`glob`）：基于 `Workspace` 安全枚举匹配相对路径模式并提示扫描上限。 |
| [`src/harness/tools/builtins/grep.py`](../../src/harness/tools/builtins/grep.py) | `harness` | `GrepTool`（`grep`）：基于 `regex` 库执行单行 `50ms` 超时保护的全文正则检索。 |
| [`src/harness/tools/builtins/tool_search.py`](../../src/harness/tools/builtins/tool_search.py) | `harness` | `ToolSearchTool`（`tool_search`）：在当前注册且通过校验的可用工具集中按关键词检索工具说明。 |
| [`src/harness/tools/builtins/web.py`](../../src/harness/tools/builtins/web.py) | `harness` | `WebSearchTool`（`web_search`）与 `WebFetchTool`（`web_fetch`）：纯标准库只读免审批联网工具，支持可选 API Key（Tavily/Bocha/Brave）与 Bing RSS/DuckDuckGo 免 Key 搜索回退，以及严格 SSRF 拦截（禁止回环/内网/元数据 IP 与非 `http(s)` 协议）的公网网页正文抓取。 |
| [`src/harness/permission/__init__.py`](../../src/harness/permission/__init__.py) | `harness` | 工作区权限包初始化入口。 |
| [`src/harness/permission/workspace.py`](../../src/harness/permission/workspace.py) | `harness` | `WorkspaceError`、`FileSnapshot`、`diff_preview()`、`glob_matches()`、`Workspace`：`dir_fd + O_NOFOLLOW` 路径隔离、敏感路径黑名单、嵌套建目录与 `RENAME_SWAP` / `RENAME_EXCHANGE` 原子交换。 |
| [`src/adapters/sandbox/executor.py`](../../src/adapters/sandbox/executor.py) | `adapters` | `SandboxPolicy`、`sandbox_available()`、`build_seatbelt_profile()`、`wrap_sandbox_command()`：macOS Seatbelt 沙箱探测、SBPL 规则生成与命令包装。 |
| [`src/adapters/mcp/client.py`](../../src/adapters/mcp/client.py) | `adapters` | `McpServerConfig`、`McpStdioClient`、`McpTool`、`McpManager`：JSON-RPC 2.0 over `stdio` 握手、远端工具注册适配（继承 `timeout_seconds`）、`checkpoint` 协作式取消（发送 `notifications/cancelled`）与 `~/.minicc/mcp.json` 启停管理。 |

### 2. 验证与评测命令

```bash
# 工具执行器、韧性重试/超时/取消/熔断、工作区原子边界、沙箱、MCP 与内置联网工具单测
.venv/bin/python -B -m unittest tests/test_tool_resilience.py tests/test_tool_turn.py tests/test_permission_mode.py tests/test_refactor_harness.py tests/test_tool_eval_suite.py tests/test_usability_and_web.py -v

# 离线 L1+L2 Tool 契约与状态机评测（无需 API Key）
.venv/bin/python -B -m evals.tools.run_tool_eval --layers l1,l2
```
