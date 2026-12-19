"""Regression tests for Step 2 static/dynamic context split, cache_control, and trace fields."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.adapters.models.litellm_model import _wire_message
from src.harness.agent_loop.run_turn import ToolCall
from src.harness.context.assembler import ContextAssembler, ContextBudget
from src.harness.memory.manager import MemoryManager
from src.runtime.task.state import TaskState, TaskStateStore


class StaticDynamicContextSplitTest(unittest.TestCase):
    def test_static_prefix_is_byte_identical_across_mode_task_and_memory_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            workspace = root / "repo"
            (workspace / ".git").mkdir(parents=True)
            (workspace / "MINICC.md").write_text("PROJECT_RULE_ALPHA", encoding="utf-8")
            state = root / "state"
            state.mkdir()

            memory = MemoryManager(state, "proj-step2")
            task_store = TaskStateStore(state / "task.json")

            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                assembler = ContextAssembler(
                    workspace,
                    trace_path=state / "traces.jsonl",
                    memory=memory,
                    task_store=task_store,
                )
                r_normal = assembler.assemble([{"role": "user", "content": "hello"}], mode="normal")

                task_store.save(TaskState(goal="Implement static prefix split", decisions=["keep system immutable"]))
                memory.remember(
                    {"content": "用户偏好简洁直接的中文回复", "category": "user_preference", "scope": "global", "source_type": "user_instruction"},
                    None,
                )
                r_plan = assembler.assemble([{"role": "user", "content": "简洁直接"}], mode="plan")
                r_goal = assembler.assemble([{"role": "user", "content": "简洁直接"}], mode="goal")

            # messages[0] is byte-for-byte identical across mode, task_state, and memory changes.
            self.assertEqual(r_normal.messages[0]["content"], r_plan.messages[0]["content"])
            self.assertEqual(r_plan.messages[0]["content"], r_goal.messages[0]["content"])
            self.assertEqual(r_normal.messages[0].get("cache_control"), {"type": "ephemeral"})

            # Static prefix carries project rules & env, NOT mode/task/memory.
            static_text = r_plan.messages[0]["content"]
            self.assertIn("PROJECT_RULE_ALPHA", static_text)
            self.assertIn("运行环境：", static_text)
            self.assertNotIn("Plan（只读规划模式）", static_text)
            self.assertNotIn("Implement static prefix split", static_text)
            self.assertNotIn("用户偏好简洁直接的中文回复", static_text)

            # Dynamic content lives in trailing <system-reminder> user message.
            reminder_msg = r_plan.messages[-1]
            self.assertEqual(reminder_msg["role"], "user")
            self.assertTrue(reminder_msg["content"].startswith("<system-reminder>"))
            self.assertTrue(reminder_msg["content"].endswith("</system-reminder>"))
            self.assertIn("Plan（只读规划模式）", reminder_msg["content"])
            self.assertIn("Implement static prefix split", reminder_msg["content"])
            self.assertIn("用户偏好简洁直接的中文回复", reminder_msg["content"])

            # Trace carries new breakdown fields.
            self.assertGreater(r_plan.trace.static_prefix_tokens, 0)
            self.assertGreater(r_plan.trace.reminder_tokens, 0)
            self.assertEqual(r_plan.trace.available_input_tokens, assembler.budget.available_input_tokens)

    def test_reminder_is_appended_after_trailing_tool_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            workspace = root / "repo"
            workspace.mkdir()
            state = root / "state"
            state.mkdir()

            call = ToolCall(call_id="c1", name="read", arguments='{"path":"a.py"}')
            messages = [
                {"role": "user", "content": "read a.py"},
                {"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool", "content": "print(1)", "call_id": "c1"},
            ]
            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                assembler = ContextAssembler(
                    workspace,
                    trace_path=state / "traces.jsonl",
                    memory=MemoryManager(state, "proj-tool-order"),
                    task_store=TaskStateStore(state / "task.json"),
                )
                result = assembler.assemble(messages, mode="goal")

            self.assertEqual([m["role"] for m in result.messages], ["system", "user", "assistant", "tool", "user"])
            self.assertTrue(result.messages[-1]["content"].startswith("<system-reminder>"))

    def test_compression_keeps_static_prefix_immutable_and_inserts_summary_in_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            workspace = root / "repo"
            workspace.mkdir()
            state = root / "state"
            state.mkdir()

            budget = ContextBudget(
                context_window_tokens=2000,
                output_tokens=512,
                reserve_tokens=256,
                compression_threshold=0.50,
                compression_target=0.35,
                min_recent_turns=1,
            )
            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                assembler = ContextAssembler(
                    workspace,
                    budget=budget,
                    trace_path=state / "traces.jsonl",
                    memory=MemoryManager(state, "proj-compress"),
                    task_store=TaskStateStore(state / "task.json"),
                )
                short_res = assembler.assemble([{"role": "user", "content": "short"}])
                long_msgs = [
                    {"role": "user", "content": "turn 1 " + ("a" * 800)},
                    {"role": "assistant", "content": "reply 1 " + ("b" * 800)},
                    {"role": "user", "content": "turn 2 " + ("c" * 800)},
                    {"role": "assistant", "content": "reply 2 " + ("d" * 800)},
                    {"role": "user", "content": "final request"},
                ]
                comp_res = assembler.assemble(long_msgs)

            self.assertTrue(comp_res.trace.summarized)
            self.assertEqual(short_res.messages[0]["content"], comp_res.messages[0]["content"])
            self.assertEqual(comp_res.messages[1]["role"], "user")
            self.assertIn("历史会话压缩摘要", comp_res.messages[1]["content"])
            self.assertNotIn("history_summary", comp_res.trace.shed_sections)


class WireMessageCacheControlTest(unittest.TestCase):
    def test_cache_control_only_sent_when_prompt_caching_enabled(self) -> None:
        msg = {
            "role": "system",
            "content": "stable system prompt",
            "cache_control": {"type": "ephemeral"},
        }
        plain = _wire_message(msg, prompt_caching=False)
        self.assertEqual(plain, {"role": "system", "content": "stable system prompt"})

        cached = _wire_message(msg, prompt_caching=True)
        self.assertEqual(
            cached,
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "stable system prompt",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
        )


if __name__ == "__main__":
    unittest.main()
