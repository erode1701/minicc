"""Regression tests for Step 1 context foundation bugfixes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.harness.agent_loop.run_turn import (
    ModelReply,
    ToolCall,
    TurnLimits,
    TurnRecord,
    run_turn,
)
from src.harness.context.assembler import ContextAssembler, ContextBudget, repo_root
from src.harness.memory.manager import MemoryManager
from src.harness.tools.base import BaseTool, ToolResult
from src.harness.tools.executor import ToolExecutor
from src.harness.tools.registry import ToolRegistry
from src.runtime.task.state import TaskStateStore


class _AlwaysInvalidTool(BaseTool):
    name = "bad_tool"
    description = "Always requires integer x"
    parameters = {
        "type": "object",
        "properties": {"x": {"type": "integer"}},
        "required": ["x"],
    }
    read_only = True

    def __init__(self) -> None:
        self.exec_count = 0

    def execute(self, arguments: dict, checkpoint) -> str:  # pragma: no cover - schema validation blocks it
        self.exec_count += 1
        return "ok"


class _OversizedTool(BaseTool):
    name = "big_log"
    description = "Returns oversized output"
    parameters = {"type": "object", "properties": {}}
    read_only = True

    def __init__(self, payload: str) -> None:
        self._payload = payload

    def execute(self, arguments: dict, checkpoint) -> str:
        return self._payload


class CircuitBreakerStabilityTest(unittest.TestCase):
    def test_tripped_tool_stays_in_offered_and_is_blocked_at_entry(self) -> None:
        registry = ToolRegistry()
        bad = _AlwaysInvalidTool()
        registry.register(bad)
        seen_offered: list[tuple[str, ...]] = []
        step = 0

        def fake_complete(messages, tools=(), timeout=None):
            nonlocal step
            seen_offered.append(tuple(t.name for t in tools))
            step += 1
            if step <= 4:
                return ModelReply(
                    content=None,
                    calls=(ToolCall(call_id=f"c{step}", name="bad_tool", arguments=json.dumps({"x": f"not_int_{step}"})),),
                )
            return ModelReply(content="done")

        turn = TurnRecord(messages=[{"role": "user", "content": "run bad tool"}])
        gen = run_turn([], turn, fake_complete, registry, TurnLimits())
        with self.assertRaises(StopIteration) as ctx:
            next(gen)
        result = ctx.exception.value

        self.assertEqual(result, "done")
        self.assertEqual(turn.state, "done")
        self.assertEqual(bad.exec_count, 0)
        # Every request (including the 4th after tripping) sees the exact same tool schema list.
        self.assertEqual(seen_offered, [("bad_tool",)] * 5)
        self.assertEqual(turn.tool_ledger["c3"]["status"], "completed")
        self.assertIn("TOOL_CIRCUIT_OPEN", turn.tool_ledger["c3"]["result"])
        self.assertIn("TOOL_CIRCUIT_OPEN", turn.tool_ledger["c4"]["result"])
        self.assertIn("已因连续参数非法触发熔断", turn.tool_ledger["c4"]["result"])


class MiniccInstructionsLookupTest(unittest.TestCase):
    def _make_assembler(self, workspace: Path, tmp_state: Path, *, budget: ContextBudget | None = None, artifact_dir: Path | None = None) -> ContextAssembler:
        return ContextAssembler(
            workspace,
            budget=budget,
            trace_path=tmp_state / "traces.jsonl",
            memory=MemoryManager(tmp_state, "test-project"),
            task_store=TaskStateStore(tmp_state / "task.json"),
            artifact_dir=artifact_dir,
        )

    def test_loads_global_and_git_root_when_started_in_subdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            global_dir = fake_home / ".minicc"
            global_dir.mkdir(parents=True)
            (global_dir / "MINICC.md").write_text("GLOBAL_RULE_MARKER", encoding="utf-8")

            repo = root / "repo"
            (repo / ".git").mkdir(parents=True)
            (repo / "MINICC.md").write_text("REPO_ROOT_RULE_MARKER", encoding="utf-8")
            sub = repo / "src" / "sub"
            sub.mkdir(parents=True)
            # Intermediate subdir MINICC.md should NOT be loaded under the two-location rule.
            (sub / "MINICC.md").write_text("SUBDIR_IGNORED_MARKER", encoding="utf-8")

            state = root / "state"
            state.mkdir()
            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                assembler = self._make_assembler(sub, state)
                result = assembler.assemble([{"role": "user", "content": "hi"}])

            sys_text = result.messages[0]["content"]
            self.assertEqual(repo_root(sub), repo.resolve())
            self.assertIn("GLOBAL_RULE_MARKER", sys_text)
            self.assertIn("REPO_ROOT_RULE_MARKER", sys_text)
            self.assertLess(sys_text.index("GLOBAL_RULE_MARKER"), sys_text.index("REPO_ROOT_RULE_MARKER"))
            self.assertNotIn("SUBDIR_IGNORED_MARKER", sys_text)

            inst_sources = [s for s in result.trace.sources if s["kind"] == "instruction"]
            self.assertEqual(len(inst_sources), 2)
            self.assertFalse(any(s["truncated"] for s in inst_sources))

    def test_missing_minicc_files_are_skipped_without_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "empty_home"
            fake_home.mkdir()
            workspace = root / "plain_dir"
            workspace.mkdir()
            state = root / "state"
            state.mkdir()
            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                assembler = self._make_assembler(workspace, state)
                result = assembler.assemble([{"role": "user", "content": "hi"}])
            inst_sources = [s for s in result.trace.sources if s["kind"] == "instruction"]
            self.assertEqual(inst_sources, [])

    def test_non_git_workspace_falls_back_to_workspace_and_warns_on_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "empty_home"
            fake_home.mkdir()
            workspace = root / "plain_dir"
            workspace.mkdir()
            (workspace / "MINICC.md").write_text("A" * 12500, encoding="utf-8")
            state = root / "state"
            state.mkdir()
            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                assembler = self._make_assembler(workspace, state)
                result = assembler.assemble([{"role": "user", "content": "hi"}])

            sys_text = result.messages[0]["content"]
            self.assertIn("[…此规则文件已按上限截断，请精简或拆分…]", sys_text)
            inst_sources = [s for s in result.trace.sources if s["kind"] == "instruction"]
            self.assertEqual(len(inst_sources), 1)
            self.assertTrue(inst_sources[0]["truncated"])
            self.assertEqual(inst_sources[0]["chars"], 12000)


class SingleTruncationTest(unittest.TestCase):
    def test_executor_trimmed_result_is_not_retrimmed_or_respilled_by_assembler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "empty_home"
            fake_home.mkdir()
            workspace = root / "repo"
            workspace.mkdir()
            state = root / "state"
            state.mkdir()
            artifact_dir = root / "tool-outputs"

            lines = [f"line {i}: normal log output padding text for size" for i in range(1, 300)]
            lines[120] = "ERROR: critical database failure on shard 7"
            raw_payload = "\n".join(lines)
            self.assertGreater(len(raw_payload), 8000)

            tool = _OversizedTool(raw_payload)
            executor = ToolExecutor(artifact_dir=artifact_dir)
            call = ToolCall(call_id="call_big_1", name="big_log", arguments="{}")
            outcome = executor.execute(call, (tool,), lambda: None)
            self.assertIsNone(outcome.error_code)
            model_text = outcome.model_content()
            self.assertIn("--- 关键错误行 ---", model_text)
            self.assertIn("ERROR: critical database failure on shard 7", model_text)

            expected_log = artifact_dir / "call_big_1.log"
            self.assertTrue(expected_log.is_file())
            self.assertEqual(expected_log.read_text(encoding="utf-8"), raw_payload)

            budget = ContextBudget(
                context_window_tokens=6000,
                output_tokens=1024,
                reserve_tokens=512,
                compression_threshold=0.50,
                compression_target=0.30,
                min_recent_turns=1,
                tool_result_max_chars=1000,
            )
            messages = [
                {"role": "user", "content": "first turn " + ("x" * 200)},
                {"role": "assistant", "content": "first reply"},
                {"role": "user", "content": "check big log"},
                {"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool", "content": model_text, "call_id": call.call_id},
            ]
            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                assembler = ContextAssembler(
                    workspace,
                    budget=budget,
                    trace_path=state / "traces.jsonl",
                    memory=MemoryManager(state, "test-project"),
                    task_store=TaskStateStore(state / "task.json"),
                    artifact_dir=artifact_dir,
                )
                result = assembler.assemble(messages)

            tool_msgs = [m for m in result.messages if m["role"] == "tool"]
            self.assertEqual(len(tool_msgs), 1)
            assembled_tool_text = tool_msgs[0]["content"]
            self.assertIn("--- 关键错误行 ---", assembled_tool_text)
            self.assertIn("ERROR: critical database failure on shard 7", assembled_tool_text)
            self.assertIn(str(expected_log), assembled_tool_text)
            # Only the single original .log file exists; no tool-*-*.txt pseudo-original was created.
            self.assertEqual(sorted(p.name for p in artifact_dir.iterdir()), ["call_big_1.log"])
            self.assertFalse(any(s["kind"] == "tool_result_trim" for s in result.trace.sources))


if __name__ == "__main__":
    unittest.main()
