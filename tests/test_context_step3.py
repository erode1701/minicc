"""Regression tests for Step 3 persistent compactions, /compact, and live ctx:% status bar."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.client.terminal_chat import PermissionModeController, TerminalInput
from src.harness.agent_loop.run_turn import ModelReply, TurnRecord
from src.harness.context.assembler import ContextAssembler, ContextBudget
from src.harness.memory.manager import MemoryManager
from src.runtime.session.chat_session import ChatSession
from src.runtime.task.state import TaskStateStore


class PersistentCompactionTest(unittest.TestCase):
    def _make_budget(self) -> ContextBudget:
        return ContextBudget(
            context_window_tokens=2000,
            output_tokens=512,
            reserve_tokens=256,
            compression_threshold=0.50,
            compression_target=0.35,
            min_recent_turns=1,
        )

    def test_auto_compaction_persists_once_without_recomputing_or_deleting_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            workspace = root / "repo"
            workspace.mkdir()
            state = root / "state"
            state.mkdir()
            history_path = state / "session.json"

            summarizer_calls = 0

            def fake_summarizer(omitted, max_chars: int) -> str:
                nonlocal summarizer_calls
                summarizer_calls += 1
                return f"## 历史会话压缩摘要\n- 当前目标：完成上下文压缩 #{summarizer_calls}"

            def fake_model(messages, tools=(), timeout=None):
                return ModelReply(content="ok")

            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                assembler = ContextAssembler(
                    workspace,
                    budget=self._make_budget(),
                    trace_path=state / "traces.jsonl",
                    memory=MemoryManager(state, "proj-cmp"),
                    task_store=TaskStateStore(state / "task.json"),
                    history_summarizer=fake_summarizer,
                )
                session = ChatSession(fake_model, context=assembler, history_path=history_path)
                session._history = [
                    TurnRecord([{"role": "user", "content": "turn 1 " + ("a" * 800)}, {"role": "assistant", "content": "r1 " + ("b" * 800)}], "t1"),
                    TurnRecord([{"role": "user", "content": "turn 2 " + ("c" * 800)}, {"role": "assistant", "content": "r2 " + ("d" * 800)}], "t2"),
                ]
                session._save_history()

                # Trigger auto-compaction on a new turn
                session.send("turn 3 short question")
                self.assertEqual(summarizer_calls, 1)

                # Re-running _assemble_context with the same history must NOT call summarizer again
                msgs = [{**m, "_source_turn_id": r.turn_id} for r in session._history for m in r.messages]
                session._assemble_context(msgs, ())
                self.assertEqual(summarizer_calls, 1)

            # Verify session.json kept ALL original turns AND persisted compactions node
            saved = json.loads(history_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["turns"]), 3)
            self.assertEqual(len(saved["compactions"]), 1)
            self.assertEqual(saved["compactions"][0]["source"], "llm")
            self.assertIn("t1", saved["compactions"][0]["covered_turn_ids"])
            self.assertIsNotNone(session.context_status)

    def test_manual_compact_passes_focus_and_preserves_original_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            workspace = root / "repo"
            workspace.mkdir()
            state = root / "state"
            state.mkdir()
            history_path = state / "session.json"

            seen_focus: list[str] = []

            def fake_summarizer(omitted, max_chars: int) -> str:
                seen_focus.extend(str(m.get("content") or "") for m in omitted)
                return "## 历史会话压缩摘要\n- 已保留数据库决策"

            def fake_model(messages, tools=(), timeout=None):
                return ModelReply(content="ok")

            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                assembler = ContextAssembler(
                    workspace,
                    budget=ContextBudget(context_window_tokens=32768, min_recent_turns=1),
                    trace_path=state / "traces.jsonl",
                    memory=MemoryManager(state, "proj-manual-cmp"),
                    task_store=TaskStateStore(state / "task.json"),
                    history_summarizer=fake_summarizer,
                )
                session = ChatSession(fake_model, context=assembler, history_path=history_path)
                session._history = [
                    TurnRecord([{"role": "user", "content": "discuss db " + ("x" * 600)}, {"role": "assistant", "content": "use sqlite " + ("y" * 600)}], "t1"),
                    TurnRecord([{"role": "user", "content": "latest question"}], "t2"),
                ]
                session._save_history()

                stats = session.compact("保留数据库决策")

            self.assertTrue(stats["compacted"])
            self.assertEqual(stats["source"], "llm")
            self.assertEqual(stats["covered_turns"], 1)
            self.assertLess(stats["after_tokens"], stats["before_tokens"])
            self.assertTrue(any("保留数据库决策" in line for line in seen_focus))
            saved = json.loads(history_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["turns"]), 2)
            self.assertEqual(len(saved["compactions"]), 1)

    def test_loads_legacy_session_json_without_compactions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history_path = Path(tmp) / "session.json"
            history_path.write_text(
                json.dumps({"session_id": "old-sid", "mode": "normal", "turns": [{"turn_id": "t1", "messages": [{"role": "user", "content": "hi"}]}]}),
                encoding="utf-8",
            )
            session = ChatSession(lambda m, t=(), to=None: ModelReply(content="ok"), history_path=history_path)
            self.assertEqual(session.session_id, "old-sid")
            self.assertEqual(session._compactions, [])


class LiveContextStatusBarTest(unittest.TestCase):
    def test_status_line_renders_ctx_percentage_and_highlights_high_usage(self) -> None:
        perm = PermissionModeController()
        term_normal = TerminalInput(perm, "deepseek", context_status_getter=lambda: (4200, 10000, 42.0))
        normal_text = "".join(frag[1] for frag in term_normal._status_line())
        self.assertIn("ctx:42%", normal_text)

        term_high = TerminalInput(perm, "deepseek", context_status_getter=lambda: (8500, 10000, 85.0))
        fragments = term_high._status_line()
        self.assertTrue(any(style == "class:toolbar.perm.auto" and "ctx:85%" in text for style, text in fragments))


if __name__ == "__main__":
    unittest.main()
