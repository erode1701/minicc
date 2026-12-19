"""Terminal client with framed prompt, persistent status bar, collapsible tool logs, and erasable TUI menus."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import queue
import re
import shutil
import sys
import threading
import time
import webbrowser

from prompt_toolkit.application import Application, get_app_or_none
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import ANSI, FormattedText, to_formatted_text
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import (
    BufferControl,
    Dimension,
    HSplit,
    Layout,
    Window,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.mouse_events import MouseEvent, MouseEventType
from prompt_toolkit.shortcuts import prompt as pt_prompt
from prompt_toolkit.utils import get_cwidth
from rich import box
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

# Claude Code palette: gold headings/bold for instant scanability, soft blue code/links, dim chrome.
CLAUDE_CODE_THEME = Theme({
    "markdown.text": "#e5e5e5",
    "markdown.paragraph": "#e5e5e5",
    "markdown.h1": "bold #e5c07b",
    "markdown.h2": "bold #e5c07b",
    "markdown.h3": "bold #d7af5f",
    "markdown.h4": "bold #d7af5f",
    "markdown.h5": "bold #c8a86b",
    "markdown.h6": "bold #a3a3a3",
    "markdown.h1.border": "#404040",
    "markdown.strong": "bold #e5c07b",
    "markdown.em": "italic #d4d4d4",
    "markdown.code": "#87afff",
    "markdown.code_block": "#d4d4d4",
    "markdown.block_quote": "#a3a3a3",
    "markdown.item": "#d4d4d4",
    "markdown.item.bullet": "#737373",
    "markdown.item.number": "#737373",
    "markdown.link": "#87afff underline",
    "markdown.link_url": "#737373 underline",
    "markdown.hr": "#404040",
    "table.header": "bold #e5c07b",
    "table.cell": "#d4d4d4",
    "table.border": "#404040",
})

from src.adapters.mcp.client import McpManager
from src.adapters.models.litellm_model import warmup_litellm
from src.adapters.storage.json_file import state_root
from src.client.tui_selector import (
    MenuItem,
    MenuOutcome,
    SLASH_COMMANDS,
    TUI_STYLE,
    disable_tty_vdiscard,
    is_interactive_tty,
    run_interactive_menu,
    transient_input,
)
from src.harness.agent_loop.run_turn import ApprovalRequest, ClarificationRequest, RetryRequest, TurnPause
from src.harness.context.assembler import project_identity
from src.harness.memory.manager import MemoryManager
from src.harness.memory.store import Memory
from src.harness.skills import SkillRegistry
from src.harness.tools.base import ToolCall, ToolResult
from src.harness.tools.registry import ToolRegistry
from src.runtime.session.chat_session import ChatSession
from src.runtime.task.state import TaskStateStore


class PermissionModeController:
    def __init__(self) -> None:
        self.mode = "default"

    @property
    def auto_approve(self) -> bool:
        return self.mode == "auto"

    def set(self, mode: str) -> str:
        if mode not in {"default", "auto"}:
            raise ValueError("权限模式必须是 default 或 auto。")
        self.mode = mode
        return self.mode

    def toggle(self) -> str:
        return self.set("auto" if self.mode == "default" else "default")

    def approval_policy(self) -> str:
        return "approve" if self.auto_approve else "ask"


@dataclass
class ToolLogEntry:
    call: ToolCall
    arguments: dict
    result: ToolResult | None = None


class ToolDisplayController:
    def __init__(self, *, expanded: bool = False) -> None:
        self.expanded = expanded
        self.entries: list[ToolLogEntry] = []

    def toggle(self) -> bool:
        self.expanded = not self.expanded
        return self.expanded

    def record_start(self, call: ToolCall, arguments: dict) -> ToolLogEntry:
        entry = ToolLogEntry(call=call, arguments=dict(arguments))
        self.entries.append(entry)
        return entry

    def record_result(self, call: ToolCall, result: ToolResult) -> ToolLogEntry:
        for entry in reversed(self.entries):
            if entry.call.call_id == call.call_id:
                entry.result = result
                return entry
        entry = ToolLogEntry(call=call, arguments={}, result=result)
        self.entries.append(entry)
        return entry


_EXPAND_SENTINEL = "\x00__MINICC_EXPAND__"
_EVENT_SENTINEL = "\x00__MINICC_EVENT__"
_OSC8_RE = re.compile(r"\x1b\]8;[^\x07\x1b]*(?:\x07|\x1b\\)")

_MINICC_LOGO_LINES: tuple[str, ...] = (
    "███╗   ███╗██╗███╗   ██╗██╗ ██████╗ ██████╗",
    "████╗ ████║██║████╗  ██║██║██╔════╝██╔════╝",
    "██╔████╔██║██║██╔██╗ ██║██║██║     ██║     ",
    "██║╚██╔╝██║██║██║╚██╗██║██║██║     ██║     ",
    "██║ ╚═╝ ██║██║██║ ╚████║██║╚██████╗╚██████╗",
    "╚═╝     ╚═╝╚═╝╚═╝  ╚═══╝╚═╝ ╚═════╝ ╚═════╝",
)


def _format_trace_display(path: Path) -> str:
    """Display the full trace path so users can read it clearly or Option-drag copy it."""
    raw = str(path)
    home = str(Path.home())
    display = f"~{raw[len(home):]}" if raw.startswith(home + "/") else raw
    return display


def _format_workspace_display(path: Path) -> str:
    raw = str(path)
    home = str(Path.home())
    return f"~{raw[len(home):]}" if raw.startswith(home + "/") else raw


def _build_startup_banner(
    *,
    active_model: str,
    models: dict[str, str],
    mode: str,
    cwd: Path,
    trace_html_path: Path | None,
    trace_path: Path | None,
    width: int | None = None,
) -> Text:
    cols = width if width is not None else shutil.get_terminal_size((80, 24)).columns
    body = Text()
    if cols >= 52:
        for line in _MINICC_LOGO_LINES:
            for ch in line:
                body.append(ch, style="bold #38bdf8" if ch == "█" else "#0369a1")
            body.append("\n")
        body.append("\n")
    body.append("MiniCC", style="bold #f8fafc")
    body.append(" · ", style="#525252")
    body.append(_format_model_display(active_model, models), style="#38bdf8")
    body.append(" · ", style="#525252")
    body.append(mode.upper(), style="#a3a3a3")
    body.append(" · ", style="#525252")
    body.append(_format_workspace_display(cwd), style="#737373")
    body.append("\n/ 命令菜单 · Ctrl+O 展开工具详情 · Shift+Tab 切换审批模式", style="#737373")
    if trace_html_path is not None:
        body.append("\nTrace: ", style="#737373")
        body.append_text(Text.from_markup(_format_trace_display(trace_html_path), style="#737373"))
    elif trace_path is not None:
        body.append("\nTrace: ", style="#737373")
        body.append_text(Text.from_markup(_format_trace_display(trace_path), style="#737373"))
    body.append("\n")
    return body


def _format_model_display(active_model: str, models: dict[str, str] | None = None) -> str:
    if not active_model or not models or active_model not in models:
        return active_model or ""
    raw = models[active_model].replace("（缺少密钥）", "").strip()
    return f"{raw} [{active_model}]" if raw and raw != active_model else active_model


class _TranscriptBuffer:
    """Thread-safe transcript store that re-renders Rich objects cleanly on every terminal resize."""

    def __init__(self, *, color: bool = True) -> None:
        self._color = color
        self._lock = threading.Lock()
        self._entries: list[tuple[str, object]] = []
        self._revision = 0
        self._cache_key: tuple[int, int, bool] | None = None
        self._cache_lines: list[list[tuple[str, str]]] = []
        self._on_change: Callable[[], None] | None = None
        self._streaming_index: int | None = None

    def set_on_change(self, callback: Callable[[], None] | None) -> None:
        with self._lock:
            self._on_change = callback

    def _notify(self) -> None:
        with self._lock:
            cb = self._on_change
        if cb is not None:
            cb()

    def append(self, renderable: object) -> None:
        with self._lock:
            self._entries.append(("rich", renderable))
            self._revision += 1
        self._notify()

    def append_user_message(self, text: str) -> None:
        cleaned = _printable(text).strip()
        if not cleaned:
            return
        with self._lock:
            self._entries.append(("user_bar", cleaned))
            self._revision += 1
        self._notify()

    def update_streaming_markdown(self, text: str) -> None:
        cleaned = _printable(text).strip()
        if not cleaned:
            return
        with self._lock:
            if self._streaming_index is not None and self._streaming_index < len(self._entries):
                self._entries[self._streaming_index] = ("markdown", cleaned)
            else:
                self._streaming_index = len(self._entries)
                self._entries.append(("markdown", cleaned))
            self._revision += 1
        self._notify()

    def clear_streaming_markdown(self) -> None:
        with self._lock:
            if self._streaming_index is not None and self._streaming_index < len(self._entries):
                del self._entries[self._streaming_index]
                self._revision += 1
            self._streaming_index = None
        self._notify()

    def append_markdown(self, text: str) -> None:
        cleaned = _printable(text).strip()
        if not cleaned:
            self.clear_streaming_markdown()
            return
        with self._lock:
            if self._streaming_index is not None and self._streaming_index < len(self._entries):
                self._entries[self._streaming_index] = ("markdown", cleaned)
                self._streaming_index = None
            else:
                self._entries.append(("markdown", cleaned))
            self._revision += 1
        self._notify()

    def append_text(self, text: str, *, style: str = "") -> None:
        with self._lock:
            self._entries.append(("rich", Text(text, style=style) if style else Text(text)))
            self._revision += 1
        self._notify()

    def append_dynamic(self, factory: Callable[[int], object]) -> None:
        with self._lock:
            self._entries.append(("dynamic", factory))
            self._revision += 1
        self._notify()

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._streaming_index = None
            self._revision += 1
        self._notify()

    def render_lines(self, width: int, *, color: bool | None = None) -> list[list[tuple[str, str]]]:
        w = max(1, width)
        use_color = self._color if color is None else color
        with self._lock:
            key = (self._revision, w, use_color)
            if self._cache_key == key:
                return self._cache_lines
            entries = list(self._entries)
            revision = self._revision

        buf = io.StringIO()
        console = Console(
            file=buf,
            width=w,
            force_terminal=use_color,
            no_color=not use_color,
            highlight=False,
            soft_wrap=False,
            theme=CLAUDE_CODE_THEME,
        )
        for kind, payload in entries:
            if kind == "user_bar":
                raw = f"❯ {payload}"
                if use_color:
                    padded_lines = []
                    for raw_ln in raw.split("\n"):
                        ln_w = sum(max(0, get_cwidth(ch)) for ch in raw_ln)
                        rem = ln_w % w if ln_w >= w else ln_w
                        pad = (w - rem) if (ln_w == 0 or rem > 0) else 0
                        padded_lines.append(raw_ln + " " * pad)
                    console.print(Text("\n".join(padded_lines), style="#e5e5e5 on #262626"))
                else:
                    console.print(Text(raw))
            elif kind == "markdown":
                console.print()
                grid = Table.grid(padding=(0, 1))
                grid.add_column(width=1, no_wrap=True)
                grid.add_column(ratio=1)
                grid.add_row(Text("●", style="#e5e5e5"), Markdown(str(payload)))
                console.print(grid)
                console.print()
            elif kind == "dynamic":
                console.print(payload(w))  # type: ignore[misc]
            else:
                console.print(payload)  # type: ignore[arg-type]

        raw_lines = buf.getvalue().splitlines()
        rendered: list[list[tuple[str, str]]] = [
            list(to_formatted_text(ANSI(_OSC8_RE.sub("", ln)))) if use_color else [("", ln)]
            for ln in raw_lines
        ]
        with self._lock:
            if self._revision == revision:
                self._cache_key = (revision, w, use_color)
                self._cache_lines = rendered
        return rendered


@dataclass
class _InlinePrompt:
    title: str
    preview: str
    options: list[tuple[str, str]]
    on_choice: Callable[[str], None]
    cancel_key: str = "no"
    selected: int = 0
    elevated: bool = False


class _TranscriptControl(FormattedTextControl):
    """FormattedTextControl that routes mouse wheel events strictly to the transcript pane."""

    def __init__(self, text, on_scroll: Callable[[int], None], **kwargs) -> None:
        super().__init__(text, **kwargs)
        self._on_scroll = on_scroll

    def mouse_handler(self, mouse_event: MouseEvent):
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self._on_scroll(3)
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self._on_scroll(-3)
            return None
        return NotImplemented


class TerminalInput:
    """Persistent full-screen TUI with a mouse-scrollable transcript above a Claude Code-style input dock."""

    def __init__(
        self,
        permission_mode: PermissionModeController,
        active_model: str = "",
        *,
        models: dict[str, str] | None = None,
        mode_getter: Callable[[], str] | None = None,
        context_status_getter: Callable[[], tuple[int, int, float] | None] | None = None,
        tool_display: ToolDisplayController | None = None,
        on_toggle_expand: Callable[[], None] | None = None,
        transcript: _TranscriptBuffer | None = None,
        on_submit: Callable[[str], str | None] | None = None,
        on_event: Callable[[], None] | None = None,
        on_interrupt: Callable[[], None] | None = None,
        is_busy: Callable[[], bool] | None = None,
    ) -> None:
        self.permission_mode, self.active_model, self.models = permission_mode, active_model, models or {}
        self.mode_getter, self.tool_display, self.on_toggle_expand = mode_getter, tool_display, on_toggle_expand
        self.context_status_getter = context_status_getter
        self.transcript = transcript
        self.on_submit = on_submit
        self.on_event = on_event
        self.on_interrupt = on_interrupt
        self.is_busy = is_busy
        self.transient_notice = ""
        self.activity_text = ""
        self.queued_count = 0
        self._draft_text = ""
        self._scroll_offset = 0
        self._active_prompt: _InlinePrompt | None = None
        self._app: Application[str] | None = None
        self._event_pending = False
        self._lock = threading.Lock()
        if self.transcript is not None:
            self.transcript.set_on_change(self.refresh)

    def show_inline_prompt(self, prompt: _InlinePrompt) -> None:
        self._active_prompt = prompt
        self._scroll_offset = 0
        self.refresh()

    def clear_inline_prompt(self) -> None:
        self._active_prompt = None
        self.refresh()

    def _inline_prompt_lines(self) -> list[list[tuple[str, str]]]:
        p = self._active_prompt
        if p is None:
            return []
        width = self._line_width()
        title_style = "bold #ef4444" if p.elevated else "class:toolbar.perm.auto"
        lines: list[list[tuple[str, str]]] = [[(title_style, f" {p.title}")]]
        preview_lines = [ln for ln in _printable(p.preview).splitlines() if ln.strip()][:4]
        for ln in preview_lines:
            clipped = ln if len(ln) <= max(10, width - 4) else ln[: max(7, width - 7)] + "..."
            lines.append([("class:meta", f"   {clipped}")])
        lines.append([("", "")])
        for idx, (_key, label) in enumerate(p.options):
            num = idx + 1
            if idx == p.selected:
                lines.append([("class:toolbar.model", f" ❯ {num}. {label}")])
            else:
                lines.append([("class:meta", f"   {num}. {label}")])
        return lines

    def _inline_prompt_fragments(self) -> FormattedText:
        lines = self._inline_prompt_lines()
        if not lines:
            return FormattedText([])
        frags: list[tuple[str, str]] = []
        for idx, ln in enumerate(lines):
            if idx > 0:
                frags.append(("", "\n"))
            frags.extend(ln)
        return FormattedText(frags)

    @property
    def model_display(self) -> str:
        return _format_model_display(self.active_model, self.models)

    @staticmethod
    def _terminal_size() -> tuple[int, int]:
        app = get_app_or_none()
        if app is not None:
            try:
                sz = app.output.get_size()
                return max(1, sz.columns), max(1, sz.rows)
            except Exception:
                pass
        sz = shutil.get_terminal_size((80, 24))
        return max(1, sz.columns), max(1, sz.lines)

    @classmethod
    def _line_width(cls) -> int:
        return cls._terminal_size()[0]

    def refresh(self) -> None:
        with self._lock:
            app = self._app
        if app is not None and app.is_running:
            loop = getattr(app, "loop", None)
            if loop is not None:
                try:
                    loop.call_soon_threadsafe(app.invalidate)
                except RuntimeError:
                    pass
            else:
                app.invalidate()

    def set_activity(self, text: str) -> None:
        self.activity_text = text
        self.refresh()

    def wake_for_event(self) -> None:
        with self._lock:
            app = self._app
            if app is None or not app.is_running:
                self._event_pending = True
                return
        if self.on_event is not None:
            def _dispatch() -> None:
                self.on_event()
                if app.is_running:
                    app.invalidate()
            loop = getattr(app, "loop", None)
            if loop is not None:
                try:
                    loop.call_soon_threadsafe(_dispatch)
                except RuntimeError:
                    with self._lock:
                        self._event_pending = True
            else:
                _dispatch()
            return
        with self._lock:
            self._event_pending = True
        def _exit() -> None:
            if app.is_running:
                app.exit(result=_EVENT_SENTINEL)
        loop = getattr(app, "loop", None)
        if loop is not None:
            try:
                loop.call_soon_threadsafe(_exit)
            except RuntimeError:
                pass
        else:
            _exit()

    def exit_for_modal(self, sentinel: str) -> None:
        with self._lock:
            app = self._app
        if app is not None and app.is_running:
            app.exit(result=sentinel)

    def _rule_line(self) -> FormattedText:
        return FormattedText([("class:prompt.box", "─" * self._line_width())])

    def _status_line(self) -> FormattedText:
        if self._active_prompt is not None:
            n = len(self._active_prompt.options)
            return FormattedText([
                ("class:toolbar.model", " ↑/↓ 选择 "),
                ("class:toolbar.sep", "·"),
                ("class:toolbar.tools", f" Enter 确认 · 1-{n} 快捷 · Esc 拒绝 "),
            ])
        auto = self.permission_mode.auto_approve
        perm_label = "▸▸ auto mode on" if auto else "▸ default mode"
        busy = self.is_busy() if self.is_busy is not None else False
        if busy:
            fragments: list[tuple[str, str]] = [
                ("class:toolbar.perm.auto" if auto else "class:toolbar.perm.default", f" {perm_label} (shift+tab to cycle) "),
                ("class:toolbar.sep", "·"),
                ("class:toolbar.tools", " esc to interrupt "),
            ]
        else:
            run_mode = self.mode_getter() if self.mode_getter else "normal"
            tool_state = "展开" if (self.tool_display and self.tool_display.expanded) else "折叠"
            fragments = [
                ("class:toolbar.perm.auto" if auto else "class:toolbar.perm.default", f" {perm_label} "),
                ("class:toolbar.sep", "·"), (f"class:toolbar.mode.{run_mode}", f" {run_mode} "),
                ("class:toolbar.sep", "·"), ("class:toolbar.model", f" {self.model_display or '未选择'} "),
                ("class:toolbar.sep", "·"), ("class:toolbar.tools", f" 工具:{tool_state} (Ctrl+O) · / 菜单 "),
            ]
        ctx_status = self.context_status_getter() if self.context_status_getter is not None else None
        if ctx_status is not None:
            _used, _avail, pct = ctx_status
            ctx_style = "class:toolbar.perm.auto" if pct >= 80 else "class:toolbar.tools"
            fragments.extend([("class:toolbar.sep", "·"), (ctx_style, f" ctx:{pct:.0f}% ")])
        if self.queued_count > 0:
            fragments.extend([("class:toolbar.sep", "·"), ("class:toolbar.perm.auto", f" 已排队:{self.queued_count} ")])
        if self.transient_notice:
            fragments.extend([("class:toolbar.sep", "·"), ("class:status", f" {self.transient_notice} ")])
        return FormattedText(fragments)

    def _activity_line(self) -> FormattedText:
        if not self.activity_text:
            return FormattedText([])
        width = self._line_width()
        snippet = self.activity_text.replace("\n", " ")
        if len(snippet) > width - 2:
            snippet = snippet[: max(1, width - 5)] + "..."
        return FormattedText([("class:toolbar.perm.auto", f" {snippet}")])

    def read(self, prompt: str | None = None) -> str:
        with disable_tty_vdiscard():
            if prompt is not None:
                return pt_prompt(message=FormattedText([("class:title", f"{prompt} › ")]), style=TUI_STYLE, erase_when_done=True)
            with self._lock:
                if self._event_pending:
                    self._event_pending = False
                    if self.on_event is None:
                        return _EVENT_SENTINEL
            if self.on_event is not None:
                self.on_event()

            buf = Buffer(document=Document(self._draft_text, len(self._draft_text)))
            kb = KeyBindings()
            prompt_active = Condition(lambda: self._active_prompt is not None)
            kb.add(Keys.BackTab)(lambda e: (self.permission_mode.toggle(), e.app.invalidate()))

            def _resolve_prompt(key: str, event) -> None:
                p = self._active_prompt
                if p is None:
                    return
                self._active_prompt = None
                p.on_choice(key)
                event.app.invalidate()

            @kb.add("up", filter=prompt_active)
            @kb.add("k", filter=prompt_active)
            def _prompt_up(event) -> None:
                p = self._active_prompt
                if p is not None and p.options:
                    p.selected = (p.selected - 1) % len(p.options)
                    event.app.invalidate()

            @kb.add("down", filter=prompt_active)
            @kb.add("j", filter=prompt_active)
            def _prompt_down(event) -> None:
                p = self._active_prompt
                if p is not None and p.options:
                    p.selected = (p.selected + 1) % len(p.options)
                    event.app.invalidate()

            for _digit in "123456789":
                @kb.add(_digit, filter=prompt_active)
                def _prompt_digit(event, d=_digit) -> None:
                    p = self._active_prompt
                    idx = int(d) - 1
                    if p is not None and 0 <= idx < len(p.options):
                        _resolve_prompt(p.options[idx][0], event)

            def _matching_commands() -> list[tuple[str, str]]:
                raw = buf.text.lstrip()
                if not raw.startswith("/") or " " in raw:
                    return []
                q = raw.casefold()
                return [(c, d) for c, d in SLASH_COMMANDS if c.startswith(q)][:6]

            def _completion_lines() -> FormattedText:
                matches = _matching_commands()
                if not matches:
                    return FormattedText([])
                frags: list[tuple[str, str]] = []
                for idx, (cmd_name, desc) in enumerate(matches):
                    if idx > 0:
                        frags.append(("", "\n"))
                    frags.append(("class:toolbar.model", f"  {cmd_name:<10} "))
                    frags.append(("class:meta", desc))
                return FormattedText(frags)

            @kb.add("tab")
            def _tab_complete(event) -> None:
                matches = _matching_commands()
                if matches:
                    target = matches[0][0]
                    buf.document = Document(target, len(target))
                    event.app.invalidate()

            @kb.add("c-o")
            def _toggle_expand(event) -> None:
                if self._active_prompt is not None:
                    return
                self._draft_text = buf.text
                if self.on_toggle_expand is not None:
                    self.on_toggle_expand()
                if self.tool_display is not None and self.tool_display.entries:
                    event.app.exit(result=_EXPAND_SENTINEL)
                    return
                expanded = self.tool_display.toggle() if self.tool_display is not None else False
                self.transient_notice = f"工具默认显示已切换为{'展开' if expanded else '折叠'}（当前尚无调用记录）"
                event.app.invalidate()

            @kb.add("escape")
            def _esc_interrupt(event) -> None:
                if self._active_prompt is not None:
                    _resolve_prompt(self._active_prompt.cancel_key, event)
                    return
                if self.is_busy is not None and self.is_busy() and self.on_interrupt is not None:
                    self.on_interrupt()
                    event.app.invalidate()

            @kb.add("enter")
            def _submit(event) -> None:
                if self._active_prompt is not None:
                    p = self._active_prompt
                    _resolve_prompt(p.options[p.selected][0], event)
                    return
                self._draft_text = ""
                text = buf.text
                self.transient_notice = ""
                self._scroll_offset = 0
                if self.on_submit is not None:
                    buf.document = Document("", 0)
                    action = self.on_submit(text)
                    if action is not None:
                        event.app.exit(result=action)
                    else:
                        event.app.invalidate()
                    return
                event.app.exit(result=text)

            @kb.add("c-c")
            def _ctrl_c(event) -> None:
                self._draft_text = ""
                self._active_prompt = None
                event.app.exit(exception=KeyboardInterrupt())

            @kb.add("c-d")
            def _ctrl_d(event) -> None:
                if self._active_prompt is not None or buf.text:
                    return
                self._draft_text = ""
                event.app.exit(exception=EOFError())

            def _estimate_input_rows(width: int) -> int:
                usable = max(1, width - 2)
                rows_used = 0
                for raw_ln in (buf.text or "").replace("\t", "    ").split("\n"):
                    ln_w = sum(max(0, get_cwidth(ch)) for ch in raw_ln)
                    rows_used += max(1, (ln_w + usable - 1) // usable)
                return min(6, max(1, rows_used))

            def _viewport_rows() -> int:
                cols, rows = self._terminal_size()
                body_rows = (
                    len(self._inline_prompt_lines())
                    if self._active_prompt is not None
                    else _estimate_input_rows(cols)
                )
                overhead = (
                    (1 if self.activity_text else 0)
                    + 1  # breathing row above top rule
                    + 1  # top rule
                    + body_rows
                    + 1  # bottom rule
                    + 1  # breathing row below bottom rule
                    + 1  # status line
                    + (0 if self._active_prompt is not None else len(_matching_commands()))
                )
                return max(1, rows - overhead)

            def _scroll_by(delta: int) -> None:
                if self.transcript is None:
                    return
                cols, _ = self._terminal_size()
                total = len(self.transcript.render_lines(cols))
                vrows = _viewport_rows()
                max_offset = max(0, total - vrows)
                self._scroll_offset = max(0, min(max_offset, self._scroll_offset + delta))
                self.refresh()

            def _transcript_fragments() -> FormattedText:
                if self.transcript is None:
                    return FormattedText([])
                cols, _ = self._terminal_size()
                lines = self.transcript.render_lines(cols)
                vrows = _viewport_rows()
                if len(lines) <= vrows:
                    self._scroll_offset = 0
                    visible = lines
                else:
                    max_offset = len(lines) - vrows
                    self._scroll_offset = max(0, min(self._scroll_offset, max_offset))
                    end = len(lines) - self._scroll_offset
                    start = max(0, end - vrows)
                    visible = lines[start:end]
                frags: list[tuple[str, str]] = []
                for idx, ln in enumerate(visible):
                    if idx > 0:
                        frags.append(("", "\n"))
                    frags.extend(ln)
                return FormattedText(frags)

            @kb.add("pageup")
            def _scroll_up(event) -> None:
                _scroll_by(max(1, _viewport_rows() - 2))

            @kb.add("pagedown")
            def _scroll_down(event) -> None:
                _scroll_by(-max(1, _viewport_rows() - 2))

            def _line_prefix(line_number: int, wrap_count: int) -> FormattedText:
                if line_number == 0 and wrap_count == 0:
                    return FormattedText([("class:prompt.arrow", "❯ ")])
                return FormattedText([("class:prompt.box", "  ")])

            input_win = Window(
                content=BufferControl(buffer=buf),
                get_line_prefix=_line_prefix,
                height=lambda: Dimension.exact(0) if self._active_prompt is not None else Dimension(min=1, max=6),
                wrap_lines=True,
            )
            prompt_win = Window(
                content=FormattedTextControl(self._inline_prompt_fragments),
                height=lambda: Dimension.exact(len(self._inline_prompt_lines())),
                always_hide_cursor=True,
            )
            activity_win = Window(
                content=FormattedTextControl(self._activity_line),
                height=lambda: Dimension.exact(1) if self.activity_text else Dimension.exact(0),
            )
            completions_win = Window(
                content=FormattedTextControl(_completion_lines),
                height=lambda: Dimension.exact(0 if self._active_prompt is not None else len(_matching_commands())),
            )
            dock_children = [
                activity_win,
                Window(content=FormattedTextControl(lambda: FormattedText([])), height=1),
                Window(content=FormattedTextControl(self._rule_line), height=1),
                prompt_win,
                input_win,
                Window(content=FormattedTextControl(self._rule_line), height=1),
                Window(content=FormattedTextControl(lambda: FormattedText([])), height=1),
                Window(content=FormattedTextControl(self._status_line), height=1),
                completions_win,
            ]
            use_full_screen = self.transcript is not None
            if use_full_screen:
                transcript_win = Window(
                    content=_TranscriptControl(_transcript_fragments, _scroll_by),
                    height=Dimension(weight=1),
                    always_hide_cursor=True,
                    wrap_lines=False,
                )
                root = HSplit([transcript_win, *dock_children])
            else:
                root = HSplit(dock_children)
            app: Application[str] = Application(
                layout=Layout(root, focused_element=input_win),
                key_bindings=kb,
                style=TUI_STYLE,
                full_screen=use_full_screen,
                mouse_support=use_full_screen,
                erase_when_done=True,
            )
            with self._lock:
                if self._event_pending:
                    self._event_pending = False
                    if self.on_event is None:
                        return _EVENT_SENTINEL
            if self.on_event is not None:
                self.on_event()
                self._app = app
            try:
                result = app.run()
                if result == _EVENT_SENTINEL:
                    self._draft_text = buf.text
                    with self._lock:
                        self._event_pending = False
                return result
            finally:
                with self._lock:
                    if self._app is app:
                        self._app = None


def _printable(text: str) -> str:
    return "".join(c if c.isprintable() or c in "\n\t" else c.encode("unicode_escape").decode("ascii") for c in text)


def _console(*, color: bool | None = None, file=None) -> Console:
    out = file or sys.stdout
    enabled = out.isatty() and "NO_COLOR" not in os.environ if color is None else color
    return Console(file=out, force_terminal=enabled, no_color=not enabled, highlight=False, soft_wrap=True, theme=CLAUDE_CODE_THEME)


def _echo_user_message(text: str, *, color: bool, transcript: _TranscriptBuffer | None = None) -> None:
    """Print the submitted user prompt as a calm Claude Code-style shaded bar above the reply."""
    if not text.strip():
        return
    if transcript is not None:
        transcript.append_user_message(text)
        return
    if not color:
        print(f"❯ {text}", flush=True)
        return
    width = max(40, shutil.get_terminal_size((80, 24)).columns)
    padded = f"❯ {text}"
    pad = max(0, width - sum(max(0, get_cwidth(ch)) for ch in padded))
    line = Text(padded + " " * pad, style="#e5e5e5 on #262626")
    _console(color=True).print(line)


def _ask(prompt_text: str, read_input: Callable[[str], str] | None = None) -> str:
    return read_input(prompt_text).strip() if read_input is not None else input(f"{prompt_text} › ").strip()


def _use_tui_menu(read_input: Callable[[str], str] | None) -> bool:
    return is_interactive_tty() and (read_input is None or getattr(read_input, "__name__", "") == "read")


def _show_info_lines(title: str, lines: list[str], read_input: Callable[[str], str] | None) -> None:
    if _use_tui_menu(read_input):
        run_interactive_menu(title=title, items_provider=lambda: [MenuItem(str(i), l) for i, l in enumerate(lines)], footer_hints=(("Esc/q/Enter", "关闭"),))
    else:
        print("\n".join(lines))


def _summarize_tool_args(arguments: dict) -> str:
    if not arguments:
        return ""
    for key in ("path", "command", "query", "url", "pattern", "skill_id", "name", "question", "goal", "task"):
        if isinstance(arguments.get(key), str):
            val = " ".join(arguments[key].split())
            return f'{key}="{val[:45] + "..." if len(val) > 48 else val}"'
    raw = json.dumps(arguments, ensure_ascii=False)
    return raw[:48] + ("..." if len(raw) > 48 else "")


def _summarize_tool_output(result: ToolResult) -> str:
    content = _printable(result.content).strip()
    if not content:
        return "空结果"
    lines = content.splitlines()
    first = " ".join(lines[0].split())
    head = first[:49] + "..." if len(first) > 52 else first
    return f"{head} (共 {len(lines)} 行)" if len(lines) > 1 else head


def _print_tool_start(
    call: ToolCall, arguments: dict, *, color: bool, display: ToolDisplayController | None = None,
    transcript: _TranscriptBuffer | None = None,
) -> None:
    if display is not None:
        display.record_start(call, arguments)
    if color and not (display and display.expanded):
        return
    params = json.dumps(arguments, ensure_ascii=False, indent=2)
    if color:
        panel = Panel(Syntax(params, "json", theme="ansi_dark", word_wrap=True), title=f"[bold #e5e5e5]{call.name}[/]", title_align="left", border_style="#525252", box=box.ROUNDED, padding=(0, 1))
        if transcript is not None:
            transcript.append(panel)
        else:
            _console(color=True).print(panel)
    elif transcript is not None:
        transcript.append_text(f"[Tool] {call.name}\n{params}")
    else:
        print(f"[Tool] {call.name}\n{params}", flush=True)


def _print_tool_result(
    call: ToolCall, result: ToolResult, *, color: bool, display: ToolDisplayController | None = None,
    transcript: _TranscriptBuffer | None = None,
) -> None:
    entry = display.record_result(call, result) if display is not None else ToolLogEntry(call, {}, result)
    content, ok = _printable(result.content), result.error_code is None
    if color and not (display and display.expanded):
        arg_s, out_s = _summarize_tool_args(entry.arguments), _summarize_tool_output(result)
        call_repr = f"{call.name}({arg_s})" if arg_s else call.name
        line = (
            f"  [#e5e5e5]▸ {call_repr}[/] [#737373]· {out_s} (Ctrl+O 展开)[/]"
            if ok else f"  [#ef4444]▸ {call_repr} [{result.error_code}][/] [#737373]· {out_s} (Ctrl+O 展开)[/]"
        )
        if transcript is not None:
            transcript.append(line)
        else:
            _console(color=True).print(line)
        return
    if color:
        panel = Panel(
            Text(content or "（空结果）", style="#d4d4d4" if ok else "#fca5a5"),
            title=f"[bold #e5e5e5]{call.name} · 完成[/]" if ok else f"[bold #ef4444]{call.name} · {result.error_code}[/]",
            title_align="left", border_style="#525252" if ok else "#991b1b", box=box.ROUNDED, padding=(0, 1),
        )
        if transcript is not None:
            transcript.append(panel)
        else:
            _console(color=True).print(panel)
        return
    header = f"[Tool ✓] {call.name} 成功" if ok else f"[Tool ✗] {call.name} 失败 [{result.error_code}]"
    body = "  " + (content.replace("\n", "\n  ") if content else "（空结果）")
    if transcript is not None:
        transcript.append_text(f"{header}\n{body}")
    else:
        print(header, flush=True)
        print(body, flush=True)


def _show_tool_inspector(display: ToolDisplayController, *, color: bool) -> None:
    if not display.entries:
        if not is_interactive_tty():
            print("当前还没有工具调用记录。")
        return
    if is_interactive_tty():
        def on_act(action: str, item: MenuItem | None, _idx: int):
            if action in {"t", "0"}:
                return f"默认工具显示已切换为：{'展开详细面板' if display.toggle() else '单行折叠摘要'}"
            if item and action in {"enter", "space", "v"}:
                e: ToolLogEntry = item.payload
                out = _printable(e.result.content) if e.result else "（尚未返回结果）"
                return f"__DETAIL__:【工具】{e.call.name}\n【参数】\n{json.dumps(e.arguments, ensure_ascii=False, indent=2)}\n\n【输出】\n{out}"
            return None

        run_interactive_menu(
            title=f"工具调用详情查看器 (/expand) · 默认: {'展开' if display.expanded else '折叠'}",
            items_provider=lambda: [
                MenuItem(
                    str(i), f"{e.call.name}({_summarize_tool_args(e.arguments)})",
                    tag="✓ 成功" if (e.result and e.result.error_code is None) else (f"✗ {e.result.error_code}" if e.result else "运行中"),
                    meta=_summarize_tool_output(e.result) if e.result else "", payload=e,
                )
                for i, e in enumerate(display.entries, 1)
            ],
            footer_hints=(("↑/↓/鼠标", "选择"), ("Enter", "查看详情"), ("t", "切换默认展开"), ("Esc/q", "关闭")),
            on_key_action=on_act, initial_index=len(display.entries) - 1,
        )
        return
    is_exp = display.toggle()
    print(f"工具详情显示已切换为：{'展开' if is_exp else '折叠'}。")
    if is_exp and display.entries:
        last = display.entries[-1]
        _print_tool_start(last.call, last.arguments, color=color)
        if last.result:
            _print_tool_result(last.call, last.result, color=color)


def choose_model(
    models: dict[str, str], active_model: str, *, read_input: Callable[[str], str] | None = None,
    config_label: str = "",
) -> str:
    if _use_tui_menu(read_input):
        aliases = list(models)
        subtitle = f"配置: {config_label} · 切换后保留聊天历史" if config_label else "切换后保留聊天历史"
        outcome = run_interactive_menu(
            title="选择对话模型 (/model)", subtitle=subtitle,
            items_provider=lambda: [MenuItem(a, models[a], tag="当前" if a == active_model else a) for a in aliases],
            footer_hints=(("↑/↓/鼠标", "选择"), ("Enter", "确认切换"), ("Esc/q", "返回")),
            initial_index=aliases.index(active_model) if active_model in aliases else 0,
        )
        return outcome.item.key if outcome and outcome.item else ""
    choices = {str(n): a for n, a in enumerate(models, 1)}
    for n, a in choices.items():
        print(f"  {n}. {models[a]} [{a}]{'（当前）' if a == active_model else ''}")
    choice = _ask("输入编号或模型别名，回车返回", read_input)
    return choices.get(choice, choice)


def _print_box(title: str, body: str, border: str, rich: bool, console: Console) -> None:
    if rich:
        console.print(Panel(Text(body, style="#f8fafc"), title=f"[bold]{title}[/]", title_align="left", border_style=border, box=box.ROUNDED, padding=(1, 2)))
    else:
        print(f"\n╭─ {title} ─╮\n{body}\n╰{'─' * (len(title) + 8)}╯")


def _print_assistant_markdown(console: Console, text: str) -> None:
    cleaned = _printable(text).strip()
    if not cleaned:
        return
    console.print()
    grid = Table.grid(padding=(0, 1))
    grid.add_column(width=1, no_wrap=True)
    grid.add_column(ratio=1)
    grid.add_row(Text("●", style="#e5e5e5"), Markdown(cleaned))
    console.print(grid)
    console.print()


class _StreamPrinter:
    """Updates live status preview while streaming and prints borderless Markdown once on completion."""

    def __init__(
        self,
        *,
        color: bool,
        on_activity: Callable[[str], None] | None = None,
        transcript: _TranscriptBuffer | None = None,
    ) -> None:
        self._color = color
        self._on_activity = on_activity
        self._transcript = transcript
        self._lock = threading.Lock()
        self._chunks: list[str] = []
        self._active = False
        self._live: Live | None = None
        self._live_console: Console | None = None

    @staticmethod
    def _preview(text: str) -> Text:
        preview = Text()
        preview.append("● ", style="#e5e5e5")
        preview.append(_printable(text), style="#d4d4d4")
        return preview

    def _stop_live(self) -> None:
        if self._live is not None:
            try:
                self._live.stop()
            except Exception:
                pass
            self._live = None

    def _emit_final(self, text: str) -> None:
        if self._on_activity is not None:
            self._on_activity("")
        if self._transcript is not None:
            self._transcript.append_markdown(text)
            return
        console = self._live_console or _console(color=True)
        self._live_console = None
        _print_assistant_markdown(console, text)

    def reset(self) -> None:
        with self._lock:
            self._stop_live()
            self._live_console = None
            self._chunks.clear()
            self._active = False
        if self._transcript is not None:
            self._transcript.clear_streaming_markdown()
        if self._on_activity is not None:
            self._on_activity("")

    def on_delta(self, text: str) -> None:
        if not text:
            return
        activity_msg = ""
        streamed_text = ""
        with self._lock:
            self._chunks.append(text)
            if self._on_activity is not None:
                first_chunk = not self._active
                self._active = True
                streamed_text = "".join(self._chunks)
                if first_chunk:
                    activity_msg = "● 正在输出..."
            elif self._color:
                if not self._active:
                    self._active = True
                    self._live_console = _console(color=True)
                    self._live = Live(
                        self._preview("".join(self._chunks)),
                        console=self._live_console,
                        auto_refresh=False,
                        transient=True,
                        vertical_overflow="ellipsis",
                    )
                    self._live.start()
                elif self._live is not None:
                    self._live.update(self._preview("".join(self._chunks)), refresh=True)
                return
            else:
                if not self._active:
                    self._active = True
                    sys.stdout.write("MiniCC › ")
                sys.stdout.write(text)
                sys.stdout.flush()
                return
        if streamed_text and self._transcript is not None:
            self._transcript.update_streaming_markdown(streamed_text)
        if activity_msg and self._on_activity is not None:
            self._on_activity(activity_msg)

    def flush_line(self) -> None:
        with self._lock:
            if not self._active:
                return
            text = "".join(self._chunks)
            has_activity = self._on_activity is not None
            live = self._live
            if live is not None:
                self._stop_live()
            self._chunks.clear()
            self._active = False
        if has_activity and self._on_activity is not None:
            self._on_activity("")
            if self._transcript is not None:
                self._transcript.append_markdown(text)
            else:
                _print_assistant_markdown(_console(color=self._color), text)
        elif live is not None:
            self._emit_final(text)
        else:
            sys.stdout.write("\n")
            sys.stdout.flush()

    def finish_if_matches(self, final_text: str) -> bool:
        with self._lock:
            if not self._active:
                return False
            streamed = "".join(self._chunks)
            has_activity = self._on_activity is not None
            live = self._live
            if live is not None:
                self._stop_live()
            self._chunks.clear()
            self._active = False
        if has_activity and self._on_activity is not None:
            self._on_activity("")
            if self._transcript is not None:
                self._transcript.append_markdown(final_text)
            else:
                _print_assistant_markdown(_console(color=self._color), final_text)
            return True
        if live is not None:
            self._emit_final(final_text)
            return True
        sys.stdout.write("\n")
        sys.stdout.flush()
        return streamed == final_text


def show_result(
    session: ChatSession, result: str | TurnPause, *,
    permission_mode: PermissionModeController | None = None, read_input: Callable[[str], str] | None = None,
    stream_printer: _StreamPrinter | None = None,
    transcript: _TranscriptBuffer | None = None,
) -> None:
    console, rich = _console(), sys.stdout.isatty()
    while isinstance(result, (ApprovalRequest, ClarificationRequest)):
        if stream_printer is not None:
            stream_printer.flush_line()
        if isinstance(result, ApprovalRequest):
            preview = _printable(result.preview)
            title = "🚨 【高危提权审批】需要你的明确批准" if result.elevated else "🛡️ 需要你的批准"
            if _use_tui_menu(read_input):
                items = [MenuItem("yes", "✓ 批准并执行本次操作", tag="Yes"), MenuItem("no", "✗ 拒绝本次操作", tag="No")]
                if not result.elevated and permission_mode is not None:
                    items.append(MenuItem("auto", "⚡ 批准并切换本会话为 Auto", tag="Auto"))
                items.append(MenuItem("cancel", "⏹ 结束当前轮次 (/cancel)", tag="Cancel"))
                outcome = run_interactive_menu(
                    title=title, subtitle=preview.replace("\n", " ↵ ")[:90], items_provider=lambda: items,
                    footer_hints=(("↑/↓/鼠标", "移动"), ("Enter", "确认"), ("v", "预览"), ("Esc", "拒绝")),
                    on_key_action=lambda act, it, ix: (
                        f"__DETAIL__:{preview}" if act == "v" else (MenuOutcome(act, ix, it) if act in {"enter", "space"} else None)
                    ),
                )
                key = outcome.item.key if outcome and outcome.item else "no"
                if key == "cancel":
                    session.cancel()
                    print("当前轮次已结束。")
                    return
                if key == "auto" and permission_mode is not None:
                    permission_mode.set("auto")
                result = session.answer_approval(key in {"yes", "auto"})
                continue

            _print_box(title if rich else "工具审批：请作出选择", preview, "#ef4444" if result.elevated else "#f59e0b", rich, console)
            while True:
                if read_input is not None:
                    ans = read_input("批准操作？ yes 执行 · no 拒绝 · a 切换 Auto 并执行 · /cancel 结束").strip().lower()
                elif rich:
                    console.print("[bold yellow]批准操作？[/] [green]yes[/] 执行 · [red]no[/] 拒绝 · 回车默认拒绝 · /cancel 结束", end="\n› ")
                    ans = input().strip().lower()
                else:
                    ans = input("选择 yes 批准 / no 拒绝（回车默认拒绝，/cancel 结束本轮） › ").strip().lower()
                if ans == "/cancel":
                    session.cancel()
                    print("当前轮次已结束。")
                    return
                if ans in {"a", "auto"} and permission_mode is not None and not result.elevated:
                    permission_mode.set("auto")
                    result = session.answer_approval(True)
                    break
                if ans in {"y", "yes", "1", "n", "no", "2", ""}:
                    result = session.answer_approval(ans in {"y", "yes", "1"})
                    break
                print("请选择 yes/y/1 批准、no/n/2 拒绝，或 a 切换 Auto 并执行。")
        else:
            question = _printable(result.question)
            opts = "\n".join(f"  {i}. {o}" for i, o in enumerate(result.options, 1))
            body = question + (f"\n\n候选选项：\n{opts}" if opts else "")
            if _use_tui_menu(read_input) and result.options:
                c_items = [MenuItem(o, o, tag=f"选项 {i}") for i, o in enumerate(result.options, 1)]
                if result.allow_custom:
                    c_items.append(MenuItem("__custom__", "✎ 输入自定义回答...", tag="自定义"))
                c_items.append(MenuItem("__cancel__", "⏹ 结束当前轮次 (/cancel)", tag="取消"))
                outcome = run_interactive_menu(title=f"💬 澄清问题：{question}", items_provider=lambda: c_items, footer_hints=(("↑/↓/鼠标", "选择"), ("Enter", "确认")))
                if not outcome or not outcome.item or outcome.item.key == "__cancel__":
                    session.cancel()
                    print("当前轮次已结束。")
                    return
                ans_text = transient_input("请输入自定义回答") if outcome.item.key == "__custom__" else outcome.item.key
                if not ans_text:
                    session.cancel()
                    return
                result = session.answer_clarification(ans_text)
                continue

            _print_box("💬 需要你的澄清回答" if rich else "澄清问题", body, "#a78bfa", rich, console)
            while True:
                raw_ans = _ask("输入选项编号或自定义回答（/cancel 结束本轮）", read_input)
                if raw_ans.lower() == "/cancel":
                    session.cancel()
                    print("当前轮次已结束。")
                    return
                if raw_ans.isdigit() and 1 <= int(raw_ans) <= len(result.options):
                    result = session.answer_clarification(result.options[int(raw_ans) - 1])
                    break
                if raw_ans and (result.allow_custom or not result.options):
                    result = session.answer_clarification(raw_ans)
                    break
                print("请输入有效的选项编号或回答内容。")

    if isinstance(result, RetryRequest):
        if stream_printer is not None:
            stream_printer.flush_line()
        msg = f"{result.message}\n输入 /retry 重试、/model 切换模型后重试，或 /cancel 结束本轮。"
        if transcript is not None:
            transcript.append(Panel(Text(msg), title="[bold #f59e0b]⏸ 本轮暂停[/]", border_style="#f59e0b", box=box.ROUNDED))
        elif rich:
            _console(file=sys.stderr).print(Panel(Text(msg), title="[bold #f59e0b]⏸ 本轮暂停[/]", border_style="#f59e0b", box=box.ROUNDED))
        else:
            print(msg.replace("\n", " "), file=sys.stderr)
    elif stream_printer is not None and stream_printer.finish_if_matches(result):
        return
    elif transcript is not None:
        transcript.append_markdown(result)
    elif rich:
        _print_assistant_markdown(console, result)
    else:
        print(f"MiniCC › {result}", flush=True)


def run_terminal_chat(
    session: ChatSession, *, active_model: str, models: dict[str, str], select_model: Callable[[str], None],
    memory: MemoryManager | None = None, skill_registry: SkillRegistry | None = None,
    tool_registry: ToolRegistry | None = None, mcp_manager: McpManager | None = None,
    models_config_path: Path | None = None,
) -> None:
    terminal = sys.stdin.isatty() and sys.stdout.isatty()
    color = terminal and "NO_COLOR" not in os.environ
    permission_mode = PermissionModeController()
    tool_display = ToolDisplayController(expanded=False)
    transcript = _TranscriptBuffer(color=color) if terminal else None
    pending_queue: deque[str] = deque()
    turn_events: queue.Queue[tuple[str, object]] = queue.Queue()
    pending_modal_results: deque[object] = deque()
    state_lock = threading.Lock()
    worker_thread: threading.Thread | None = None
    turn_started_at: float | None = None
    activity_base: list[str] = [""]
    ticker_stop = threading.Event()
    ticker_thread: threading.Thread | None = None
    terminal_input: TerminalInput | None = None

    def _update_activity(raw: str) -> None:
        with state_lock:
            activity_base[0] = raw
            started = turn_started_at
        if terminal_input is None:
            return
        if not raw:
            terminal_input.set_activity("")
            return
        elapsed = int(time.monotonic() - started) if started is not None else 0
        suffix = f" ({elapsed}s)" if elapsed > 0 else ""
        terminal_input.set_activity(f"{raw.replace('● ', '✳ ')}{suffix}")

    def _stop_ticker() -> None:
        nonlocal ticker_thread
        with state_lock:
            ticker_stop.set()
            ticker_thread = None

    def _start_ticker() -> None:
        nonlocal ticker_thread, ticker_stop
        _stop_ticker()
        stop_event = threading.Event()
        with state_lock:
            ticker_stop = stop_event

        def _tick() -> None:
            while not stop_event.wait(1.0):
                with state_lock:
                    if worker_thread is None or not activity_base[0]:
                        return
                    current_raw = activity_base[0]
                _update_activity(current_raw)

        t = threading.Thread(target=_tick, name="minicc-tui-ticker", daemon=True)
        with state_lock:
            ticker_thread = t
        t.start()

    def _start_bg_turn(starter: Callable[[], str | TurnPause]) -> None:
        nonlocal worker_thread, turn_started_at
        with state_lock:
            turn_started_at = time.monotonic()
        stream_printer.reset()
        _update_activity("✳ 思考中...")
        _start_ticker()

        def _worker() -> None:
            try:
                res = starter()
                turn_events.put(("ok", res))
            except (ValueError, RuntimeError, OSError) as err:
                turn_events.put(("err", err))
            except Exception as err:
                turn_events.put(("err", RuntimeError(str(err))))
            finally:
                if terminal_input is not None:
                    terminal_input.wake_for_event()

        t = threading.Thread(target=_worker, name="minicc-turn-worker", daemon=True)
        with state_lock:
            worker_thread = t
        t.start()

    def _drain_turn_events(*, allow_modal_exit: bool = False) -> None:
        nonlocal worker_thread, turn_started_at
        while True:
            try:
                kind, payload = turn_events.get_nowait()
            except queue.Empty:
                break
            _stop_ticker()
            with state_lock:
                elapsed = (time.monotonic() - turn_started_at) if turn_started_at is not None else None
                turn_started_at = None
                wt = worker_thread
                worker_thread = None
            if wt is not None and not wt.is_alive():
                wt.join(timeout=0)
            _update_activity("")
            if kind == "err":
                stream_printer.flush_line()
                if transcript is not None:
                    transcript.append(Panel(Text(str(payload)), title="[bold #ef4444]本轮失败[/]", border_style="#ef4444", box=box.ROUNDED))
                elif color:
                    _console(file=sys.stderr).print(Panel(Text(str(payload)), title="[bold #ef4444]本轮失败[/]", border_style="#ef4444", box=box.ROUNDED))
                else:
                    print(f"本轮失败。{payload}", file=sys.stderr)
            elif terminal_input is not None and isinstance(payload, ApprovalRequest):
                stream_printer.flush_line()
                title = "高危提权审批 · 需要你的明确批准" if payload.elevated else "需要你的批准"
                options: list[tuple[str, str]] = [
                    ("yes", "✓ 批准并执行本次操作"),
                    ("no", "✗ 拒绝本次操作"),
                ]
                if not payload.elevated:
                    options.append(("auto", "⚡ 批准并切换本会话为 Auto"))
                options.append(("cancel", "⏹ 结束当前轮次 (/cancel)"))

                def _on_approval(key: str) -> None:
                    if key == "cancel":
                        session.cancel()
                        if transcript is not None:
                            transcript.append("[#737373]⏹ 已结束当前轮次。[/]")
                        return
                    if key == "auto":
                        permission_mode.set("auto")
                    approved = key in {"yes", "auto"}
                    _start_bg_turn(lambda ok=approved: session.answer_approval(ok))

                terminal_input.show_inline_prompt(_InlinePrompt(
                    title=title,
                    preview=payload.preview,
                    options=options,
                    on_choice=_on_approval,
                    cancel_key="no",
                    elevated=bool(payload.elevated),
                ))
                return
            elif terminal_input is not None and isinstance(payload, ClarificationRequest) and payload.options:
                stream_printer.flush_line()
                c_options: list[tuple[str, str]] = [(o, o) for o in payload.options]
                c_options.append(("__cancel__", "⏹ 结束当前轮次 (/cancel)"))

                def _on_clarify(key: str) -> None:
                    if key == "__cancel__":
                        session.cancel()
                        if transcript is not None:
                            transcript.append("[#737373]⏹ 已结束当前轮次。[/]")
                        return
                    _start_bg_turn(lambda ans=key: session.answer_clarification(ans))

                terminal_input.show_inline_prompt(_InlinePrompt(
                    title=f"澄清问题：{payload.question}",
                    preview="",
                    options=c_options,
                    on_choice=_on_clarify,
                    cancel_key="__cancel__",
                ))
                return
            elif allow_modal_exit and isinstance(payload, (ApprovalRequest, ClarificationRequest)):
                pending_modal_results.append(payload)
                if terminal_input is not None:
                    terminal_input.exit_for_modal(_EVENT_SENTINEL)
                return
            else:
                show_result(session, payload, permission_mode=permission_mode, read_input=read_fn, stream_printer=stream_printer, transcript=transcript)  # type: ignore[arg-type]
                if transcript is not None and isinstance(payload, str):
                    stamp = time.strftime("%H:%M")
                    meta = f"✻ 完成 · 耗时 {elapsed:.1f}s · {stamp}" if elapsed is not None else f"✻ 完成 · {stamp}"
                    transcript.append(f"[#737373]{meta}[/]")
        if worker_thread is None and pending_queue:
            nxt = pending_queue.popleft()
            if terminal_input is not None:
                terminal_input.queued_count = len(pending_queue)
            if terminal and nxt.strip():
                _echo_user_message(nxt.strip(), color=color, transcript=transcript)
            _start_bg_turn(lambda msg=nxt: session.retry() if msg.strip() == "/retry" else session.send(msg))

    def _handle_interrupt() -> None:
        if worker_thread is not None:
            session.request_cancel()
            if terminal_input is not None:
                terminal_input.transient_notice = "已请求中断当前轮次"

    def _handle_inline_submit(line: str) -> str | None:
        nonlocal active_model
        command = line.split(maxsplit=1)
        if not command:
            return None
        cmd, arg = command[0], (command[1].strip() if len(command) == 2 else "")
        if cmd == "/cancel":
            msg = "当前轮次已结束。" if session.cancel() else "当前没有进行中的轮次。"
            if terminal_input is not None:
                terminal_input.transient_notice = msg
            if worker_thread is not None:
                session.request_cancel()
            return None
        if worker_thread is not None and cmd not in {"/expand", "/help", "/context", "/task"}:
            pending_queue.append(line)
            if terminal_input is not None:
                terminal_input.queued_count = len(pending_queue)
                terminal_input.transient_notice = f"当前正在输出，已排队 {len(pending_queue)} 条（Esc 可中断）"
            return None
        if cmd in {"/expand", "/memory", "/tools", "/tool", "/skill", "/mcp", "/task", "/context", "/compact", "/resume", "/help"}:
            return line
        if cmd == "/model":
            if not arg:
                return line
            try:
                select_model(arg)
            except (ValueError, RuntimeError) as error:
                if terminal_input is not None:
                    terminal_input.transient_notice = f"切换失败：{error}"
            else:
                active_model = arg
                suffix = "（输入 /retry 用新模型继续本轮）" if session.has_pending_checkpoint else ""
                if terminal_input is not None:
                    terminal_input.active_model = arg
                    terminal_input.transient_notice = f"已切换到 {_format_model_display(arg, models)}{suffix}"
            return None
        if cmd in {"/mode", "/plan", "/goal"}:
            target_mode = cmd[1:] if cmd in {"/plan", "/goal"} else arg.casefold()
            if not target_mode:
                return line
            if target_mode not in {"normal", "plan", "goal"}:
                if terminal_input is not None:
                    terminal_input.transient_notice = f"当前运行模式：{session.mode}。用法：/mode normal|plan|goal"
                return None
            session.set_mode(target_mode)
            if terminal_input is not None:
                terminal_input.transient_notice = f"模式已切换为 {target_mode.upper()}"
            extra_prompt = arg if cmd in {"/plan", "/goal"} else ""
            if extra_prompt:
                if target_mode == "goal":
                    TaskStateStore(state_root() / "projects" / project_identity(Path.cwd()) / "task.json").set_goal(extra_prompt)
                _echo_user_message(extra_prompt, color=color, transcript=transcript)
                _start_bg_turn(lambda p=extra_prompt: session.send(p))
            return None
        if cmd == "/hitl":
            target = {"default": "default", "on": "default", "auto": "auto", "off": "auto"}.get(arg.casefold())
            if target is None:
                if terminal_input is not None:
                    terminal_input.transient_notice = "用法：/hitl default|auto"
            else:
                permission_mode.set(target)
                if terminal_input is not None:
                    terminal_input.transient_notice = f"权限模式已切换为 {permission_mode.mode.upper()}"
            return None
        if cmd == "/new":
            try:
                session.new_chat()
                tool_display.entries.clear()
                if transcript is not None:
                    transcript.clear()
                    _populate_banner()
                if terminal_input is not None:
                    terminal_input.transient_notice = "已开始新聊天；之前的原始记录已归档，相关 Memory 仍可使用。"
            except (OSError, RuntimeError) as error:
                if terminal_input is not None:
                    terminal_input.transient_notice = str(error)
            return None
        if line.strip().casefold() in {"y", "yes", "n", "no"}:
            if terminal_input is not None:
                terminal_input.transient_notice = "当前没有待处理的工具审批；这次选择没有发送给模型，也没有批准任何操作。"
            return None
        if line.strip():
            _echo_user_message(line.strip(), color=color, transcript=transcript)
            _start_bg_turn(lambda msg=line: session.retry() if msg.strip() == "/retry" else session.send(msg))
        return None

    terminal_input = TerminalInput(
        permission_mode,
        active_model,
        models=models,
        mode_getter=lambda: session.mode,
        context_status_getter=lambda: session.context_status,
        tool_display=tool_display,
        transcript=transcript,
        on_submit=_handle_inline_submit,
        on_event=lambda: _drain_turn_events(allow_modal_exit=True),
        on_interrupt=_handle_interrupt,
        is_busy=lambda: worker_thread is not None,
    ) if terminal else None
    stream_printer = _StreamPrinter(
        color=color,
        on_activity=(_update_activity if terminal_input else None),
        transcript=transcript,
    )
    read_fn = terminal_input.read if terminal_input else None
    tools = tool_registry if tool_registry is not None else session.registry
    session.set_approval_policy(permission_mode.approval_policy if terminal else lambda: "deny")
    session.set_on_text_delta(stream_printer.on_delta)
    session.set_tool_observer(lambda call, args: (stream_printer.flush_line(), _print_tool_start(call, args, color=color, display=tool_display, transcript=transcript)))
    session.set_tool_result_observer(lambda call, res: (stream_printer.flush_line(), _print_tool_result(call, res, color=color, display=tool_display, transcript=transcript)))

    def _populate_banner() -> None:
        if transcript is None:
            return
        transcript.append_dynamic(lambda w: _build_startup_banner(
            active_model=active_model,
            models=models,
            mode=session.mode,
            cwd=Path.cwd(),
            trace_html_path=session.trace_html_path,
            trace_path=session.trace_path,
            width=w,
        ))

    warmup_timer: threading.Timer | None = None
    if terminal and transcript is not None:
        _populate_banner()
        prior = session.recent_display_messages(limit=12)
        if prior:
            transcript.append("[#737373]── 已恢复最近会话记录 ──[/]")
            for role, content in prior:
                if role == "user":
                    _echo_user_message(content, color=color, transcript=transcript)
                else:
                    transcript.append_markdown(content)
        if session.has_pending_checkpoint:
            transcript.append("[bold #f59e0b]⚡ 检测到挂起轮次（checkpoint.json）。输入 /resume 继续处理，或 /cancel 放弃。[/]")
        # Delay heavy litellm import (~2.2s) so initial screen draw and first keystroke stay instant.
        warmup_timer = threading.Timer(0.8, warmup_litellm)
        warmup_timer.daemon = True
        warmup_timer.start()

    try:
        while True:
            while pending_modal_results:
                modal_payload = pending_modal_results.popleft()
                show_result(session, modal_payload, permission_mode=permission_mode, read_input=read_fn, stream_printer=stream_printer, transcript=transcript)  # type: ignore[arg-type]
                if worker_thread is None and pending_queue:
                    nxt = pending_queue.popleft()
                    if terminal_input is not None:
                        terminal_input.queued_count = len(pending_queue)
                    if terminal and nxt.strip():
                        _echo_user_message(nxt.strip(), color=color, transcript=transcript)
                    _start_bg_turn(lambda msg=nxt: session.retry() if msg.strip() == "/retry" else session.send(msg))
            line = terminal_input.read() if terminal_input else input()
            if line == _EVENT_SENTINEL:
                _drain_turn_events()
                continue
            if line == _EXPAND_SENTINEL:
                _show_tool_inspector(tool_display, color=color)
                continue
            command = line.split(maxsplit=1)
            if not command:
                continue
            cmd, arg = command[0], (command[1].strip() if len(command) == 2 else "")

            if cmd == "/cancel":
                msg = "当前轮次已结束。" if session.cancel() else "当前没有进行中的轮次。"
                if terminal_input is not None:
                    terminal_input.transient_notice = msg
                else:
                    print(msg)
                if worker_thread is not None:
                    session.request_cancel()
                continue
            if worker_thread is not None and cmd not in {"/expand", "/help", "/context", "/task"}:
                pending_queue.append(line)
                if terminal_input is not None:
                    terminal_input.queued_count = len(pending_queue)
                    terminal_input.transient_notice = f"当前正在输出，已排队 {len(pending_queue)} 条（输入 /cancel 可中断）"
                continue

            if cmd == "/expand":
                _show_tool_inspector(tool_display, color=color)
            elif cmd == "/model":
                cfg_label = _format_workspace_display(models_config_path) if models_config_path is not None else ""
                alias = arg or choose_model(models, active_model, read_input=read_fn, config_label=cfg_label)
                if alias and alias != active_model:
                    try:
                        select_model(alias)
                    except (ValueError, RuntimeError) as error:
                        if terminal_input is not None:
                            terminal_input.transient_notice = f"切换失败：{error}"
                        else:
                            print(f"切换失败。{error}", file=sys.stderr)
                    else:
                        active_model = alias
                        suffix = "（输入 /retry 用新模型继续本轮）" if session.has_pending_checkpoint else ""
                        if terminal_input:
                            terminal_input.active_model = alias
                            terminal_input.transient_notice = f"已切换到 {_format_model_display(alias, models)}{suffix}"
                        else:
                            print(f"已切换到 {models.get(alias, alias)} [{alias}]。{suffix}", flush=True)
            elif cmd in {"/mode", "/plan", "/goal"}:
                target_mode = cmd[1:] if cmd in {"/plan", "/goal"} else arg.casefold()
                extra_prompt = arg if cmd in {"/plan", "/goal"} else ""
                if not target_mode and _use_tui_menu(read_fn):
                    modes = [("normal", "Normal 标准执行模式"), ("plan", "Plan 只读规划模式"), ("goal", "Goal 自主长任务模式")]
                    outcome = run_interactive_menu(
                        title="切换运行模式 (/mode)", subtitle=f"当前: {session.mode.upper()}",
                        items_provider=lambda: [MenuItem(k, label, tag=k.upper()) for k, label in modes],
                        footer_hints=(("↑/↓/鼠标", "选择"), ("Enter", "切换"), ("Esc/q", "返回")),
                        initial_index=["normal", "plan", "goal"].index(session.mode) if session.mode in {"normal", "plan", "goal"} else 0,
                    )
                    target_mode = outcome.item.key if outcome and outcome.item else ""
                if target_mode not in {"normal", "plan", "goal"}:
                    if not terminal:
                        print(f"当前运行模式：{session.mode}。用法：/mode normal|plan|goal")
                    continue
                session.set_mode(target_mode)
                if terminal_input:
                    terminal_input.transient_notice = f"模式已切换为 {target_mode.upper()}"
                else:
                    print(f"已切换运行模式为：{target_mode}。")
                if extra_prompt:
                    if target_mode == "goal":
                        TaskStateStore(state_root() / "projects" / project_identity(Path.cwd()) / "task.json").set_goal(extra_prompt)
                    if terminal:
                        _echo_user_message(extra_prompt, color=color, transcript=transcript)
                        _start_bg_turn(lambda p=extra_prompt: session.send(p))
                    else:
                        _safe_run_turn(session, lambda: session.send(extra_prompt), permission_mode, read_fn, color, stream_printer)
            elif cmd == "/resume":
                saved = session.list_saved_sessions()
                has_ckpt = session.has_pending_checkpoint and session.pending_pause is not None
                if not saved and not has_ckpt:
                    if terminal_input is not None:
                        terminal_input.transient_notice = "当前没有可恢复的历史会话或挂起断点。"
                    else:
                        print("当前没有可恢复的历史会话或挂起断点。")
                elif has_ckpt and not saved:
                    if terminal:
                        _start_bg_turn(lambda: session.pending_pause)  # type: ignore[arg-type]
                    else:
                        _safe_run_turn(session, lambda: session.pending_pause, permission_mode, read_fn, color, stream_printer)  # type: ignore[arg-type]
                else:
                    def _rel_time(ts: float) -> str:
                        diff = max(0, int(time.time() - ts))
                        if diff < 60:
                            return f"{diff}s ago"
                        if diff < 3600:
                            return f"{diff // 60}m ago"
                        if diff < 86400:
                            return f"{diff // 3600}h ago"
                        return f"{diff // 86400}d ago"

                    items: list[MenuItem] = []
                    if has_ckpt:
                        items.append(MenuItem(key="__ckpt__", label="⚡ 恢复挂起断点 (checkpoint.json)", meta="继续上次未完成的轮次"))
                    for s in saved:
                        kb = max(0.1, float(s["size_bytes"]) / 1024.0)
                        sid_short = str(s["session_id"])[:8]
                        items.append(
                            MenuItem(
                                key=str(s["path"]),
                                label=str(s["title"]),
                                tag=sid_short,
                                meta=f"{_rel_time(float(s['updated_at']))} · {s['turn_count']} 轮 · {kb:.1f}KB",
                            )
                        )
                    outcome = run_interactive_menu(
                        title="恢复历史会话 (/resume)",
                        subtitle="选择要恢复的历史会话",
                        items_provider=lambda: items,
                        footer_hints=(("↑/↓/鼠标", "选择"), ("Enter", "恢复"), ("Esc/q", "返回")),
                    ) if terminal else None
                    if outcome is not None and outcome.item is not None:
                        if outcome.item.key == "__ckpt__":
                            _start_bg_turn(lambda: session.pending_pause)  # type: ignore[arg-type]
                        else:
                            try:
                                session.restore_session(Path(outcome.item.key))
                            except RuntimeError as error:
                                if terminal_input is not None:
                                    terminal_input.transient_notice = f"恢复失败：{error}"
                            else:
                                tool_display.entries.clear()
                                if transcript is not None:
                                    transcript.clear()
                                    _populate_banner()
                                    transcript.append("[#737373]── 已恢复历史会话 ──[/]")
                                    for role, content in session.recent_display_messages(limit=20):
                                        if role == "user":
                                            _echo_user_message(content, color=color, transcript=transcript)
                                        else:
                                            transcript.append_markdown(content)
                                if terminal_input is not None:
                                    terminal_input.transient_notice = "已恢复所选历史会话"
            elif cmd == "/memory":
                _manage_memory(line, memory or MemoryManager(state_root(), project_identity(Path.cwd())), read_input=read_fn)
            elif cmd in {"/tools", "/tool"}:
                _manage_tools(line, tools, read_input=read_fn)
            elif cmd == "/skill":
                if prompt := _manage_skills(line, skill_registry, read_input=read_fn):
                    if terminal:
                        _start_bg_turn(lambda p=prompt: session.send(p))
                    else:
                        _safe_run_turn(session, lambda: session.send(prompt), permission_mode, read_fn, color, stream_printer)
            elif cmd == "/mcp":
                _manage_mcp(line, mcp_manager, tools, read_input=read_fn)
            elif cmd == "/hitl":
                target = {"default": "default", "on": "default", "auto": "auto", "off": "auto"}.get(arg.casefold())
                if target is None:
                    if terminal_input is not None:
                        terminal_input.transient_notice = "用法：/hitl default|auto"
                    else:
                        print("用法：/hitl default|auto")
                elif not terminal and target == "auto":
                    print("非交互模式不会自动批准工具操作。")
                else:
                    permission_mode.set(target)
                    if terminal_input:
                        terminal_input.transient_notice = f"权限模式已切换为 {permission_mode.mode.upper()}"
                    else:
                        print(f"当前权限模式：{'Auto' if permission_mode.auto_approve else 'Default'}")
            elif cmd == "/task":
                _manage_task(line, Path.cwd(), read_input=read_fn)
            elif cmd == "/context":
                _show_context_trace(line, trace_html_path=session.trace_html_path, read_input=read_fn)
            elif cmd == "/compact":
                try:
                    stats = session.compact(arg)
                except RuntimeError as error:
                    _show_info_lines("手动压缩 (/compact)", [str(error)], read_fn)
                else:
                    if not stats.get("compacted"):
                        _show_info_lines(
                            "手动压缩 (/compact)",
                            [f"当前可压缩的旧轮次不足，未生成新摘要（当前约 {stats.get('before_tokens', 0)} tokens）。"],
                            read_fn,
                        )
                    else:
                        before = int(stats.get("before_tokens") or 0)
                        after = int(stats.get("after_tokens") or 0)
                        saved = max(0, before - after)
                        pct = f"{saved * 100 / before:.1f}%" if before > 0 else "0%"
                        _show_info_lines(
                            "手动压缩 (/compact)",
                            [
                                f"已完成非破坏性压缩（来源：{stats.get('source')}，覆盖 {stats.get('covered_turns')} 轮，原始记录完整保留）。",
                                f"历史估算 Token：{before} -> {after}（节省 {saved}，{pct}）",
                            ],
                            read_fn,
                        )
            elif cmd == "/help":
                _show_info_lines("可用斜杠命令 (/help)", [f"{c:<10} {d}" for c, d in SLASH_COMMANDS], read_fn)
            elif cmd == "/new":
                try:
                    session.new_chat()
                    tool_display.entries.clear()
                    if terminal and transcript is not None:
                        transcript.clear()
                        _populate_banner()
                        if terminal_input is not None:
                            terminal_input.transient_notice = "已开始新聊天；之前的原始记录已归档，相关 Memory 仍可使用。"
                    else:
                        print("已开始新聊天；之前的原始记录已归档，相关 Memory 仍可使用。", flush=True)
                except (OSError, RuntimeError) as error:
                    if terminal_input is not None:
                        terminal_input.transient_notice = str(error)
                    else:
                        print(str(error), file=sys.stderr)
            elif line.strip().casefold() in {"y", "yes", "n", "no"}:
                msg = "当前没有待处理的工具审批；这次选择没有发送给模型，也没有批准任何操作。"
                if terminal_input is not None:
                    terminal_input.transient_notice = msg
                else:
                    print(msg, file=sys.stderr)
            else:
                if terminal and line.strip():
                    _echo_user_message(line.strip(), color=color, transcript=transcript)
                    _start_bg_turn(lambda msg=line: session.retry() if msg.strip() == "/retry" else session.send(msg))
                else:
                    _safe_run_turn(session, lambda: session.retry() if line.strip() == "/retry" else session.send(line), permission_mode, read_fn, color, stream_printer)
    except (EOFError, KeyboardInterrupt):
        session.cancel()
    finally:
        _stop_ticker()
        if warmup_timer is not None:
            warmup_timer.cancel()
        if terminal and session.recent_display_messages(limit=1):
            print(f"\nResume this session with:\nminicc --resume {session.session_id[:8]}", flush=True)


def _safe_run_turn(
    session: ChatSession, starter: Callable[[], str | TurnPause], permission_mode: PermissionModeController,
    read_fn: Callable[[str], str] | None, color: bool, stream_printer: _StreamPrinter | None = None,
) -> None:
    if stream_printer is not None:
        stream_printer.reset()
    try:
        show_result(session, starter(), permission_mode=permission_mode, read_input=read_fn, stream_printer=stream_printer)
    except KeyboardInterrupt:
        if stream_printer is not None:
            stream_printer.flush_line()
        session.request_cancel()
        if color:
            _console(file=sys.stderr).print("[bold #f59e0b]⏹ 已中断当前轮次。[/]")
        else:
            print("已中断当前轮次。", file=sys.stderr)
    except (ValueError, RuntimeError, OSError) as error:
        if stream_printer is not None:
            stream_printer.flush_line()
        if color:
            _console(file=sys.stderr).print(Panel(Text(str(error)), title="[bold #ef4444]本轮失败[/]", border_style="#ef4444", box=box.ROUNDED))
        else:
            print(f"本轮失败。{error}", file=sys.stderr)


def _pick_by_token(token: str, items: list, key_fn: Callable[[object], str], label: str) -> str:
    if token.isdigit():
        idx = int(token)
        if not 1 <= idx <= len(items):
            raise ValueError(f"{label}编号超出范围（请输入 1 到 {len(items)}）。")
        return key_fn(items[idx - 1])
    for item in items:
        if key_fn(item) == token:
            return token
    raise ValueError(f"未找到{label}：{token}")


def _apply_toggle_tokens(
    raw_choice: str, items: list, key_fn: Callable[[object], str],
    set_fn: Callable[[str, bool], object], toggle_fn: Callable[[str], bool | None], label: str,
) -> None:
    tokens = raw_choice.strip().split()
    if not tokens:
        return
    head = tokens[0].casefold()
    sep = " " if label[:1].isascii() else ""
    try:
        if head in {"on", "enable", "off", "disable"}:
            if len(tokens) < 2:
                raise ValueError(f"请指定{label}编号或名称，例如：{head} 1")
            state = head in {"on", "enable"}
            for raw in tokens[1:]:
                if raw.casefold() == "all":
                    for it in items:
                        set_fn(key_fn(it), state)
                    print(f"已{'启用' if state else '停用'}全部{sep}{label}。")
                    return
                name = _pick_by_token(raw, items, key_fn, label)
                set_fn(name, state)
                print(f"已{'启用' if state else '停用'}{sep}{label}：{name}。")
            return
        for raw in (tokens[1:] if head in {"t", "toggle"} else tokens):
            name = _pick_by_token(raw, items, key_fn, label)
            print(f"已{'启用' if toggle_fn(name) else '停用'}{sep}{label}：{name}。")
    except ValueError as error:
        print(f"{label}操作失败：{error}", file=sys.stderr)


def _collect_memories(manager: MemoryManager, scope_filter: str | None = None) -> list[Memory]:
    scopes = (scope_filter,) if scope_filter in {"global", "project"} else ("global", "project")
    return [m for s in scopes for m in manager.list(s)]


def _print_memories(items: list[Memory]) -> None:
    if not items:
        print("当前没有任何记忆。")
        return
    print("当前记忆列表：")
    for i, m in enumerate(items, 1):
        s_tag = "全局" if m.scope == "global" else "项目"
        c_tag = " [冲突未决]" if m.status == "conflict" else ""
        r_tag = f" (历史修改 {len(m.history or [])} 次)" if m.history else ""
        print(f"  {i}. [{s_tag}/{m.category}]{c_tag} {m.content}{r_tag}")


def _resolve_memory_ref(token: str, items: list[Memory], manager: MemoryManager, default_scope: str = "project") -> tuple[str, str]:
    if token.isdigit():
        idx = int(token)
        if not 1 <= idx <= len(items):
            raise ValueError(f"编号超出范围（请输入 1 到 {len(items)}）。")
        return items[idx - 1].scope, items[idx - 1].id
    for scope in (default_scope, "global" if default_scope == "project" else "project"):
        for item in manager.list(scope, include_history=True):
            if item.id.startswith(token):
                return scope, item.id
    return default_scope, token


def _manage_memory(line: str, manager: MemoryManager, *, read_input: Callable[[str], str] | None = None) -> None:
    tail = line[len("/memory") :].strip()
    if tail in {"", "global", "project"}:
        scope_filter = tail or None
        if _use_tui_menu(read_input):
            _run_memory_tui(manager, scope_filter)
            return
        items = _collect_memories(manager, scope_filter)
        _print_memories(items)
        if items and (choice := _ask("选择记忆编号或操作（e/d/s，回车退出）", read_input)) and choice.casefold() not in {"q", "quit", "exit"}:
            _exec_memory_cmd(choice, items, manager, read_input=read_input)
        return
    parts = tail.split()
    if parts[0] in {"help", "?"}:
        print("用法：/memory | /memory e <编号> <新内容> | /memory d <编号> | /memory s <关键词>")
        return
    scope = parts[0] if parts[0] in {"global", "project"} else None
    cmd_text = tail[len(scope) :].strip() if scope else tail
    _exec_memory_cmd(cmd_text or "list", _collect_memories(manager, scope), manager, default_scope=scope or "project", read_input=read_input)


def _exec_memory_cmd(
    cmd_text: str, items: list[Memory], manager: MemoryManager, *, default_scope: str = "project", read_input: Callable[[str], str] | None = None,
) -> None:
    tokens = cmd_text.strip().split(maxsplit=2)
    if not tokens:
        return
    head = tokens[0].casefold()
    try:
        if head.isdigit():
            idx = int(head)
            if not 1 <= idx <= len(items):
                raise ValueError(f"编号超出范围（请输入 1 到 {len(items)}）。")
            target = items[idx - 1]
            print(f"已选第 {idx} 条：[{target.scope}/{target.category}] {target.content}")
            act = tokens[1].casefold() if len(tokens) > 1 else _ask("选择操作：e 修改 · d 删除 · h 历史 · r 冲突 · 回车取消", read_input).casefold()
            if act:
                _exec_memory_cmd(f"{act} {idx}" + (f" {tokens[2]}" if len(tokens) > 2 else ""), items, manager, default_scope=target.scope, read_input=read_input)
        elif head == "list":
            _print_memories(items)
        elif head == "conflicts":
            conflicts = [m for m in items if m.status == "conflict"]
            _print_memories(conflicts) if conflicts else print("没有待处理的冲突。")
        elif head in {"s", "search"}:
            if query := (cmd_text.strip()[len(tokens[0]) :].strip() or _ask("输入搜索关键词", read_input)):
                hits = manager.search(query, scope="current", limit=10)
                if not hits:
                    print("没有匹配的记忆。")
                for i, h in enumerate(hits, 1):
                    print(f"  {i}. [{'全局' if h.memory.scope == 'global' else '项目'}/{h.memory.category}] {h.memory.content} (匹配度={h.score:.3f})")
        elif head in {"e", "edit", "d", "del", "delete", "h", "history", "r", "resolve"}:
            if len(tokens) < 2:
                raise ValueError(f"请指定记忆编号，例如：{head} 1")
            scope, mid = _resolve_memory_ref(tokens[1], items, manager, default_scope)
            if head in {"e", "edit"}:
                new_text = tokens[2] if len(tokens) > 2 else _ask("输入修改后的新内容（回车取消）", read_input)
                print(f"已更新记忆：{manager.update(scope, mid, new_text).content}" if new_text else "已取消修改。")
            elif head in {"d", "del", "delete"}:
                manager.delete(scope, mid)
                print("已删除记忆；它不会再进入 Context。")
            elif head in {"h", "history"}:
                full = manager.history(scope, mid)
                print(f"{full.id[:8]} [{full.scope}/{full.category}] 来源={full.source_type} 更新={full.updated_at} {full.content}")
                for rev in full.history or []:
                    print(f"  历史 [{rev.get('source_type')}] {rev.get('updated_at')} {rev.get('content', '')}")
            else:
                print(f"已保留：{manager.resolve(scope, mid).content}；同组其他候选已归档。")
        else:
            raise ValueError("不支持的操作。输入 /memory help 查看用法。")
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"记忆操作失败：{error}", file=sys.stderr)


def _run_memory_tui(manager: MemoryManager, scope_filter: str | None) -> None:
    def on_act(action: str, item: MenuItem | None, idx: int):
        if action == "s":
            return MenuOutcome("s", idx, item)
        if item is None:
            return None
        m: Memory = item.payload
        if action == "d":
            manager.delete(m.scope, m.id)
            return f"已删除记忆：{m.content[:30]}"
        if action == "r":
            return f"已采纳：{manager.resolve(m.scope, m.id).content[:30]}" if m.status == "conflict" else "该条记忆不属于未解决的冲突。"
        if action == "h":
            full = manager.history(m.scope, m.id)
            revs = [f"  - [{r.get('source_type')}] {r.get('updated_at')}: {r.get('content', '')}" for r in (full.history or [])]
            return "__DETAIL__:" + "\n".join([f"当前：{full.content}", *(revs or ["（暂无历史版本）"])])
        return MenuOutcome("e", idx, item) if action in {"enter", "e"} else None

    cursor = 0
    while True:
        outcome = run_interactive_menu(
            title="长期记忆管理 (/memory)",
            items_provider=lambda: [
                MenuItem(m.id, m.content, tag=f"{'全局' if m.scope == 'global' else '项目'}/{m.category}" + (" · 冲突" if m.status == "conflict" else ""), meta=f"(已改 {len(m.history)} 次)" if m.history else "", payload=m)
                for m in _collect_memories(manager, scope_filter)
            ],
            footer_hints=(("↑/↓/鼠标", "选择"), ("Enter/e", "修改"), ("d", "删除"), ("h", "历史"), ("r", "冲突"), ("s", "搜索"), ("Esc/q", "退出")),
            on_key_action=on_act, initial_index=cursor,
        )
        if outcome is None:
            break
        cursor = outcome.index
        if outcome.action == "s" and (query := transient_input("输入搜索关键词（回车返回）")):
            hits = manager.search(query, scope="current", limit=10)
            _show_info_lines(f"搜索结果：{query}", [f"{i}. [{h.memory.scope}/{h.memory.category}] {h.memory.content} ({h.score:.3f})" for i, h in enumerate(hits, 1)] or ["未找到匹配记忆。"], None)
        elif outcome.action == "e" and outcome.item:
            m = outcome.item.payload
            if (new_text := transient_input("修改记忆内容", default=m.content)) and new_text != m.content:
                try:
                    manager.update(m.scope, m.id, new_text)
                except (ValueError, KeyError, RuntimeError):
                    pass


def _run_toggle_panel(
    *, tail: str, entries: list, label: str, title: str, list_header: str,
    key_fn: Callable[[object], str], tui_items: Callable[[], list[MenuItem]],
    format_row: Callable[[int, object], str], set_fn: Callable[[str, bool], object],
    toggle_fn: Callable[[str], bool | None], read_input: Callable[[str], str] | None,
    allow_all: bool = False,
) -> None:
    if not tail and _use_tui_menu(read_input):
        sep = " " if label[:1].isascii() else ""

        def on_act(act: str, item: MenuItem | None, _idx: int):
            if allow_all and act == "a":
                cur = tui_items()
                target = any(not it.enabled for it in cur)
                for it in cur:
                    set_fn(it.key, target)
                return f"已{'全部启用' if target else '全部停用'}所有{sep}{label}"
            return f"已{'启用' if toggle_fn(item.key) else '停用'}{sep}{label}：{item.key}" if item and act in {"enter", "space", "t"} else None

        hints = (("↑/↓/鼠标", "移动"), ("Space/Enter", "切换"), *( (("a", "全开/全关"),) if allow_all else ()), ("Esc/q", "关闭"))
        run_interactive_menu(title=title, items_provider=tui_items, footer_hints=hints, on_key_action=on_act)
        return
    if tail in {"help", "?"}:
        print(f"用法：enable|disable <编号|名称>")
        return
    if not tail or tail == "list":
        print(list_header)
        for i, entry in enumerate(entries, 1):
            print(format_row(i, entry))
        if tail == "list" or not (tail := _ask(f"选择要切换的{label}编号（回车退出）", read_input)) or tail.casefold() in {"q", "quit", "exit"}:
            return
    _apply_toggle_tokens(tail, entries, key_fn, set_fn, toggle_fn, label)


def _manage_tools(line: str, registry: ToolRegistry | None, *, read_input: Callable[[str], str] | None = None) -> None:
    if registry is None:
        print("当前会话未启用工具注册表（--chat-only）。", file=sys.stderr)
        return
    entries = list(registry.all_registered())
    if not entries:
        print("当前没有已注册的工具。")
        return
    tag_of = lambda t: "只读" if getattr(t, "read_only", False) else ("需审批" if t.requires_approval else "读写")
    _run_toggle_panel(
        tail=line.split(maxsplit=1)[1].strip() if len(line.split(maxsplit=1)) == 2 else "",
        entries=entries, label="工具", title="工具开关管理 (/tools)", list_header="已注册工具列表：",
        key_fn=lambda e: e[0].name,
        tui_items=lambda: [MenuItem(t.name, f"{t.name:<18}", enabled=en, tag=tag_of(t), meta=t.description[:60]) for t, en in registry.all_registered()],
        format_row=lambda i, e: f"  {i:>2}. [{'✓ 启用' if e[1] else '✗ 停用'}] {e[0].name:<20} ({tag_of(e[0])}) {e[0].description}",
        set_fn=registry.set_enabled, toggle_fn=registry.toggle, read_input=read_input, allow_all=True,
    )


def _build_skill_prompt(registry: SkillRegistry, name: str, task: str) -> str | None:
    skill = registry.load(name, user_initiated=True)
    if skill is None or skill.content is None:
        print(f"Skill 不存在、已停用或不可供用户调用：{name}")
        return None
    return (
        f"用户通过 /skill 明确调用 {skill.name}。以下是已加载的 Skill 正文，请按其流程完成任务；"
        f"不要再次调用 load_skill 加载同一个 Skill。\n\n"
        f'<skill_content name="{skill.name}">\n{skill.content[:12_000]}\n</skill_content>\n\n'
        f"用户任务：{task.strip() or '请按以下 Skill 指令处理当前任务。'}"
    )


def _manage_skills(line: str, registry: SkillRegistry | None, *, read_input: Callable[[str], str] | None = None) -> str | None:
    if registry is None:
        print("Skill 管理器未配置。", file=sys.stderr)
        return None
    tail, skills = line[len("/skill") :].strip(), registry.all_skills()
    if not tail:
        if _use_tui_menu(read_input):
            return _run_skills_tui(registry)
        print(f"Skills 总开关：{'✓ 启用' if registry.enabled else '✗ 关闭'}")
        for i, s in enumerate(skills, 1):
            print(f"  {i}. [{'✓ 启用' if s.enabled else '✗ 停用'}] {s.name} ({s.source})：{s.description}")
        if not skills or not (tail := _ask("选择 Skill 编号或操作（t/v/u/0）", read_input)) or tail.casefold() in {"q", "quit", "exit"}:
            return None
    return _exec_skill_cmd(tail, registry, skills, read_input=read_input)


def _exec_skill_cmd(cmd_text: str, registry: SkillRegistry, skills: list, *, read_input: Callable[[str], str] | None = None) -> str | None:
    tokens = cmd_text.strip().split(maxsplit=2)
    if not tokens:
        return None
    head = tokens[0].casefold()
    resolve = lambda tok: skills[int(tok) - 1].name if tok.isdigit() and 1 <= int(tok) <= len(skills) else tok
    if head in {"help", "?"}:
        print(
            "用法：/skill | /skill list | /skill on|off|reload | "
            "/skill enable|disable|uninstall|show|use <编号|名称> [任务]"
        )
    elif head == "list":
        for i, s in enumerate(skills, 1):
            print(f"  {i}. [{'✓ 启用' if s.enabled else '✗ 停用'}] {s.name} ({s.source}): {s.description}")
    elif head in {"0", "on", "off"}:
        target = not registry.enabled if head == "0" else (head == "on")
        print(f"已{'启用' if target else '关闭'} Skills。" if registry.set_enabled(target) else "skills.enabled=false，无法开启。")
    elif head == "reload":
        registry.reload()
        print(f"已重新扫描 Skills：{len(registry.all_skills())} 个。")
    elif head == "uninstall" and len(tokens) >= 2:
        name = resolve(tokens[1])
        try:
            ok = registry.uninstall(name)
            print(f"已卸载 Skill：{name}。" if ok else f"未找到 Skill：{tokens[1]}")
        except (OSError, ValueError) as error:
            print(f"卸载失败：{error}", file=sys.stderr)
    elif head.isdigit():
        idx = int(head)
        if not 1 <= idx <= len(skills):
            print(f"编号超出范围（请输入 1 到 {len(skills)}）。", file=sys.stderr)
            return None
        sub = tokens[1].casefold() if len(tokens) > 1 else (_ask(f"已选 {skills[idx - 1].name}：t 切换 · v 查看 · u 调用", read_input).casefold() or "t")
        return _exec_skill_cmd(f"{sub} {idx}" + (f" {tokens[2]}" if len(tokens) > 2 else ""), registry, skills, read_input=read_input)
    elif head in {"enable", "disable", "t", "toggle"} and len(tokens) >= 2:
        name = resolve(tokens[1])
        cur = next((s for s in skills if s.name == name), None)
        target = True if head == "enable" else (False if head == "disable" else (not cur.enabled if cur else True))
        print(f"已{'启用' if target else '停用'} Skill {name}。" if (registry.enable(name) if target else registry.disable(name)) else f"未找到 Skill：{tokens[1]}")
    elif head in {"show", "v", "view"} and len(tokens) >= 2:
        loaded = registry.load(resolve(tokens[1]), user_initiated=True)
        print(loaded.content if loaded and loaded.content else f"Skill 不存在或已停用：{tokens[1]}")
    elif head in {"use", "u"} and len(tokens) >= 2:
        task = tokens[2] if len(tokens) > 2 else (_ask("输入要执行的任务描述", read_input) if read_input else "")
        return _build_skill_prompt(registry, resolve(tokens[1]), task)
    else:
        print("请输入有效的 Skill 编号或操作。", file=sys.stderr)
    return None


def _run_skills_tui(registry: SkillRegistry) -> str | None:
    def on_act(action: str, item: MenuItem | None, idx: int):
        if action == "0":
            return f"已{'开启' if not registry.enabled else '关闭'} Skills 总开关" if registry.set_enabled(not registry.enabled) else "skills.enabled=false，无法开启。"
        if item is None:
            return None
        s = item.payload
        if action in {"enter", "space", "t"}:
            registry.disable(s.name) if s.enabled else registry.enable(s.name)
            return f"已{'停用' if s.enabled else '启用'} Skill：{s.name}"
        if action == "v":
            loaded = registry.load(s.name, user_initiated=True)
            return f"__DETAIL__:【Skill: {s.name}】\n{loaded.content if loaded and loaded.content else '（无法读取）'}"
        return MenuOutcome("u", idx, item) if action == "u" else None

    outcome = run_interactive_menu(
        title=f"Skill 技能管理 (/skill) · 总开关: {'● 开启' if registry.enabled else '○ 关闭'}",
        items_provider=lambda: [MenuItem(s.name, s.name, enabled=s.enabled, tag=",".join(s.tags[:3]) or s.source, meta=s.description[:60], payload=s) for s in registry.all_skills()],
        footer_hints=(("↑/↓/鼠标", "选择"), ("Space/Enter", "切换"), ("v", "查看"), ("u", "调用"), ("0", "总开关"), ("Esc/q", "退出")),
        on_key_action=on_act,
    )
    if outcome and outcome.item and outcome.action == "u":
        return _build_skill_prompt(registry, outcome.item.key, transient_input(f"输入用 {outcome.item.key} 执行的任务描述"))
    return None


def _manage_mcp(line: str, mcp_manager: McpManager | None, tool_registry: ToolRegistry | None = None, *, read_input: Callable[[str], str] | None = None) -> None:
    del tool_registry
    if mcp_manager is None or not mcp_manager.servers:
        _show_info_lines("MCP Server 管理 (/mcp)", ["当前未配置任何 MCP Server（可在 models.json 的 mcp_servers 中添加配置）。"], read_input)
        return
    fmt_tools = lambda s: ", ".join(t["remote_name"] for t in s.get("tools", []))
    _run_toggle_panel(
        tail=line[len("/mcp") :].strip(), entries=mcp_manager.server_statuses(), label="MCP Server",
        title="MCP Server 管理 (/mcp)", list_header="已配置 MCP Servers：", key_fn=lambda s: s["name"],
        tui_items=lambda: [MenuItem(s["name"], f"{s['name']:<16}", enabled=s["enabled"], tag="只读" if s["read_only"] else "读写", meta=f"工具: {fmt_tools(s) or '无'} ({s['command']})") for s in mcp_manager.server_statuses()],
        format_row=lambda i, s: f"  {i}. [{'✓ 启用' if s['enabled'] else '✗ 停用'}] {s['name']} ({'只读' if s['read_only'] else '读写'} · {s['command']})\n     暴露工具: {fmt_tools(s) or '（暂未加载或无工具）'}",
        set_fn=mcp_manager.set_server_enabled, toggle_fn=mcp_manager.toggle_server, read_input=read_input,
    )


def _manage_task(line: str, workspace: Path, *, read_input: Callable[[str], str] | None = None) -> None:
    parts = line.split(maxsplit=2)
    store = TaskStateStore(state_root() / "projects" / project_identity(workspace) / "task.json")
    action = parts[1] if len(parts) > 1 else "view"
    try:
        if action in {"help", "?"}:
            print("用法：/task view|goal <目标>|verify <验证命令>|requirement|decision|progress|open <内容>|clear")
        elif action == "view":
            st = store.load()
            lines = [
                f"目标：{st.goal or '（未设置）'}",
                *(["计划步骤：", *[f"  {i}. [{s.status}] {s.title}" for i, s in enumerate(st.plan_steps, 1)]] if st.plan_steps else []),
                *([f"验证命令：{st.verification_command}"] if st.verification_command else []),
                *[f"{title}：{'；'.join(vals) if vals else '（无）'}" for title, vals in (("已确认要求", st.requirements), ("已确认决定", st.decisions), ("进度", st.progress), ("待解决", st.open_questions))],
            ]
            _show_info_lines("当前任务状态 (/task)", lines, read_input)
        elif action == "clear":
            store.clear()
            if not _use_tui_menu(read_input):
                print("已清除当前任务状态。")
        elif len(parts) < 3:
            raise ValueError("请提供参数内容。输入 /task help 查看用法。")
        else:
            if action == "goal":
                store.set_goal(parts[2])
            elif action == "verify":
                store.update_plan(verification_command=parts[2])
            else:
                store.add(action, parts[2])
            if not _use_tui_menu(read_input):
                print("已更新任务状态。")
    except (OSError, RuntimeError, ValueError) as error:
        print(f"任务状态操作失败：{error}", file=sys.stderr)


def _format_context_source(src: dict) -> str:
    kind = str(src.get("kind", "?"))
    if kind == "instruction":
        flag = " [已截断]" if src.get("truncated") else ""
        return f"- [指令] {src.get('path')} ({src.get('chars', 0)} 字符){flag}"
    if kind == "system_prompt":
        return f"- [身份] {src.get('name')} ({src.get('agent_id')}) · mode={src.get('mode', 'normal')} ({src.get('chars', 0)} 字符)"
    if kind == "tools":
        names = src.get("names") or []
        return f"- [工具] {len(names)} 个：{', '.join(str(n) for n in names)}"
    if kind == "memory":
        matches = src.get("matches") or []
        return f"- [记忆] 召回 {len(matches)} 条"
    if kind == "skill":
        items = src.get("items") or []
        names = ", ".join(str(i.get("name")) for i in items if isinstance(i, dict))
        omitted = src.get("omitted_count", 0)
        extra = f"（省略 {omitted}）" if omitted else ""
        return f"- [Skill] {len(items)} 个：{names}{extra}"
    if kind == "rag":
        return f"- [RAG] 召回 {len(src.get('items') or [])} 段"
    if kind == "task_state":
        flag = " [已截断]" if src.get("truncated") else ""
        return f"- [任务状态] {src.get('path')}{flag}"
    if kind == "session_history":
        return f"- [会话历史] {src.get('message_count', 0)} 条消息 / {len(src.get('turn_ids') or [])} 轮"
    if kind == "summary":
        return f"- [历史摘要] 覆盖 {src.get('message_count', 0)} 条消息"
    return f"- [{kind}] {json.dumps(src, ensure_ascii=False)}"


def _show_context_trace(
    line: str = "",
    *,
    trace_html_path: Path | None = None,
    read_input: Callable[[str], str] | None = None,
) -> None:
    subcmd = line.strip().split(maxsplit=1)[1].strip().lower() if len(line.strip().split(maxsplit=1)) > 1 else ""
    if subcmd in {"open", "html"}:
        if trace_html_path is None or not trace_html_path.is_file():
            _show_info_lines("Context Trace 报告 (/context open)", ["当前会话尚未生成 HTML Trace 报告，先发送一条消息后再试。"], read_input)
            return
        webbrowser.open(trace_html_path.as_uri())
        _show_info_lines("Context Trace 报告 (/context open)", [f"已打开：{trace_html_path}"], read_input)
        return
    try:
        lines = (state_root() / "context-traces.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError as error:
        print(f"无法读取 Context 记录：{error}", file=sys.stderr)
        return
    identity = project_identity(Path.cwd())
    trace = None
    for raw in reversed(lines):
        if raw.strip():
            try:
                cand = json.loads(raw)
                if isinstance(cand, dict) and cand.get("project_id") == identity:
                    trace = cand
                    break
            except json.JSONDecodeError:
                continue
    if trace is None:
        if not _use_tui_menu(read_input):
            print("还没有 Context 请求记录。")
        return

    est = int(trace.get("estimated_tokens") or 0)
    avail = int(trace.get("available_input_tokens") or 0)
    budget_txt = f"{est} / {avail} ({est * 100 / avail:.1f}%)" if avail > 0 else str(est)
    sec = trace.get("section_tokens") if isinstance(trace.get("section_tokens"), dict) else {}
    static_tok = int(trace.get("static_prefix_tokens") or 0)
    reminder_tok = int(trace.get("reminder_tokens") or 0)
    history_tok = int(sec.get("history") or 0)
    tools_tok = int(sec.get("tools") or 0)
    total_bar = max(1, est or (static_tok + reminder_tok + history_tok + tools_tok))

    actual_in = trace.get("actual_input_tokens")
    cached_in = trace.get("cached_input_tokens")
    actual_out = trace.get("actual_output_tokens")
    if isinstance(actual_in, int) and actual_in > 0 and isinstance(cached_in, int):
        cache_txt = f"{cached_in} / {actual_in} ({cached_in * 100 / actual_in:.1f}%)"
    else:
        cache_txt = f"{cached_in if cached_in is not None else '-'}"

    shed = trace.get("shed_sections") or []
    shed_txt = ", ".join(str(s) for s in shed) if shed else "无"

    summary = [
        f"模式：{trace.get('mode', 'normal')} | 模型：{trace.get('model') or '-'} | 估算预算：{budget_txt}",
        f"实际 Token：输入 {actual_in if actual_in is not None else '-'} | 输出 {actual_out if actual_out is not None else '-'} | Cache 命中：{cache_txt}",
        "四段分布："
        f" Static Prefix {static_tok} ({static_tok * 100 / total_bar:.0f}%)"
        f" | Reminder {reminder_tok} ({reminder_tok * 100 / total_bar:.0f}%)"
        f" | History {history_tok} ({history_tok * 100 / total_bar:.0f}%)"
        f" | Tools {tools_tok} ({tools_tok * 100 / total_bar:.0f}%)",
        f"压缩/裁剪：裁剪消息 {trace.get('trimmed_messages', 0)} | 摘要 {'是' if trace.get('summarized') else '否'} | 丢弃段 {shed_txt} | 溢出 {trace.get('budget_overflow_tokens', 0)}",
        "来源明细：",
        *[_format_context_source(src) for src in trace.get("sources", []) if isinstance(src, dict)],
    ]
    if trace_html_path is not None and trace_html_path.is_file():
        summary.append(f"提示：输入 /context open 打开完整 HTML Trace（{trace_html_path}）")
    _show_info_lines("Context 预算与来源 (/context)", summary, read_input)
