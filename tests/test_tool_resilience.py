"""TDD tests for Wave 1 tool resilience contracts:
1. Three-layer argument validation hints and per-tool circuit breaker
2. ToolResult oversized governance (disk spill + structured head/tail/error summary + summarizer + bash 256 KiB)
3. Read vs Write layered retry policy (read-only retries, write/elevated never auto-retry)
4. Unified per-tool timeout and cooperative CancellationToken propagation (ToolExecutor, Bash, MCP, ChatSession, Terminal)
"""

from __future__ import annotations

import io
import json
import sys
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from src.adapters.mcp.client import McpServerConfig, McpStdioClient, McpTool
from src.client.terminal_chat import PermissionModeController, _safe_run_turn
from src.harness.agent_loop.run_turn import ModelReply, TurnLimits, TurnRecord, run_turn
from src.harness.tools.base import ApprovalAction, ApprovalSpec, BaseTool, ToolCall, ToolFailure, ToolTimeout
from src.harness.tools.builtins.bash import BashTool
from src.harness.tools.executor import PendingApproval, ToolExecutor
from src.harness.tools.registry import ToolRegistry
from src.runtime.session.chat_session import ChatSession


class _StrictSchemaTool(BaseTool):
    name = "strict_tool"
    description = "Strict schema tool for validation and circuit breaker tests."
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["fast", "slow"]},
            "count": {"type": "integer"},
        },
        "required": ["mode"],
        "additionalProperties": False,
    }

    def execute(self, arguments: dict, checkpoint) -> str:
        checkpoint()
        return f"ran:{arguments['mode']}:{arguments.get('count', 0)}"


class _FallbackTool(BaseTool):
    name = "fallback_tool"
    description = "Always-valid fallback tool."
    read_only = True
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    def execute(self, arguments: dict, checkpoint) -> str:
        checkpoint()
        return "fallback_ok"


class _LargeOutputTool(BaseTool):
    name = "large_output_tool"
    description = "Produces oversized output with header, error lines, and tail."
    read_only = True
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self, payload: str) -> None:
        self._payload = payload

    def execute(self, arguments: dict, checkpoint) -> str:
        checkpoint()
        return self._payload


class _FlakyReadTool(BaseTool):
    name = "flaky_read"
    description = "Read-only tool that fails transiently before succeeding."
    read_only = True
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self, failures: list[Exception], on_call=None) -> None:
        self._failures = list(failures)
        self._on_call = on_call
        self.calls = 0

    def execute(self, arguments: dict, checkpoint) -> str:
        self.calls += 1
        if self._on_call is not None:
            self._on_call(self.calls)
        checkpoint()
        if self._failures:
            raise self._failures.pop(0)
        return "read_recovered_ok"


class _FlakyWriteTool(BaseTool):
    name = "flaky_write"
    description = "Write tool that fails with retryable/timeout error."
    read_only = False
    requires_approval = False
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.calls = 0

    def execute(self, arguments: dict, checkpoint) -> str:
        self.calls += 1
        checkpoint()
        raise self._error


class _ElevatedTool(BaseTool):
    name = "elevated_op"
    description = "High-risk elevated tool."
    read_only = True
    requires_approval = True
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.calls = 0

    def execute(self, arguments: dict, checkpoint) -> str:
        raise ToolFailure("APPROVAL_REQUIRED", "approval required")

    def approval(self, arguments: dict, checkpoint) -> ApprovalAction:
        def _run(cp) -> str:
            self.calls += 1
            cp()
            raise self._error

        return ApprovalSpec(preview="elevated action", run=_run, kind="bash", elevated=True)


class _SlowReadTool(BaseTool):
    name = "slow_read"
    description = "Slow read-only tool polling checkpoint."
    read_only = True
    timeout_seconds: float | None = 0.05
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(
        self,
        *,
        timeout_seconds: float | None = 0.05,
        duration: float = 2.0,
        started_event: threading.Event | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self._duration = duration
        self._started_event = started_event
        self.calls = 0

    def execute(self, arguments: dict, checkpoint) -> str:
        self.calls += 1
        if self._started_event is not None:
            self._started_event.set()
        deadline = time.monotonic() + self._duration
        while time.monotonic() < deadline:
            checkpoint()
            time.sleep(0.01)
        return "slow_done"


def _build_oversized_log() -> tuple[str, int]:
    header = [
        "HEADER_START_MARKER: test suite initialized",
        "HEADER_LINE_2: loading fixtures",
    ]
    body_before = [f"info: step {i:03d} completed cleanly with padding {'x' * 30}" for i in range(120)]
    errors = [
        "Traceback (most recent call last):",
        '  File "src/app/worker.py", line 42, in run_job',
        "AssertionError: expected 42 got 0",
    ]
    body_after = [f"info: teardown {i:03d} completed cleanly with padding {'y' * 30}" for i in range(120)]
    tail = [
        "TAIL_SUMMARY: duration=3.14s",
        "TAIL_END_MARKER: 1 failed, 239 passed",
    ]
    lines = header + body_before + errors + body_after + tail
    text = "\n".join(lines)
    assert len(text) > 10_000
    return text, len(lines)


class TestArgumentValidationAndCircuitBreaker(TestCase):
    def test_schema_validation_error_includes_helpful_hints(self) -> None:
        executor = ToolExecutor()
        tool = _StrictSchemaTool()

        # 1. Wrong type
        res_type = executor.execute(
            ToolCall("c1", "strict_tool", json.dumps({"mode": "fast", "count": "not_an_int"})),
            (tool,),
            lambda: None,
        )
        self.assertEqual(res_type.error_code, "INVALID_ARGUMENTS")
        self.assertIn("integer", res_type.content.lower())

        # 2. Invalid enum value
        res_enum = executor.execute(
            ToolCall("c2", "strict_tool", json.dumps({"mode": "turbo"})),
            (tool,),
            lambda: None,
        )
        self.assertEqual(res_enum.error_code, "INVALID_ARGUMENTS")
        self.assertIn("fast", res_enum.content)
        self.assertIn("slow", res_enum.content)

        # 3. Unexpected additional field
        res_extra = executor.execute(
            ToolCall("c3", "strict_tool", json.dumps({"mode": "fast", "bogus_field": 123})),
            (tool,),
            lambda: None,
        )
        self.assertEqual(res_extra.error_code, "INVALID_ARGUMENTS")
        self.assertIn("bogus_field", res_extra.content)

    def test_per_tool_circuit_breaker_opens_on_three_different_invalid_calls(self) -> None:
        registry = ToolRegistry()
        registry.register(_StrictSchemaTool())
        registry.register(_FallbackTool())

        offered_history: list[tuple[str, ...]] = []
        replies = iter(
            [
                ModelReply(None, (ToolCall("c1", "strict_tool", json.dumps({})),)),
                ModelReply(None, (ToolCall("c2", "strict_tool", json.dumps({"mode": "invalid_enum"})),)),
                ModelReply(None, (ToolCall("c3", "strict_tool", "{broken json"),)),
                ModelReply("switched to fallback"),
            ]
        )

        def complete(messages, offered, timeout):
            offered_history.append(tuple(t.name for t in offered))
            return next(replies)

        turn = TurnRecord(messages=[{"role": "user", "content": "test circuit breaker"}])
        driver = run_turn([], turn, complete, registry, TurnLimits())
        try:
            next(driver)
            self.fail("Expected turn to complete without pauses")
        except StopIteration as done:
            self.assertEqual(done.value, "switched to fallback")

        tool_messages = [m["content"] for m in turn.messages if m["role"] == "tool"]
        self.assertEqual(len(tool_messages), 3)
        self.assertTrue(
            any("TOOL_CIRCUIT_OPEN" in msg for msg in tool_messages),
            f"Expected TOOL_CIRCUIT_OPEN in tool messages, got: {tool_messages}",
        )
        # First 3 requests offered strict_tool; 4th request must mask it while keeping fallback_tool.
        self.assertIn("strict_tool", offered_history[0])
        self.assertEqual(len(offered_history), 4)
        self.assertNotIn("strict_tool", offered_history[3])
        self.assertIn("fallback_tool", offered_history[3])

    def test_circuit_breaker_resets_after_valid_call(self) -> None:
        registry = ToolRegistry()
        registry.register(_StrictSchemaTool())

        offered_history: list[tuple[str, ...]] = []
        replies = iter(
            [
                ModelReply(None, (ToolCall("c1", "strict_tool", json.dumps({})),)),
                ModelReply(None, (ToolCall("c2", "strict_tool", json.dumps({"mode": "bad"})),)),
                ModelReply(None, (ToolCall("c3", "strict_tool", json.dumps({"mode": "fast", "count": 1})),)),
                ModelReply(None, (ToolCall("c4", "strict_tool", json.dumps({})),)),
                ModelReply(None, (ToolCall("c5", "strict_tool", json.dumps({"mode": "bad2"})),)),
                ModelReply("still available"),
            ]
        )

        def complete(messages, offered, timeout):
            offered_history.append(tuple(t.name for t in offered))
            return next(replies)

        turn = TurnRecord(messages=[{"role": "user", "content": "test reset"}])
        driver = run_turn([], turn, complete, registry, TurnLimits())
        try:
            next(driver)
            self.fail("Expected turn to complete without pauses")
        except StopIteration as done:
            self.assertEqual(done.value, "still available")

        tool_messages = [m["content"] for m in turn.messages if m["role"] == "tool"]
        self.assertFalse(any("TOOL_CIRCUIT_OPEN" in msg for msg in tool_messages))
        self.assertIn("strict_tool", offered_history[-1])


class TestToolResultGovernance(TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)

    def test_large_result_spills_to_artifact_and_returns_structured_summary(self) -> None:
        raw_output, total_lines = _build_oversized_log()
        tool = _LargeOutputTool(raw_output)
        executor = ToolExecutor(artifact_dir=self.tmp_dir)

        res = executor.execute(ToolCall("call_big_1", "large_output_tool", "{}"), (tool,), lambda: None)
        self.assertIsNone(res.error_code)
        self.assertLessEqual(len(res.content), 8_000)

        artifact_files = list(self.tmp_dir.glob("*call_big_1*"))
        self.assertEqual(len(artifact_files), 1, f"Expected 1 spilled artifact file, found: {list(self.tmp_dir.iterdir())}")
        artifact_path = artifact_files[0]
        self.assertEqual(artifact_path.read_text(encoding="utf-8"), raw_output)

        self.assertIn(artifact_path.name, res.content)
        self.assertIn("HEADER_START_MARKER", res.content)
        self.assertIn("AssertionError: expected 42 got 0", res.content)
        self.assertIn("TAIL_END_MARKER", res.content)
        self.assertTrue(
            str(total_lines) in res.content or str(len(raw_output)) in res.content,
            f"Expected total line/char count in summary, got:\n{res.content[:500]}",
        )

    def test_large_result_uses_result_summarizer_callback_and_keeps_artifact_path(self) -> None:
        raw_output, _ = _build_oversized_log()
        tool = _LargeOutputTool(raw_output)
        seen_inputs: list[str] = []

        def summarizer(text: str) -> str:
            seen_inputs.append(text)
            return "CUSTOM_SUMMARY: 1 AssertionError in worker.py"

        executor = ToolExecutor(artifact_dir=self.tmp_dir, result_summarizer=summarizer)
        res = executor.execute(ToolCall("call_big_2", "large_output_tool", "{}"), (tool,), lambda: None)

        self.assertIsNone(res.error_code)
        self.assertEqual(len(seen_inputs), 1)
        self.assertEqual(seen_inputs[0], raw_output)
        self.assertLessEqual(len(res.content), 8_000)
        self.assertIn("CUSTOM_SUMMARY: 1 AssertionError in worker.py", res.content)

        artifact_files = list(self.tmp_dir.glob("*call_big_2*"))
        self.assertEqual(len(artifact_files), 1)
        self.assertEqual(artifact_files[0].read_text(encoding="utf-8"), raw_output)
        self.assertIn(artifact_files[0].name, res.content)

    def test_bash_tool_allows_output_over_16kib_without_killing(self) -> None:
        bash = BashTool(self.tmp_dir, use_sandbox=False)
        executor = ToolExecutor(artifact_dir=self.tmp_dir / "artifacts")
        # Generate ~40 KiB of output (> 16 KiB old limit, < 256 KiB new limit)
        cmd = f"{sys.executable} -c 'print(\"BEGIN_40K\"); [print(f\"line {{i:04d}} \" + \"A\"*40) for i in range(800)]; print(\"END_40K\")'"
        pending = executor.execute(
            ToolCall("bash_40k", "bash", json.dumps({"command": cmd})),
            (bash,),
            lambda: None,
        )
        self.assertIsInstance(pending, PendingApproval)
        res = executor.resume(pending, True, lambda: None)

        self.assertIsNone(res.error_code, f"Bash should not fail on ~40 KiB output, got {res.error_code}: {res.content[:200]}")
        self.assertLessEqual(len(res.content), 8_000)
        self.assertIn("BEGIN_40K", res.content)
        self.assertIn("END_40K", res.content)


class TestReadWriteRetryPolicy(TestCase):
    def test_base_tool_and_tool_failure_expose_resilience_fields(self) -> None:
        tool = _StrictSchemaTool()
        self.assertIs(tool.idempotent, False)
        self.assertEqual(tool.timeout_seconds, 30.0)
        self.assertIs(ToolFailure("TEMP", "transient", retryable=True).retryable, True)
        self.assertIs(ToolFailure("PERM", "permanent").retryable, False)

    def test_read_only_tool_retries_on_retryable_failure_and_succeeds(self) -> None:
        tool = _FlakyReadTool(
            [
                ToolFailure("TEMP", "transient 1", retryable=True),
                ToolFailure("TEMP", "transient 2", retryable=True),
            ]
        )
        executor = ToolExecutor(read_retry_base_delay=0.01)
        res = executor.execute(ToolCall("r1", "flaky_read", "{}"), (tool,), lambda: None)

        self.assertIsNone(res.error_code)
        self.assertEqual(res.content, "read_recovered_ok")
        self.assertEqual(tool.calls, 3)

    def test_read_only_tool_retries_on_tool_timeout_and_succeeds(self) -> None:
        tool = _FlakyReadTool(
            [
                ToolTimeout("TOOL_TIMEOUT", "timeout 1"),
                ToolTimeout("TOOL_TIMEOUT", "timeout 2"),
            ]
        )
        executor = ToolExecutor(read_retry_base_delay=0.01)
        res = executor.execute(ToolCall("r2", "flaky_read", "{}"), (tool,), lambda: None)

        self.assertIsNone(res.error_code)
        self.assertEqual(res.content, "read_recovered_ok")
        self.assertEqual(tool.calls, 3)

    def test_write_tool_never_auto_retries_and_guides_state_check(self) -> None:
        executor = ToolExecutor(read_retry_base_delay=0.01)

        write_retryable = _FlakyWriteTool(ToolFailure("TEMP", "write transient", retryable=True))
        res1 = executor.execute(ToolCall("w1", "flaky_write", "{}"), (write_retryable,), lambda: None)
        self.assertEqual(write_retryable.calls, 1)
        self.assertEqual(res1.error_code, "TEMP")
        self.assertTrue(
            any(k in res1.content for k in ("状态", "检查", "确认", "核查")),
            f"Expected state-check guidance in write failure message, got: {res1.content}",
        )

        write_timeout = _FlakyWriteTool(ToolTimeout("TOOL_TIMEOUT", "write timed out"))
        res2 = executor.execute(ToolCall("w2", "flaky_write", "{}"), (write_timeout,), lambda: None)
        self.assertEqual(write_timeout.calls, 1)
        self.assertEqual(res2.error_code, "TOOL_TIMEOUT")
        self.assertTrue(
            any(k in res2.content for k in ("状态", "检查", "确认", "核查")),
            f"Expected state-check guidance in write timeout message, got: {res2.content}",
        )

    def test_elevated_operation_never_auto_retries(self) -> None:
        tool = _ElevatedTool(ToolFailure("TEMP", "transient elevated", retryable=True))
        executor = ToolExecutor(read_retry_base_delay=0.01)
        pending = executor.execute(ToolCall("e1", "elevated_op", "{}"), (tool,), lambda: None)
        self.assertIsInstance(pending, PendingApproval)
        self.assertTrue(pending.elevated)

        res = executor.resume(pending, True, lambda: None)
        self.assertEqual(tool.calls, 1)
        self.assertEqual(res.error_code, "TEMP")


class TestTimeoutAndCancellation(TestCase):
    def test_cancellation_token_exports_and_behavior(self) -> None:
        from src.harness.tools.base import CancellationToken, ToolCancelled

        token = CancellationToken()
        self.assertFalse(token.is_cancelled)
        token.raise_if_cancelled()

        token.cancel()
        self.assertTrue(token.is_cancelled)
        with self.assertRaises(ToolCancelled) as ctx:
            token.raise_if_cancelled()
        self.assertEqual(ctx.exception.code, "TOOL_CANCELLED")

    def test_per_tool_timeout_enforced_within_long_turn(self) -> None:
        tool = _SlowReadTool(timeout_seconds=0.05, duration=3.0)
        executor = ToolExecutor(read_retry_base_delay=0.01)

        started = time.monotonic()
        res = executor.execute(ToolCall("t1", "slow_read", "{}"), (tool,), lambda: None)
        elapsed = time.monotonic() - started

        self.assertEqual(res.error_code, "TOOL_TIMEOUT")
        self.assertLess(elapsed, 1.0, f"Per-tool timeout should trigger quickly, took {elapsed:.2f}s")

    def test_cancellation_token_interrupts_running_tool(self) -> None:
        from src.harness.tools.base import CancellationToken

        token = CancellationToken()
        started_event = threading.Event()
        tool = _SlowReadTool(timeout_seconds=10.0, duration=5.0, started_event=started_event)
        executor = ToolExecutor(read_retry_base_delay=0.01)

        def _cancel_later() -> None:
            started_event.wait(timeout=2.0)
            time.sleep(0.03)
            token.cancel()

        canceller = threading.Thread(target=_cancel_later, daemon=True)
        canceller.start()

        t0 = time.monotonic()
        res = executor.execute(ToolCall("cancel1", "slow_read", "{}"), (tool,), token.raise_if_cancelled)
        elapsed = time.monotonic() - t0
        canceller.join(timeout=1.0)

        self.assertEqual(res.error_code, "TOOL_CANCELLED")
        self.assertLess(elapsed, 0.8, f"Cancellation should interrupt running tool promptly, took {elapsed:.2f}s")

    def test_cancellation_token_interrupts_retry_backoff_sleep(self) -> None:
        from src.harness.tools.base import CancellationToken

        token = CancellationToken()
        first_call = threading.Event()
        tool = _FlakyReadTool(
            [ToolFailure("TEMP", "flaky", retryable=True)],
            on_call=lambda n: first_call.set() if n == 1 else None,
        )
        executor = ToolExecutor(read_retry_base_delay=5.0)

        def _cancel_during_backoff() -> None:
            first_call.wait(timeout=2.0)
            time.sleep(0.05)
            token.cancel()

        canceller = threading.Thread(target=_cancel_during_backoff, daemon=True)
        canceller.start()

        t0 = time.monotonic()
        res = executor.execute(ToolCall("cancel_backoff", "flaky_read", "{}"), (tool,), token.raise_if_cancelled)
        elapsed = time.monotonic() - t0
        canceller.join(timeout=1.0)

        self.assertEqual(res.error_code, "TOOL_CANCELLED")
        self.assertEqual(tool.calls, 1)
        self.assertLess(elapsed, 1.0, f"Backoff sleep should be interrupted by cancel, took {elapsed:.2f}s")

    def test_mcp_stdio_client_aborts_on_checkpoint_cancel_and_sends_notification(self) -> None:
        from src.harness.tools.base import ToolCancelled

        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_file = tmp_path / "mcp_requests.jsonl"
            server_script = tmp_path / "slow_mcp_server.py"
            server_script.write_text(
                "\n".join(
                    [
                        "import json, sys",
                        f"log_path = {str(log_file)!r}",
                        "for raw in sys.stdin:",
                        "    line = raw.strip()",
                        "    if not line:",
                        "        continue",
                        "    msg = json.loads(line)",
                        "    with open(log_path, 'a', encoding='utf-8') as f:",
                        "        f.write(json.dumps(msg) + '\\n')",
                        "    method = msg.get('method')",
                        "    req_id = msg.get('id')",
                        "    if method == 'initialize':",
                        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': {'protocolVersion': '2024-11-05', 'capabilities': {}}}) + '\\n')",
                        "        sys.stdout.flush()",
                        "    elif method == 'tools/list':",
                        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': [{'name': 'hang', 'description': 'hangs', 'inputSchema': {'type': 'object'}}]}}) + '\\n')",
                        "        sys.stdout.flush()",
                        "    elif method == 'tools/call':",
                        "        # Intentionally do not respond; keep reading stdin for notifications/cancelled",
                        "        pass",
                    ]
                ),
                encoding="utf-8",
            )

            cfg = McpServerConfig(
                name="slow_srv",
                command=sys.executable,
                args=("-u", str(server_script)),
                read_only=True,
                timeout=5.0,
            )
            client = McpStdioClient(cfg, workspace=tmp_path)
            self.addCleanup(client.close)

            # Warm up handshake so call_tool enters tools/call wait immediately
            self.assertEqual(len(client.list_tools()), 1)

            mcp_tool = McpTool(client, "slow_srv", "hang", "hangs", {"type": "object"}, read_only=True)
            trigger_at = time.monotonic() + 0.08

            def checkpoint() -> None:
                if time.monotonic() >= trigger_at:
                    raise ToolCancelled("TOOL_CANCELLED", "user cancelled")

            t0 = time.monotonic()
            with self.assertRaises(ToolCancelled):
                mcp_tool.execute({}, checkpoint)
            elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 2.0, f"MCP wait should abort promptly on checkpoint cancel, took {elapsed:.2f}s")

            # Wait briefly for server subprocess to flush received notifications/cancelled to log
            deadline = time.monotonic() + 1.0
            methods: list[str | None] = []
            while time.monotonic() < deadline:
                if log_file.exists():
                    lines = [l for l in log_file.read_text(encoding="utf-8").splitlines() if l.strip()]
                    methods = [json.loads(l).get("method") for l in lines]
                    if "notifications/cancelled" in methods:
                        break
                time.sleep(0.02)
            self.assertIn("notifications/cancelled", methods, f"Expected notifications/cancelled, saw: {methods}")

    def test_chat_session_request_cancel_is_non_blocking(self) -> None:
        started_event = threading.Event()
        slow_tool = _SlowReadTool(timeout_seconds=10.0, duration=5.0, started_event=started_event)
        registry = ToolRegistry()
        registry.register(slow_tool)

        replies = iter(
            [
                ModelReply(None, (ToolCall("slow1", "slow_read", "{}"),)),
                ModelReply("cancelled cleanly"),
            ]
        )

        def complete(messages, offered, timeout):
            return next(replies)

        session = ChatSession(complete, registry, TurnLimits(seconds=60))
        outcome: list[object] = []
        errors: list[BaseException] = []

        def _worker() -> None:
            try:
                outcome.append(session.send("start slow tool"))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        worker = threading.Thread(target=_worker, daemon=True)
        worker.start()

        self.assertTrue(started_event.wait(timeout=2.0), "Slow tool did not start in time")
        t0 = time.monotonic()
        session.request_cancel()
        cancel_elapsed = time.monotonic() - t0
        self.assertLess(cancel_elapsed, 0.2, f"request_cancel() must not deadlock _turn_lock, took {cancel_elapsed:.2f}s")

        worker.join(timeout=2.0)
        self.assertFalse(worker.is_alive(), "Worker thread did not exit promptly after request_cancel()")
        self.assertEqual(errors, [])

    def test_terminal_safe_run_turn_catches_keyboard_interrupt_and_cancels(self) -> None:
        class _StubSession:
            def __init__(self) -> None:
                self.cancel_requested = False

            def request_cancel(self) -> None:
                self.cancel_requested = True

        stub = _StubSession()

        def _interrupted_starter():
            raise KeyboardInterrupt()

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                _safe_run_turn(stub, _interrupted_starter, PermissionModeController(), None, False)  # type: ignore[arg-type]
            except KeyboardInterrupt:
                self.fail("_safe_run_turn leaked KeyboardInterrupt instead of handling it cleanly")

        self.assertTrue(stub.cancel_requested, "Expected _safe_run_turn to call session.request_cancel() on KeyboardInterrupt")
