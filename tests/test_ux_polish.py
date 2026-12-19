"""Focused regression tests for fresh startup, /resume session archive, and model reminder."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.client.terminal_chat import CLAUDE_CODE_THEME, _StreamPrinter, _TranscriptBuffer
from src.harness.agent_loop.run_turn import ModelReply
from src.harness.context.assembler import ContextAssembler
from src.harness.memory.manager import MemoryManager
from src.runtime.session.chat_session import ChatSession
from src.runtime.task.state import TaskStateStore


class SessionFreshStartAndResumeTest(unittest.TestCase):
    def test_start_fresh_archives_previous_session_and_resume_restores_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history_path = Path(tmp) / "session.json"
            fake_model = lambda m, t=(), to=None: ModelReply(content="ok")

            # First run creates a session with one turn
            s1 = ChatSession(fake_model, history_path=history_path, start_fresh=True)
            s1.send("first session prompt")
            old_sid = s1.session_id

            # Second launch starts fresh and archives the first session
            s2 = ChatSession(fake_model, history_path=history_path, start_fresh=True)
            self.assertNotEqual(s2.session_id, old_sid)
            self.assertEqual(s2.recent_display_messages(), [])

            saved = s2.list_saved_sessions()
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["session_id"], old_sid)
            self.assertIn("first session prompt", saved[0]["title"])

            # Restore brings back the old session cleanly and refreshes trace_logger
            count = s2.restore_session(saved[0]["path"])
            self.assertGreaterEqual(count, 2)
            self.assertEqual(s2.session_id, old_sid)
            self.assertTrue(any("first session prompt" in c for _, c in s2.recent_display_messages()))
            self.assertIsNotNone(s2.trace_logger)
            self.assertEqual(s2.trace_logger.session_id, old_sid)

            # Start fresh again and test restore_session_by_id (prefix match + missing error)
            s3 = ChatSession(fake_model, history_path=history_path, start_fresh=True)
            self.assertNotEqual(s3.session_id, old_sid)
            with self.assertRaises(RuntimeError):
                s3.restore_session_by_id("nonexistent_id_xyz")
            s3.restore_session_by_id(old_sid[:8])
            self.assertEqual(s3.session_id, old_sid)


class RuntimeModelReminderTest(unittest.TestCase):
    def test_active_model_name_is_injected_into_dynamic_reminder_not_static_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            workspace = root / "repo"
            workspace.mkdir()
            state = root / "state"
            state.mkdir()

            current_model = ["智谱 GLM / glm-4.7"]
            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                assembler = ContextAssembler(
                    workspace,
                    trace_path=state / "traces.jsonl",
                    memory=MemoryManager(state, "proj-model-rem"),
                    task_store=TaskStateStore(state / "task.json"),
                    model_name_getter=lambda: current_model[0],
                )
                r1 = assembler.assemble([{"role": "user", "content": "什么模型驱动你？"}])
                current_model[0] = "DeepSeek / deepseek-chat"
                r2 = assembler.assemble([{"role": "user", "content": "什么模型驱动你？"}])

            self.assertEqual(r1.messages[0]["content"], r2.messages[0]["content"])
            self.assertNotIn("glm-4.7", r1.messages[0]["content"])
            self.assertIn("智谱 GLM / glm-4.7", r1.messages[-1]["content"])
            self.assertIn("DeepSeek / deepseek-chat", r2.messages[-1]["content"])


class ClaudeCodeThemeTest(unittest.TestCase):
    def test_gold_headings_strong_and_inline_bullet_rendering(self) -> None:
        self.assertIn("#e5c07b", str(CLAUDE_CODE_THEME.styles["markdown.h1"]))
        self.assertIn("#e5c07b", str(CLAUDE_CODE_THEME.styles["markdown.strong"]))

        buf = _TranscriptBuffer(color=True)
        buf.append_markdown("你好！我是 **MiniCC**。")
        lines = ["".join(seg for _, seg in ln) for ln in buf.render_lines(80, color=True)]
        # Bullet sits inline on the same line as the first paragraph text.
        self.assertTrue(any("●" in ln and "你好" in ln for ln in lines), lines)

    def test_streaming_outputs_to_transcript_not_activity_line_without_duplication(self) -> None:
        buf = _TranscriptBuffer(color=True)
        activities: list[str] = []
        printer = _StreamPrinter(color=True, on_activity=activities.append, transcript=buf)
        printer.on_delta("你好，")
        printer.on_delta("这是流式输出内容。")
        lines = "\n".join("".join(seg for _, seg in ln) for ln in buf.render_lines(80, color=True))
        self.assertIn("你好，这是流式输出内容。", lines)
        self.assertTrue(all("这是流式输出内容" not in msg for msg in activities))
        self.assertTrue(printer.finish_if_matches("你好，这是流式输出内容。"))
        final_lines = "\n".join("".join(seg for _, seg in ln) for ln in buf.render_lines(80, color=True))
        self.assertEqual(final_lines.count("这是流式输出内容"), 1)


if __name__ == "__main__":
    unittest.main()
