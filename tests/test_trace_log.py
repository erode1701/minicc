"""TDD contract tests for SessionTraceLogger, run_turn trace events, ChatSession trace persistence, and /trace CLI command."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch

from src.client.terminal_chat import run_terminal_chat
from src.client.tui_selector import SLASH_COMMANDS
from src.harness.agent_loop.run_turn import (
    ApprovalRequest,
    ModelReply,
    ModelRequestError,
    RequestUsage,
    RetryRequest,
    TurnLimits,
    TurnRecord,
    run_turn,
)
from src.harness.tools.base import BaseTool, ToolCall
from src.harness.tools.registry import ToolRegistry
from src.runtime.session.chat_session import ChatSession


class _EchoTool(BaseTool):
    """Real read-only test tool for trace pipeline verification."""

    name = "echo_tool"
    description = "Echo back the provided text."
    read_only = True
    requires_approval = False
    parameters = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": False,
    }

    def execute(self, arguments: dict, checkpoint) -> str:
        checkpoint()
        return f"echo:{arguments['text']}"


class _ApprovalWriteTool(BaseTool):
    """Real tool requiring explicit approval to trigger HITL pause."""

    name = "guarded_action"
    description = "Guarded write tool requiring approval."
    read_only = False
    requires_approval = True
    parameters = {
        "type": "object",
        "properties": {"target": {"type": "string"}},
        "required": ["target"],
        "additionalProperties": False,
    }

    def execute(self, arguments: dict, checkpoint) -> str:
        checkpoint()
        return f"applied:{arguments['target']}"


class SessionTraceLoggerTests(TestCase):
    """Contract 1: SessionTraceLogger JSONL persistence, truncation, tolerant reading, summary, and graceful degradation."""

    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_append_jsonl_auto_fields_immediate_flush_and_private_permissions(self) -> None:
        from src.adapters.storage.trace_log import SessionTraceLogger

        trace_path = self.root / "traces" / "sess-001.jsonl"
        logger = SessionTraceLogger(trace_path, session_id="sess-001")

        logger.log("turn_start", turn_id="t1", user_input="hello trace")
        logger.log("turn_end", turn_id="t1", reply="hi there")

        # Must be flushed immediately and readable from disk without closing.
        self.assertTrue(trace_path.exists())
        raw_lines = [line for line in trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(raw_lines), 2)

        first = json.loads(raw_lines[0])
        second = json.loads(raw_lines[1])
        self.assertEqual(first["event"], "turn_start")
        self.assertEqual(first["session_id"], "sess-001")
        self.assertIsInstance(first.get("ts"), str)
        self.assertTrue(first["ts"])
        self.assertEqual(first["user_input"], "hello trace")

        self.assertEqual(second["event"], "turn_end")
        self.assertEqual(second["session_id"], "sess-001")
        self.assertEqual(second["reply"], "hi there")

        if os.name == "posix":
            dir_mode = stat.S_IMODE(trace_path.parent.stat().st_mode)
            file_mode = stat.S_IMODE(trace_path.stat().st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(file_mode, 0o600)

    def test_large_output_is_bounded_truncated_with_metadata(self) -> None:
        from src.adapters.storage.trace_log import SessionTraceLogger

        trace_path = self.root / "traces" / "truncate.jsonl"
        logger = SessionTraceLogger(trace_path, session_id="sess-trunc")

        huge = "X" * 50_000
        logger.log("tool_result", call_id="c1", name="echo_tool", ok=True, output=huge)
        logger.log("tool_result", call_id="c2", name="echo_tool", ok=True, output="short output")

        events = logger.read_events()
        self.assertEqual(len(events), 2)

        large_ev, small_ev = events[0], events[1]
        self.assertTrue(large_ev.get("truncated"))
        self.assertEqual(large_ev.get("original_chars"), 50_000)
        self.assertIsInstance(large_ev.get("output"), str)
        self.assertLess(len(large_ev["output"]), 50_000)
        self.assertLessEqual(len(large_ev["output"]), 33_500)

        self.assertFalse(small_ev.get("truncated", False))
        self.assertEqual(small_ev["output"], "short output")

    def test_read_events_parses_jsonl_with_limit_and_tolerates_corrupted_lines(self) -> None:
        from src.adapters.storage.trace_log import SessionTraceLogger

        trace_path = self.root / "traces" / "corrupt.jsonl"
        logger = SessionTraceLogger(trace_path, session_id="sess-corrupt")

        # Missing file must return empty list cleanly.
        self.assertEqual(logger.read_events(), [])

        for idx in range(5):
            logger.log("llm_request", step=idx)

        # Inject a corrupted JSON line and a blank line in the middle.
        with trace_path.open("a", encoding="utf-8") as handle:
            handle.write("{not valid json!!!\n\n")

        logger.log("turn_end", step=5)

        all_events = logger.read_events()
        self.assertEqual(len(all_events), 6)
        self.assertEqual([e["step"] for e in all_events], [0, 1, 2, 3, 4, 5])

        recent = logger.read_events(limit=2)
        self.assertEqual(len(recent), 2)
        self.assertEqual([e["step"] for e in recent], [4, 5])

    def test_format_recent_summary_renders_latest_turn_readable_details(self) -> None:
        from src.adapters.storage.trace_log import SessionTraceLogger

        trace_path = self.root / "traces" / "summary.jsonl"
        logger = SessionTraceLogger(trace_path, session_id="sess-sum")

        # Empty log should return a readable message without crashing.
        empty_summary = logger.format_recent_summary(max_turns=1)
        self.assertIsInstance(empty_summary, str)
        self.assertTrue(empty_summary.strip())

        # Turn 1
        logger.log("turn_start", turn_id="t1", user_input="FIRST_TURN_PROMPT")
        logger.log("llm_request", turn_id="t1", step=1, messages=[{"role": "user", "content": "FIRST_TURN_PROMPT"}], tools=[])
        logger.log("llm_response", turn_id="t1", step=1, content="FIRST_TURN_REPLY", tool_calls=[], usage={"model": "m1"}, latency_ms=12)
        logger.log("turn_end", turn_id="t1", reply="FIRST_TURN_REPLY", state="done")

        # Turn 2 with tool call
        logger.log("turn_start", turn_id="t2", user_input="SECOND_TURN_PROMPT")
        logger.log(
            "llm_request",
            turn_id="t2",
            step=1,
            messages=[{"role": "user", "content": "SECOND_TURN_PROMPT"}],
            tools=["echo_tool"],
        )
        logger.log(
            "llm_response",
            turn_id="t2",
            step=1,
            content=None,
            tool_calls=[{"call_id": "c1", "name": "echo_tool", "arguments": '{"text":"ping"}'}],
            usage={"model": "m1", "input_tokens": 20, "output_tokens": 10},
            latency_ms=35,
        )
        logger.log("tool_start", turn_id="t2", call_id="c1", name="echo_tool", arguments={"text": "ping"})
        logger.log("tool_result", turn_id="t2", call_id="c1", name="echo_tool", ok=True, error_code=None, output="echo:ping", latency_ms=5)
        logger.log("llm_request", turn_id="t2", step=2, messages=[{"role": "user", "content": "SECOND_TURN_PROMPT"}], tools=["echo_tool"])
        logger.log(
            "llm_response",
            turn_id="t2",
            step=2,
            content="SECOND_TURN_FINAL_ANSWER",
            tool_calls=[],
            usage={"model": "m1", "input_tokens": 40, "output_tokens": 15},
            latency_ms=28,
        )
        logger.log("turn_end", turn_id="t2", reply="SECOND_TURN_FINAL_ANSWER", state="done")

        summary = logger.format_recent_summary(max_turns=1)
        self.assertIn("SECOND_TURN_PROMPT", summary)
        self.assertIn("echo_tool", summary)
        self.assertIn("SECOND_TURN_FINAL_ANSWER", summary)
        self.assertNotIn("FIRST_TURN_PROMPT", summary)

    def test_write_failure_degrades_silently_without_raising(self) -> None:
        from src.adapters.storage.trace_log import SessionTraceLogger

        # Point trace_path at an existing directory so open(..., "a") triggers IsADirectoryError.
        blocked_path = self.root / "blocked_dir"
        blocked_path.mkdir()
        logger = SessionTraceLogger(blocked_path, session_id="sess-err")

        # Must not raise any exception.
        logger.log("turn_start", turn_id="t1", user_input="should not crash")
        logger.log("turn_end", turn_id="t1", reply="ok")
        self.assertEqual(logger.read_events(), [])

    def test_html_report_renders_full_trace_escapes_xss_and_is_offline(self) -> None:
        from src.adapters.storage.trace_log import SessionTraceLogger, render_trace_html

        trace_path = self.root / "traces" / "2026-12-08_23-45-00_abcd1234.jsonl"
        logger = SessionTraceLogger(trace_path, session_id="abcd1234deadbeef")
        self.assertEqual(logger.html_path, trace_path.with_suffix(".html"))

        xss_payload = "<script>alert(1)</script>"
        logger.log("turn_start", turn_id="t1", mode="normal", user_input=f"Check {xss_payload}")
        logger.log(
            "llm_request",
            turn_id="t1",
            step=1,
            messages=[
                {"role": "system", "content": "SYS_POLICY_MARKER"},
                {"role": "user", "content": f"Check {xss_payload}"},
            ],
            tools=["echo_tool"],
        )
        logger.log(
            "llm_response",
            turn_id="t1",
            step=1,
            content="Calling echo_tool now",
            tool_calls=[{"call_id": "c1", "name": "echo_tool", "arguments": '{"text": "ping"}'}],
            usage={"model": "gpt-trace", "input_tokens": 123, "output_tokens": 45, "cost_usd": 0.0012},
            latency_ms=87,
        )
        logger.log("tool_start", turn_id="t1", call_id="c1", name="echo_tool", arguments={"text": "ping"})
        logger.log(
            "tool_result",
            turn_id="t1",
            call_id="c1",
            name="echo_tool",
            ok=True,
            error_code=None,
            output=f"TOOL_OUT:{xss_payload}",
            latency_ms=14,
        )
        logger.log(
            "llm_request",
            turn_id="t1",
            step=2,
            messages=[
                {"role": "system", "content": "SYS_POLICY_MARKER"},
                {"role": "user", "content": f"Check {xss_payload}"},
                {"role": "tool", "content": f"TOOL_OUT:{xss_payload}", "call_id": "c1"},
            ],
            tools=["echo_tool"],
        )
        logger.log(
            "llm_response",
            turn_id="t1",
            step=2,
            content="FINAL_HTML_REPLY_OK",
            tool_calls=[],
            usage={"model": "gpt-trace", "input_tokens": 200, "output_tokens": 30, "cost_usd": 0.0018},
            latency_ms=62,
        )
        logger.log("turn_end", turn_id="t1", reply="FINAL_HTML_REPLY_OK", state="done")

        rendered = render_trace_html(
            logger.read_events(),
            session_id="abcd1234deadbeef",
            trace_path=trace_path,
        )
        written_path = logger.write_html_report()
        self.assertEqual(written_path, logger.html_path)
        self.assertTrue(logger.html_path.exists())
        disk_html = logger.html_path.read_text(encoding="utf-8")
        self.assertEqual(disk_html, rendered)

        # Must contain full turn details: user input, system/user/tool messages, tool calls & results, latency, tokens.
        self.assertIn("SYS_POLICY_MARKER", disk_html)
        self.assertIn("TOOL_OUT:", disk_html)
        self.assertIn("echo_tool", disk_html)
        self.assertIn("FINAL_HTML_REPLY_OK", disk_html)
        self.assertIn("123", disk_html)
        self.assertIn("45", disk_html)
        self.assertIn("87", disk_html)
        self.assertIn("14", disk_html)

        # Anti-XSS: raw script tag must be escaped.
        self.assertNotIn(xss_payload, disk_html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", disk_html)

        # Strictly offline single-file HTML (no external CDN / remote script).
        lower_html = disk_html.lower()
        self.assertNotIn("https://cdn", lower_html)
        self.assertNotIn("http://cdn", lower_html)
        self.assertNotIn("<script src=", lower_html)


class RunTurnTraceCallbackTests(TestCase):
    """Contract 2: run_turn emits ordered full-chain trace events via on_trace_event."""

    def test_multi_step_tool_turn_emits_ordered_llm_and_tool_trace_events(self) -> None:
        registry = ToolRegistry((_EchoTool(),))
        replies = iter((
            ModelReply(
                content="Calling echo_tool",
                calls=(ToolCall("call-1", "echo_tool", '{"text": "world"}'),),
                usage=RequestUsage("test-model", 100, 25, 0, 128, 0.001),
            ),
            ModelReply(
                content="Done: echo:world",
                calls=(),
                usage=RequestUsage("test-model", 140, 18, 20, 128, 0.0015),
            ),
        ))
        traced: list[tuple[str, dict]] = []
        turn = TurnRecord(messages=[{"role": "user", "content": "Say hello to world"}])

        driver = run_turn(
            [],
            turn,
            lambda messages, tools, timeout: next(replies),
            registry,
            TurnLimits(),
            on_trace_event=lambda event, data: traced.append((event, data)),
        )
        with self.assertRaises(StopIteration) as done:
            next(driver)
        self.assertEqual(done.exception.value, "Done: echo:world")

        names = [name for name, _ in traced]
        self.assertEqual(
            names,
            ["llm_request", "llm_response", "tool_start", "tool_result", "llm_request", "llm_response"],
        )

        req1, resp1, t_start, t_res, req2, resp2 = [payload for _, payload in traced]

        # First LLM request includes full messages and offered tools.
        self.assertIsInstance(req1.get("messages"), list)
        self.assertTrue(any(m.get("content") == "Say hello to world" for m in req1["messages"]))
        self.assertIn("echo_tool", req1.get("tools", []))

        # First LLM response includes content, tool_calls, usage, latency_ms.
        self.assertEqual(resp1.get("content"), "Calling echo_tool")
        self.assertEqual(len(resp1.get("tool_calls", [])), 1)
        self.assertEqual(resp1["tool_calls"][0]["call_id"], "call-1")
        self.assertEqual(resp1["tool_calls"][0]["name"], "echo_tool")
        self.assertEqual(resp1.get("usage", {}).get("model"), "test-model")
        self.assertEqual(resp1.get("usage", {}).get("input_tokens"), 100)
        self.assertIsInstance(resp1.get("latency_ms"), (int, float))
        self.assertGreaterEqual(resp1["latency_ms"], 0)

        # Tool start & result.
        self.assertEqual(t_start.get("call_id"), "call-1")
        self.assertEqual(t_start.get("name"), "echo_tool")
        self.assertEqual(t_start.get("arguments"), {"text": "world"})

        self.assertEqual(t_res.get("call_id"), "call-1")
        self.assertEqual(t_res.get("name"), "echo_tool")
        self.assertTrue(t_res.get("ok"))
        self.assertIsNone(t_res.get("error_code"))
        self.assertIn("echo:world", str(t_res.get("output", "")))
        self.assertIsInstance(t_res.get("latency_ms"), (int, float))
        self.assertGreaterEqual(t_res["latency_ms"], 0)

        # Second LLM request carries tool result back to the model.
        self.assertTrue(any(m.get("role") == "tool" and "echo:world" in str(m.get("content")) for m in req2["messages"]))
        self.assertEqual(resp2.get("content"), "Done: echo:world")
        self.assertEqual(resp2.get("tool_calls"), [])

    def test_model_request_error_emits_llm_error_and_retry_hitl_pause(self) -> None:
        calls = 0

        def flaky_complete(messages, tools, timeout):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ModelRequestError("upstream 503 unavailable")
            return ModelReply("Recovered reply")

        traced: list[tuple[str, dict]] = []
        turn = TurnRecord(messages=[{"role": "user", "content": "retry me"}])
        driver = run_turn(
            [],
            turn,
            flaky_complete,
            None,
            TurnLimits(),
            on_trace_event=lambda event, data: traced.append((event, data)),
        )

        pause = next(driver)
        self.assertIsInstance(pause, RetryRequest)

        events_so_far = [name for name, _ in traced]
        self.assertIn("llm_error", events_so_far)
        self.assertIn("hitl_pause", events_so_far)

        err_payload = next(data for name, data in traced if name == "llm_error")
        self.assertIn("503", str(err_payload))

        pause_payload = next(data for name, data in traced if name == "hitl_pause")
        self.assertEqual(pause_payload.get("kind"), "retry")

        with self.assertRaises(StopIteration) as done:
            driver.send(None)
        self.assertEqual(done.exception.value, "Recovered reply")

    def test_approval_pause_emits_hitl_pause_with_approval_kind(self) -> None:
        registry = ToolRegistry((_ApprovalWriteTool(),))
        replies = iter((
            ModelReply(None, (ToolCall("ap-1", "guarded_action", '{"target": "demo.txt"}'),)),
            ModelReply("Approved and applied."),
        ))
        traced: list[tuple[str, dict]] = []
        turn = TurnRecord(messages=[{"role": "user", "content": "apply guarded"}])

        driver = run_turn(
            [],
            turn,
            lambda messages, tools, timeout: next(replies),
            registry,
            TurnLimits(),
            approval_policy=lambda: "ask",
            on_trace_event=lambda event, data: traced.append((event, data)),
        )

        pause = next(driver)
        self.assertIsInstance(pause, ApprovalRequest)
        pause_events = [data for name, data in traced if name == "hitl_pause"]
        self.assertEqual(len(pause_events), 1)
        self.assertEqual(pause_events[0].get("kind"), "approval")

        with self.assertRaises(StopIteration) as done:
            driver.send(True)
        self.assertEqual(done.exception.value, "Approved and applied.")


class ChatSessionTracePersistenceTests(TestCase):
    """Contract 3: ChatSession automatically persists full turn trace JSONL to trace_path."""

    def test_chat_session_persists_full_turn_and_tool_chain_to_trace_path(self) -> None:
        from src.adapters.storage.trace_log import SessionTraceLogger

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            history_path = root / "state" / "session.json"
            trace_dir = root / "traces"
            registry = ToolRegistry((_EchoTool(),))
            replies = iter((
                ModelReply(
                    content=None,
                    calls=(ToolCall("c-100", "echo_tool", '{"text": "trace-check"}'),),
                    usage=RequestUsage("gpt-test", 50, 12, 0, 64, 0.0005),
                ),
                ModelReply(
                    content="All traced cleanly.",
                    calls=(),
                    usage=RequestUsage("gpt-test", 80, 10, 0, 64, 0.0008),
                ),
            ))

            session = ChatSession(
                lambda messages, tools, timeout: next(replies),
                registry,
                history_path=history_path,
                trace_dir=trace_dir,
            )

            reply = session.send("Please echo trace-check")
            self.assertEqual(reply, "All traced cleanly.")

            self.assertIsNotNone(session.trace_path)
            self.assertTrue(session.trace_path.exists())
            self.assertEqual(session.trace_path.parent, trace_dir)
            self.assertRegex(
                session.trace_path.name,
                r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_[0-9a-fA-F]{6,32}\.jsonl$",
            )
            self.assertIn(session.session_id[:8], session.trace_path.name)

            events = SessionTraceLogger(session.trace_path, session_id=session.session_id).read_events()
            event_names = [e["event"] for e in events]
            self.assertEqual(
                event_names,
                [
                    "turn_start",
                    "llm_request",
                    "llm_response",
                    "tool_start",
                    "tool_result",
                    "llm_request",
                    "llm_response",
                    "turn_end",
                ],
            )

            # Inspect persisted messages and model responses.
            self.assertEqual(events[0].get("user_input"), "Please echo trace-check")
            self.assertTrue(any(m.get("content") == "Please echo trace-check" for m in events[1]["messages"]))
            self.assertEqual(events[2]["tool_calls"][0]["name"], "echo_tool")
            self.assertEqual(events[3]["arguments"], {"text": "trace-check"})
            self.assertIn("echo:trace-check", str(events[4]["output"]))
            self.assertTrue(any(m.get("role") == "tool" and "echo:trace-check" in str(m.get("content")) for m in events[5]["messages"]))
            self.assertEqual(events[6]["content"], "All traced cleanly.")
            self.assertEqual(events[7].get("reply"), "All traced cleanly.")

    def test_chat_session_isolates_trace_under_history_dir_with_timestamp_name_and_auto_html(self) -> None:
        with TemporaryDirectory() as temporary:
            tmp_dir = Path(temporary) / "isolated_proj"
            history_path = tmp_dir / "session.json"
            registry = ToolRegistry((_EchoTool(),))
            xss_text = "<script>alert(1)</script>"
            replies = iter((
                ModelReply(
                    content="Invoking echo",
                    calls=(ToolCall("c-iso", "echo_tool", json.dumps({"text": xss_text})),),
                    usage=RequestUsage("iso-model", 111, 22, 0, 64, 0.0004),
                ),
                ModelReply(
                    content="ISOLATED_HTML_DONE",
                    calls=(),
                    usage=RequestUsage("iso-model", 160, 19, 0, 64, 0.0006),
                ),
            ))

            # Do NOT pass trace_dir: must automatically isolate under tmp_dir / "traces".
            session = ChatSession(
                lambda messages, tools, timeout: next(replies),
                registry,
                history_path=history_path,
            )

            self.assertIsNotNone(session.trace_path)
            self.assertEqual(session.trace_path.parent, tmp_dir / "traces")
            self.assertRegex(
                session.trace_path.name,
                r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_[0-9a-fA-F]{6,32}\.jsonl$",
            )
            self.assertEqual(session.trace_html_path, session.trace_path.with_suffix(".html"))

            reply = session.send(f"Echo {xss_text}")
            self.assertEqual(reply, "ISOLATED_HTML_DONE")

            # Auto-generated single-file HTML report must exist and be XSS-safe & offline.
            self.assertTrue(session.trace_path.exists())
            self.assertIsNotNone(session.trace_html_path)
            self.assertTrue(session.trace_html_path.exists())
            html = session.trace_html_path.read_text(encoding="utf-8")
            self.assertIn("echo_tool", html)
            self.assertIn("ISOLATED_HTML_DONE", html)
            self.assertIn("111", html)
            self.assertIn("22", html)
            self.assertNotIn(xss_text, html)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
            self.assertNotIn("https://cdn", html.lower())
            self.assertNotIn("<script src=", html.lower())


class TerminalTraceBannerAndSlashCommandsTests(TestCase):
    """Contract 4: Startup banner displays Trace HTML visualization path and /trace is not a built-in slash command."""

    def test_slash_commands_does_not_register_trace_command(self) -> None:
        registered = {cmd for cmd, _desc in SLASH_COMMANDS}
        self.assertNotIn("/trace", registered)

    def test_terminal_startup_banner_prints_trace_html_path(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            session = ChatSession(
                lambda messages, tools, timeout: ModelReply("ok"),
                history_path=root / "session.json",
            )
            self.assertIsNotNone(session.trace_html_path)

            fake_input = MagicMock()
            fake_input.read.side_effect = EOFError
            out_buf = io.StringIO()
            out_buf.isatty = lambda: True  # type: ignore[method-assign]
            err_buf = io.StringIO()
            with (
                patch.dict(os.environ, {"NO_COLOR": "1", "COLUMNS": "300"}),
                patch.object(sys.stdin, "isatty", return_value=True),
                patch("src.client.terminal_chat.TerminalInput", return_value=fake_input),
                redirect_stdout(out_buf),
                redirect_stderr(err_buf),
            ):
                run_terminal_chat(
                    session,
                    active_model="fixture",
                    models={"fixture": "Fixture model"},
                    select_model=lambda alias: None,
                )

            banner = out_buf.getvalue()
            compact_banner = re.sub(r"\s+", "", banner)
            self.assertIn("Trace", banner)
            self.assertIn(str(session.trace_html_path), compact_banner)
            self.assertIn(".html", banner)
