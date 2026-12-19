"""Interactive TUI selector widget supporting Up/Down arrow keys, mouse click, hotkeys, and zero-pollution erase."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
import shutil
import sys
from typing import Any

try:
    import termios
except ImportError:  # pragma: no cover - non-POSIX platforms
    termios = None  # type: ignore[assignment]

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.mouse_events import MouseEvent, MouseEventType
from prompt_toolkit.shortcuts import prompt as pt_prompt
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

TUI_STYLE = Style.from_dict({
    "frame.border": "#525252", "title": "bold #e5e5e5", "subtitle": "#737373", "cursor": "bold #e5e5e5",
    "item": "#d4d4d4", "item.selected": "bold #ffffff bg:#333333",
    "badge.on": "#d4d4d4", "badge.on.selected": "bold #ffffff bg:#333333",
    "badge.off": "#737373", "badge.off.selected": "#a3a3a3 bg:#333333",
    "badge.tag": "#93c5fd", "badge.tag.selected": "bold #bfdbfe bg:#333333",
    "meta": "#737373", "meta.selected": "#d4d4d4 bg:#333333",
    "footer": "#737373", "footer.key": "#d4d4d4", "status": "#d4d4d4",
    "completion-menu.completion": "bg:#1f1f1f #d4d4d4",
    "completion-menu.completion.current": "bg:#333333 #ffffff bold",
    "completion-menu.meta.completion": "bg:#1f1f1f #737373",
    "completion-menu.meta.completion.current": "bg:#333333 #e5e5e5",
    "prompt.box": "#404040", "prompt.arrow": "#d4d4d4",
    "bottom-toolbar": "noreverse #a3a3a3",
    "toolbar.perm.default": "noreverse #a3a3a3",
    "toolbar.perm.auto": "noreverse #d97706",
    "toolbar.mode.normal": "noreverse #737373",
    "toolbar.mode.plan": "noreverse #a3a3a3",
    "toolbar.mode.goal": "noreverse #d97706",
    "toolbar.model": "noreverse #a3a3a3",
    "toolbar.tools": "noreverse #737373",
    "toolbar.sep": "noreverse #525252",
})

SLASH_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/memory", "交互式查看、修改、删除或搜索全局与项目长期记忆"),
    ("/tools", "交互式查看、开启或关闭内置与扩展工具"),
    ("/skill", "交互式查看、启停、预览或调用已安装 Skill"),
    ("/mcp", "交互式查看、开启或关闭已配置 MCP Server"),
    ("/expand", "展开或折叠工具调用的详细参数与输出（Ctrl+O）"),
    ("/plan", "切换到 Plan 只读规划模式"),
    ("/goal", "切换到 Goal 自主长任务模式"),
    ("/mode", "切换运行模式（normal | plan | goal）"),
    ("/task", "查看或维护当前项目任务目标、计划步骤与验证命令"),
    ("/model", "交互式选择并切换当前对话模型"),
    ("/hitl", "切换工具审批权限模式（default | auto）"),
    ("/resume", "从上次未完成的断点（checkpoint.json）恢复执行"),
    ("/context", "查看最近一次模型请求的 Context 装配来源与 Token 用量"),
    ("/help", "查看所有可用斜杠命令说明"),
    ("/new", "归档当前对话并开始新聊天"),
    ("/retry", "从当前位置重试失败的模型请求"),
    ("/cancel", "中止当前正在进行的轮次"),
)


class SlashCommandCompleter(Completer):
    def get_completions(self, document, complete_event):
        del complete_event
        text = document.text_before_cursor.lstrip()
        if not text.startswith("/") or " " in text:
            return
        query = text.casefold()
        for cmd, desc in SLASH_COMMANDS:
            if cmd.startswith(query):
                yield Completion(cmd, start_position=-len(text), display=cmd, display_meta=desc)


@dataclass
class MenuItem:
    key: str
    label: str
    enabled: bool | None = None
    tag: str = ""
    meta: str = ""
    payload: Any = None


@dataclass
class MenuOutcome:
    action: str
    index: int
    item: MenuItem | None


def _wrap_cwidth(text: str, max_width: int) -> list[str]:
    if max_width <= 4:
        return [text]
    lines: list[str] = []
    for raw_line in text.splitlines() or [""]:
        if not raw_line:
            lines.append("")
            continue
        cur: list[str] = []
        cur_w = 0
        for ch in raw_line:
            cw = max(0, get_cwidth(ch))
            if cur and cur_w + cw > max_width:
                lines.append("".join(cur))
                cur = [ch]
                cur_w = cw
            else:
                cur.append(ch)
                cur_w += cw
        lines.append("".join(cur))
    return lines


def _menu_box_width() -> int:
    return max(48, shutil.get_terminal_size((80, 24)).columns - 1)


def _render_top_border(title: str, subtitle: str, width: int) -> StyleAndTextTuples:
    prefix = "╭─ "
    head_text = f"{title} · {subtitle}" if subtitle else title
    used = get_cwidth(prefix) + get_cwidth(head_text) + 2  # trailing " ╮"
    fill = max(1, width - used)
    frags: StyleAndTextTuples = [("class:frame.border", prefix), ("class:title", title)]
    if subtitle:
        frags.append(("class:subtitle", f" · {subtitle}"))
    frags.append(("class:frame.border", f" {'─' * fill}╮\n"))
    return frags


def _render_bottom_border(width: int, footer_hints: tuple[tuple[str, str], ...] | None = None) -> StyleAndTextTuples:
    if not footer_hints:
        return [("class:frame.border", f"╰{'─' * max(2, width - 2)}╯")]
    hint_text = " · ".join(f"{k} {desc}" for k, desc in footer_hints)
    used = get_cwidth("╰─ ") + get_cwidth(hint_text) + 2  # trailing " ╯"
    fill = max(1, width - used)
    frags: StyleAndTextTuples = [("class:frame.border", "╰─ ")]
    for idx, (k, desc) in enumerate(footer_hints):
        if idx > 0:
            frags.append(("class:footer", " · "))
        frags.extend([("class:footer.key", k), ("class:footer", f" {desc}")])
    frags.append(("class:frame.border", f" {'─' * fill}╯"))
    return frags


def is_interactive_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


@contextmanager
def disable_tty_vdiscard(stream=None):
    """Temporarily disable POSIX VDISCARD (Ctrl+O) so macOS TTY does not swallow it."""
    target = stream if stream is not None else sys.stdin
    if termios is None or not hasattr(target, "isatty") or not target.isatty():
        yield
        return
    try:
        fd = target.fileno()
        attrs = termios.tcgetattr(fd)
    except (OSError, ValueError, termios.error):
        yield
        return
    cc = attrs[6]
    vdiscard = getattr(termios, "VDISCARD", None)
    if vdiscard is None or vdiscard >= len(cc) or cc[vdiscard] == b"\x00":
        yield
        return
    updated = list(attrs)
    updated_cc = list(cc)
    updated_cc[vdiscard] = b"\x00"
    updated[6] = updated_cc
    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, updated)
    except (OSError, termios.error):
        yield
        return
    try:
        yield
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
        except (OSError, termios.error):
            pass


def transient_input(prompt_label: str, default: str = "") -> str:
    if not is_interactive_tty():
        return input(f"{prompt_label} › ").strip()
    try:
        return pt_prompt([("class:title", f"  ✎ {prompt_label} › ")], default=default, style=TUI_STYLE, erase_when_done=True).strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def run_interactive_menu(
    *,
    title: str,
    subtitle: str = "",
    items_provider: Callable[[], list[MenuItem]],
    footer_hints: tuple[tuple[str, str], ...],
    on_key_action: Callable[[str, MenuItem, int], str | MenuOutcome | None] | None = None,
    initial_index: int = 0,
    erase_when_done: bool = True,
    full_screen: bool = True,
    input_stream=None,
    output_stream=None,
) -> MenuOutcome | None:
    items = items_provider()
    selected = max(0, min(initial_index, max(0, len(items) - 1)))
    status_message = detail_text = ""

    def refresh_items() -> None:
        nonlocal items, selected
        items = items_provider()
        selected = max(0, min(selected, len(items) - 1)) if items else 0

    def trigger(action_name: str, app: Application) -> None:
        nonlocal status_message, detail_text
        if detail_text and action_name not in {"escape", "q"}:
            detail_text = ""
            return
        if not items and action_name not in {"0", "s"}:
            app.exit(result=None)
            return
        current_item = items[selected] if items else None
        if on_key_action is not None:
            outcome = on_key_action(action_name, current_item, selected)  # type: ignore[arg-type]
            if isinstance(outcome, MenuOutcome):
                app.exit(result=outcome)
            elif isinstance(outcome, str):
                if outcome.startswith("__DETAIL__:"):
                    detail_text = outcome[len("__DETAIL__:") :]
                else:
                    status_message = outcome
                refresh_items()
            return
        if action_name in {"enter", "space"}:
            app.exit(result=MenuOutcome(action_name, selected, current_item) if current_item is not None else None)

    def make_mouse_handler(row_idx: int):
        def _handle(mouse_event: MouseEvent):
            nonlocal selected
            if mouse_event.event_type == MouseEventType.MOUSE_UP:
                if selected == row_idx:
                    trigger("enter", get_app())
                else:
                    selected = row_idx
            elif mouse_event.event_type == MouseEventType.SCROLL_DOWN:
                selected = min(len(items) - 1, selected + 1)
            elif mouse_event.event_type == MouseEventType.SCROLL_UP:
                selected = max(0, selected - 1)
            return None

        return _handle

    def render() -> StyleAndTextTuples:
        width = _menu_box_width()
        inner_w = max(8, width - 4)
        fragments: StyleAndTextTuples = _render_top_border(title, subtitle, width)

        if detail_text:
            wrapped = _wrap_cwidth(detail_text, inner_w)
            shown = wrapped[:28]
            for line in shown:
                pad = max(0, inner_w - get_cwidth(line))
                fragments.extend([
                    ("class:frame.border", "│ "),
                    ("class:item", f"{line}{' ' * pad}"),
                    ("class:frame.border", " │\n"),
                ])
            if len(wrapped) > len(shown):
                more = f"…（共 {len(wrapped)} 行，已截断显示前 {len(shown)} 行）"
                pad = max(0, inner_w - get_cwidth(more))
                fragments.extend([
                    ("class:frame.border", "│ "),
                    ("class:meta", f"{more}{' ' * pad}"),
                    ("class:frame.border", " │\n"),
                ])
            tip = "✦ 按任意键返回列表，或按 Esc/q 退出"
            tip_pad = max(0, inner_w - get_cwidth(tip))
            fragments.extend([
                ("class:frame.border", "│ "),
                ("class:status", f"{tip}{' ' * tip_pad}"),
                ("class:frame.border", " │\n"),
            ])
            fragments.extend(_render_bottom_border(width))
            return fragments

        if not items:
            fragments.append(("class:meta", "  （当前列表为空）\n"))
        for idx, item in enumerate(items):
            sel = idx == selected
            sfx = ".selected" if sel else ""
            handler = make_mouse_handler(idx)
            fragments.append((f"class:item{sfx}", f"{'  ❯ ' if sel else '    '}{idx + 1:>2}. ", handler))
            if item.enabled is not None:
                b_cls = f"class:badge.{'on' if item.enabled else 'off'}{sfx}"
                fragments.append((b_cls, "[● 启用] " if item.enabled else "[○ 停用] ", handler))
            if item.tag:
                fragments.append((f"class:badge.tag{sfx}", f"[{item.tag}] ", handler))
            fragments.append((f"class:item{sfx}", item.label, handler))
            if item.meta:
                fragments.append((f"class:meta{sfx}", f"  {item.meta}", handler))
            fragments.append(("", "\n"))

        if status_message:
            fragments.append(("class:status", f"  ✦ {status_message}\n"))
        fragments.extend(_render_bottom_border(width, footer_hints))
        return fragments

    kb = KeyBindings()

    def move(delta: int) -> None:
        nonlocal selected, detail_text
        if detail_text:
            detail_text = ""
        elif items:
            selected = (selected + delta) % len(items)

    for k in ("up", "k"):
        kb.add(k)(lambda _e: move(-1))
    for k in ("down", "j"):
        kb.add(k)(lambda _e: move(1))
    for k in ("enter", "space", "e", "h", "r", "v", "u", "t", "s", "0", "a"):
        kb.add(k)(lambda e, action=k: trigger(action, e.app))
    for k in ("d", "delete", "backspace"):
        kb.add(k)(lambda e: trigger("d", e.app))

    @kb.add("escape")
    @kb.add("q")
    @kb.add("c-c")
    @kb.add("c-d")
    def _quit(event) -> None:
        nonlocal detail_text
        if detail_text:
            detail_text = ""
        else:
            event.app.exit(result=None)

    control = FormattedTextControl(render, focusable=True, show_cursor=False)
    app: Application[MenuOutcome | None] = Application(
        layout=Layout(HSplit([Window(content=control, always_hide_cursor=True)])),
        key_bindings=kb,
        style=TUI_STYLE,
        mouse_support=True,
        full_screen=full_screen,
        erase_when_done=(False if full_screen else erase_when_done),
        input=input_stream,
        output=output_stream,
    )
    with disable_tty_vdiscard():
        return app.run()
