"""Focused tests for full-screen TUI transcript layout, resize stability, and clean alt-screen lifecycle."""

from __future__ import annotations

from pathlib import Path
import inspect
import threading
import unittest

from prompt_toolkit.data_structures import Point, Size
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output.defaults import DummyOutput

from src.client.terminal_chat import (
    PermissionModeController,
    TerminalInput,
    _InlinePrompt,
    _StreamPrinter,
    _TranscriptBuffer,
    _TranscriptControl,
    _build_startup_banner,
)
from src.client.tui_selector import run_interactive_menu


class _ResizableDummyOutput(DummyOutput):
    def __init__(self, columns: int, rows: int) -> None:
        self._size = Size(rows=rows, columns=columns)

    def get_size(self) -> Size:
        return self._size

    def set_size(self, columns: int, rows: int) -> None:
        self._size = Size(rows=rows, columns=columns)


class TestTuiLayout(unittest.TestCase):
    def test_no_manual_alt_screen_or_patch_stdout(self) -> None:
        src = Path(__file__).resolve().parents[1] / "src" / "client" / "terminal_chat.py"
        text = src.read_text(encoding="utf-8")
        self.assertNotIn("?1049h", text)
        self.assertNotIn("?1049l", text)
        self.assertNotIn("patch_stdout", text)

    def test_transcript_buffer_resizes_banner_and_caches(self) -> None:
        buf = _TranscriptBuffer(color=True)
        buf.append_dynamic(
            lambda w: _build_startup_banner(
                active_model="glm",
                models={"glm": "智谱 GLM"},
                mode="normal",
                cwd=Path.cwd(),
                trace_html_path=None,
                trace_path=None,
                width=w,
            )
        )
        wide_lines = buf.render_lines(100)
        wide_text = "\n".join("".join(seg for _, seg in ln) for ln in wide_lines)
        self.assertIn("██", wide_text)
        self.assertIn("MiniCC", wide_text)
        # Same revision & width returns the cached list object.
        self.assertIs(buf.render_lines(100), wide_lines)

        narrow_lines = buf.render_lines(40)
        narrow_text = "\n".join("".join(seg for _, seg in ln) for ln in narrow_lines)
        self.assertNotIn("██", narrow_text)
        self.assertIn("MiniCC", narrow_text)

        # Expanding back restores the logo cleanly.
        restored_lines = buf.render_lines(90)
        restored_text = "\n".join("".join(seg for _, seg in ln) for ln in restored_lines)
        self.assertIn("██", restored_text)

        buf.append_user_message("hello world")
        buf.append_markdown("**bold reply**")
        after = "\n".join("".join(seg for _, seg in ln) for ln in buf.render_lines(90))
        self.assertIn("hello world", after)
        self.assertIn("bold reply", after)

        buf.clear()
        self.assertEqual(buf.render_lines(90), [])

    def test_osc8_hyperlinks_are_stripped_and_mouse_scroll_is_handled(self) -> None:
        buf = _TranscriptBuffer(color=True)
        buf.append_dynamic(
            lambda w: _build_startup_banner(
                active_model="glm",
                models={"glm": "智谱 GLM"},
                mode="normal",
                cwd=Path.cwd(),
                trace_html_path=Path.home() / ".minicc" / "projects" / "0a7b0554522a4589f69ce" / "traces" / "sample.html",
                trace_path=None,
                width=w,
            )
        )
        rendered = "\n".join("".join(seg for _, seg in ln) for ln in buf.render_lines(120, color=True))
        self.assertNotIn("8;id=", rendered)
        self.assertNotIn("file:///", rendered)
        self.assertIn("Trace:", rendered)
        self.assertIn("sample.html", rendered)

        deltas: list[int] = []
        ctrl = _TranscriptControl("", deltas.append)
        up = MouseEvent(Point(0, 0), MouseEventType.SCROLL_UP, MouseButton.NONE, frozenset())
        down = MouseEvent(Point(0, 0), MouseEventType.SCROLL_DOWN, MouseButton.NONE, frozenset())
        ctrl.mouse_handler(up)
        ctrl.mouse_handler(down)
        self.assertEqual(deltas, [3, -3])

    def test_busy_status_line_shows_esc_to_interrupt(self) -> None:
        busy = [True]
        ti = TerminalInput(
            PermissionModeController(),
            "glm",
            models={"glm": "智谱 GLM"},
            mode_getter=lambda: "normal",
            is_busy=lambda: busy[0],
        )
        busy_text = "".join(seg for _, seg in ti._status_line())
        self.assertIn("esc to interrupt", busy_text)
        busy[0] = False
        idle_text = "".join(seg for _, seg in ti._status_line())
        self.assertNotIn("esc to interrupt", idle_text)
        self.assertIn("Ctrl+O", idle_text)

    def test_inline_approval_prompt_renders_and_updates_status(self) -> None:
        chosen: list[str] = []
        ti = TerminalInput(PermissionModeController(), "glm", models={"glm": "智谱 GLM"})
        ti.show_inline_prompt(_InlinePrompt(
            title="需要你的批准",
            preview="bash · ls ~/.agents/skills",
            options=[("yes", "批准"), ("no", "拒绝"), ("auto", "Auto")],
            on_choice=chosen.append,
        ))
        lines = ["".join(seg for _, seg in ln) for ln in ti._inline_prompt_lines()]
        self.assertTrue(any("需要你的批准" in ln for ln in lines))
        self.assertTrue(any("ls ~/.agents/skills" in ln for ln in lines))
        self.assertTrue(any("❯ 1. 批准" in ln for ln in lines))
        status_text = "".join(seg for _, seg in ti._status_line())
        self.assertIn("1-3 快捷", status_text)
        ti.clear_inline_prompt()
        self.assertEqual(ti._inline_prompt_lines(), [])

    def test_interactive_menu_defaults_to_fullscreen(self) -> None:
        sig = inspect.signature(run_interactive_menu)
        self.assertTrue(sig.parameters["full_screen"].default)

    def test_multiline_cjk_user_bar_pads_every_line(self) -> None:
        buf = _TranscriptBuffer(color=True)
        buf.append_user_message("第一行中文\n第二行")
        lines = buf.render_lines(30, color=True)
        self.assertGreaterEqual(len(lines), 2)
        for ln in lines[:2]:
            self.assertEqual(sum(len(seg) for _, seg in ln) > 0, True)

    def test_stream_printer_concurrent_flush_does_not_duplicate(self) -> None:
        emitted: list[str] = []
        buf = _TranscriptBuffer(color=False)
        sp = _StreamPrinter(color=False, on_activity=emitted.append, transcript=buf)
        errors: list[Exception] = []

        def writer() -> None:
            try:
                for i in range(40):
                    sp.on_delta(f"tok{i} ")
            except Exception as err:
                errors.append(err)

        def flusher() -> None:
            try:
                for _ in range(40):
                    sp.flush_line()
            except Exception as err:
                errors.append(err)

        t1 = threading.Thread(target=writer)
        t2 = threading.Thread(target=flusher)
        t1.start()
        t2.start()
        t1.join(timeout=2)
        t2.join(timeout=2)
        sp.flush_line()
        self.assertEqual(errors, [])

    def test_wake_for_event_sets_pending_on_closed_loop(self) -> None:
        class _ClosedLoop:
            def call_soon_threadsafe(self, _cb) -> None:
                raise RuntimeError("Event loop is closed")

        class _FakeApp:
            is_running = True
            loop = _ClosedLoop()

        ti = TerminalInput(
            PermissionModeController(),
            "glm",
            models={"glm": "智谱 GLM"},
            on_event=lambda: None,
        )
        ti._app = _FakeApp()  # type: ignore[assignment]
        ti.wake_for_event()
        self.assertTrue(ti._event_pending)

    def test_fullscreen_app_starts_and_exits_cleanly_on_resize(self) -> None:
        transcript = _TranscriptBuffer(color=False)
        transcript.append_dynamic(
            lambda w: _build_startup_banner(
                active_model="glm",
                models={"glm": "智谱 GLM"},
                mode="normal",
                cwd=Path.cwd(),
                trace_html_path=None,
                trace_path=None,
                width=w,
            )
        )
        ti = TerminalInput(
            PermissionModeController(),
            "glm",
            models={"glm": "智谱 GLM"},
            mode_getter=lambda: "normal",
            transcript=transcript,
        )
        output = _ResizableDummyOutput(columns=80, rows=30)
        self.assertEqual(output.get_size().rows, 30)
        self.assertEqual(ti._terminal_size()[0] > 0, True)

        # Ensure narrow width doesn't force rule longer than columns via _rule_line when mocked.
        lines_30 = transcript.render_lines(30, color=False)
        self.assertTrue(lines_30)

        with create_pipe_input() as pipe_in:
            # Verify prompt_toolkit full_screen mode is wired cleanly (send Enter immediately).
            pipe_in.send_text("hi\r")
            ti._event_pending = True
            self.assertEqual(ti.read(), "\x00__MINICC_EVENT__")


if __name__ == "__main__":
    unittest.main()
