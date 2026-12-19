# Agent Note: TUI 交互重构、模型配置多选与工作区外部路径边界

Status: implemented

## Problem（核心现象与根因）

1. **TUI 渲染与交互退化**：
   - 启动页缺少 `MINICC` Logo 且原边框色 `#1e293b` 在黑底隐身；`PromptSession` 的 `bottom_toolbar` 硬钉在屏底而 `❯` 在光标行，导致中间出现数十行黑洞；宽字符/emoji + `Panel` 边框在 macOS 终端中极易错位。
   - **Markdown 失效与重影**：流式期直写 stdout 且 `finish_if_matches()` 提前 `return`，导致 `Panel(Markdown)` 成为死代码；改用 `Live(auto_refresh=True)` 包裹 `Panel` 后又因宽字符折行误差及 `tool_result`（参数校验失败跳过 `tool_start`）漏调 `flush_line()` 导致重复打印。
   - **Rich 默认配色过杂**：默认 Theme 把标题/加粗染成洋红、亮绿、高饱和青色。
   - **交互阻塞与事件循环 bug**：同步执行轮次阻塞输入；改用后台线程后误调不存在的 `app.call_from_executor()` 抛出 `AttributeError`；在 `full_screen=False` 的紧凑 `HSplit` 中使用 `FloatContainer` + `CompletionsMenu` 导致 `/model` 光标错位到状态栏（`> /o del`）。
   - **启动发卡与污染原终端**：后台 `warmup_litellm()` 启动瞬间 import `litellm`（实测 **2,271 ms**）抢占 GIL；未使用 Alternate Screen Buffer，退出后输出残留。
2. **`Ctrl+O` 失效**：macOS TTY 驱动默认 `VDISCARD` 吞掉 `Ctrl+O`；且原回调未接入查看器打开动作，接通后还曾误切全局展开开关并留下空框。
3. **模型配置误读与单模型限制**：打包成 wheel 后 `Path(__file__).parents[2] / "models.json"` 指向 `site-packages/`，静默回退到内置 `models.example.json`；同一供应商无法配置多个可选模型。
4. **工作区路径策略过死与沙箱报错不明**：`Workspace.parts()` 一刀切拒绝所有绝对路径，导致 `read`/`glob`/`grep` 无法读自身 `tool-outputs` 与 Skill 目录；`write`/`edit` 无外部路径提权通道；`BashTool` 被 Seatbelt 拦截时无提示。

## Decision（最终落地决策）

1. **极简无框对话流 + 独立全屏页**（`src/client/terminal_chat.py`、`src/client/tui_selector.py`、`src/runtime/session/chat_session.py`）：
   - 保留原蓝色 `MINICC` 块状 Logo（`#38bdf8` / `#0369a1`）与精简元信息行，Trace 路径在展示层缩写为 `~/.minicc/projects/<id[:8]>…/traces/<file>` 并附 `file://` 可点击超链接。
   - 对话正文使用 `CLAUDE_CODE_THEME`（中性白/灰，仅 `#93c5fd` 用于行内代码/链接，`#d97706` 仅用于 `auto mode on`），去掉 `Panel` 外框；`Ctrl+O` 查看器点击展开单个工具时才渲染圆角边框（`get_cwidth` 对齐）。
   - `TerminalInput` 改用 `Application(full_screen=False, erase_when_done=True)` 的紧凑 4 行 `HSplit`（顶线/`❯`/底线/状态栏）；斜杠补全改为内联 `completions_win` + `Tab` 补全，彻底弃用 `FloatContainer`。
   - 交互轮次跑在后台线程 + `patch_stdout(raw=True)`，跨线程唤醒统一使用 `app.loop.call_soon_threadsafe(...)`；流式期在输入栏上方单行更新 `● 生成中 (N 字) ...`，段落结束或遇 `tool_start`/`tool_result` 时精确打印一次无框 `Markdown`；支持边输出边输入排队与 `/cancel`。
   - 进入交互时切入 Alternate Screen（`\x1b[?1049h\x1b[2J\x1b[H`），退出时 `\x1b[?1049l` 还原；重开通过 `ChatSession.recent_display_messages(limit=12)` 恢复最近对话；`warmup_litellm()` 延迟 `0.8s` 执行消除启动 GIL 争抢。
2. **`Ctrl+O` 终端兼容**：`disable_tty_vdiscard()` 在交互期临时清除 `termios.VDISCARD` 并在 `finally` 恢复；已有调用记录时按 `Ctrl+O` 直接打开 `_show_tool_inspector()`，不误切全局默认展开开关。
3. **模型配置与多模型支持**（`src/app/chat.py`、`src/adapters/models/litellm_model.py`、`scripts/release.py`）：
   - `_resolve_models_config()` 优先 `~/.minicc/models.json`；Release 启动脚本在未设 `MINICC_MODELS_CONFIG` 且无 `~/.minicc/models.json` 时指向仓库根 `models.json`；`/model` 副标题显式展示当前配置文件路径。
   - 新增 `_expand_provider_models()` 支持在供应商下配置 `"models": [...]`（字符串或对象），自动继承供应商鉴权与端点配置。
4. **工作区安全边界拓展**（`src/harness/permission/workspace.py`、`src/app/chat.py`、`src/harness/tools/builtins/*`）：
   - 抽取 `_is_blocked_name()` 统一保护敏感文件（`.env`、`.ssh`、`credentials*`、`.pem`/`.key` 等）；
   - `readonly_roots` 放行 `tool-outputs`、`~/.minicc/skills`、`~/.agents/skills` 的只读访问（复用黑名单与 `O_NOFOLLOW`）；
   - `write`/`edit` 外部路径升级为 `elevated=True` 提权审批（硬阻断系统目录，原子写保留权限位）；
   - `BashTool` 在 macOS Seatbelt 命中典型拒绝报错时追加 `allow_unsandboxed=true` 提示。

## Alternatives considered（已否决方案）

- **在 `Live` 中持续重绘 `Panel(Markdown)`**：宽字符折行差会留下重复半成品面板，已弃用。
- **使用 `PromptSession` + `bottom_toolbar`**：两者在短对话时会拉出数十行空白断层，已弃用。
- **使用 `FloatContainer` 浮动补全菜单**：在非全屏紧凑 `HSplit` 下会覆盖状态栏导致光标错位，已改为内联行。
- **放开工作区外静默写入**：破坏安全边界，改为 `elevated=True` 显式审批并硬阻断系统目录与敏感文件。
- **合并所有会话 Trace 为单一文件**：丧失按会话回溯能力，改为仅在展示层缩写并附超链接。

## Consequences / Risks（验证与排障锚点 — whylog）

- **验证结果**：`.venv/bin/python scripts/verify_repo.py` 全项 PASS；已覆盖真实 `prompt_toolkit` 事件循环跨线程唤醒、单次无框 Markdown 加粗、多模型展开、只读白名单拦截 `.env`、外部路径 `elevated=True` 与 `0o755` 权限保留、Seatbelt 错误提示及 `v0.1.3` 实机体验确认。
- **下次排障锚点**：
  - **后台线程 UI 无响应或报错**：先查跨线程调用是否全部走了 `app.loop.call_soon_threadsafe(...)`，切勿调用不存在的 `app.call_from_executor()`。
  - **斜杠命令或输入框光标错位**：先查是否重新引入了 `FloatContainer` / 浮动菜单，或 `bottom_toolbar`。
  - **`/model` 读到示例模型**：先看菜单副标题显示的配置文件路径，排查 `MINICC_MODELS_CONFIG` 与 `~/.minicc/models.json` 是否存在。
  - **`Ctrl+O` 再次失效**：查 `stty -a` 中 `discard` 是否仍为 `^O` 以及 `disable_tty_vdiscard()` 是否生效。
  - **启动再次发卡**：分别计时模块导入与 `warmup_litellm()`（`litellm` 导入本身约 2.2s），确认延迟定时器未被改回同步/零延迟。
