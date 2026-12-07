"""TDD contract tests for FastEmbed circuit-breaking, native streaming, and built-in web tools."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import urllib.error

from src.adapters.models.litellm_model import create_memory_embedder, create_model, load_model_config
from src.client.terminal_chat import run_terminal_chat
from src.harness.agent_loop.run_turn import ModelReply, RequestUsage, TurnLimits, TurnRecord, run_turn
from src.harness.tools.base import ToolCall, ToolFailure
from src.harness.tools.builtins import create_builtin_registry
from src.runtime.session.chat_session import ChatSession

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class _FakeHTTPResponse:
    """Minimal urllib response context manager for outer HTTP I/O mocking."""

    def __init__(self, body: bytes, *, status: int = 200, content_type: str = "text/html; charset=utf-8") -> None:
        self._body = body
        self.status = status
        self.headers = {"Content-Type": content_type}
        self._pos = 0

    def read(self, amt: int | None = None) -> bytes:
        if amt is None:
            chunk = self._body[self._pos :]
            self._pos = len(self._body)
            return chunk
        chunk = self._body[self._pos : self._pos + amt]
        self._pos += len(chunk)
        return chunk

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class FastEmbedCircuitBreakerTests(TestCase):
    """Tests for FastEmbed first-failure circuit breaker and zero-blocking defaults."""

    def test_fastembed_init_failure_trips_circuit_and_returns_none_without_retry(self) -> None:
        init_calls: list[dict] = []

        class FailingTextEmbedding:
            def __init__(self, **kwargs) -> None:
                init_calls.append(kwargs)
                raise RuntimeError("SSL: CERTIFICATE_VERIFY_FAILED contacting huggingface.co")

        fake_fastembed = ModuleType("fastembed")
        fake_fastembed.TextEmbedding = FailingTextEmbedding  # type: ignore[attr-defined]

        embedder = create_memory_embedder({"memory_embeddings": {"model": "BAAI/bge-small-zh-v1.5"}})
        self.assertIsNotNone(embedder)

        with patch.dict(sys.modules, {"fastembed": fake_fastembed}):
            for _ in range(3):
                self.assertIsNone(embedder("query"))
                self.assertEqual(embedder.embed_many(["a", "b"]), [None, None])

        self.assertEqual(
            len(init_calls),
            1,
            msg=f"Expected TextEmbedding to be attempted once and tripped, got {len(init_calls)} calls",
        )

    def test_default_models_json_does_not_block_on_missing_local_cache(self) -> None:
        config = load_model_config(PROJECT_ROOT / "models.json")
        self.assertIn("memory_embeddings", config)
        settings = config["memory_embeddings"]
        if settings is False:
            self.assertIsNone(create_memory_embedder(config))
        else:
            self.assertIsInstance(settings, dict)
            self.assertTrue(
                settings.get("local_files_only") is True,
                msg="models.json memory_embeddings must be false or enable local_files_only=true to avoid network blocking",
            )


class NativeStreamingTests(TestCase):
    """Tests for stream=True + on_text_delta propagation across model, loop, session, and terminal."""

    def _model_config(self) -> dict:
        return {
            "models": {
                "demo": {
                    "model": "openai/gpt-4.1-mini",
                    "api_key_env": "TEST_STREAM_API_KEY",
                }
            }
        }

    def test_create_model_streams_text_deltas_and_preserves_usage(self) -> None:
        captured_kwargs: dict = {}

        def fake_completion(**kwargs):
            captured_kwargs.update(kwargs)
            return iter(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(content="你好", tool_calls=None),
                                finish_reason=None,
                            )
                        ],
                        usage=None,
                    ),
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(content="，世界", tool_calls=None),
                                finish_reason=None,
                            )
                        ],
                        usage=None,
                    ),
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(content="！", tool_calls=None),
                                finish_reason="stop",
                            )
                        ],
                        usage=None,
                    ),
                    SimpleNamespace(
                        choices=[],
                        usage=SimpleNamespace(
                            prompt_tokens=12,
                            completion_tokens=5,
                            prompt_tokens_details=SimpleNamespace(cached_tokens=3),
                        ),
                        _hidden_params={"response_cost": 0.0012},
                    ),
                ]
            )

        deltas: list[str] = []
        with patch.dict(os.environ, {"TEST_STREAM_API_KEY": "sk-test"}), patch(
            "litellm.completion", side_effect=fake_completion
        ):
            complete = create_model(self._model_config(), "demo")
            reply = complete([{"role": "user", "content": "hi"}], (), 30.0, on_text_delta=deltas.append)

        self.assertTrue(captured_kwargs.get("stream"), msg=f"Expected stream=True, got {captured_kwargs}")
        self.assertEqual(deltas, ["你好", "，世界", "！"])
        self.assertEqual(reply.content, "你好，世界！")
        self.assertEqual(reply.calls, ())
        self.assertIsNotNone(reply.usage)
        assert reply.usage is not None
        self.assertEqual(reply.usage.input_tokens, 12)
        self.assertEqual(reply.usage.output_tokens, 5)
        self.assertEqual(reply.usage.cached_input_tokens, 3)
        self.assertAlmostEqual(reply.usage.cost_usd, 0.0012)

    def test_create_model_streams_fragmented_tool_calls(self) -> None:
        def fake_completion(**kwargs):
            return iter(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    content=None,
                                    tool_calls=[
                                        SimpleNamespace(
                                            index=0,
                                            id="call_1",
                                            type="function",
                                            function=SimpleNamespace(name="read", arguments='{"path":'),
                                        )
                                    ],
                                ),
                                finish_reason=None,
                            )
                        ],
                        usage=None,
                    ),
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    content=None,
                                    tool_calls=[
                                        SimpleNamespace(
                                            index=0,
                                            id=None,
                                            type=None,
                                            function=SimpleNamespace(name=None, arguments='"a.py"}'),
                                        ),
                                        SimpleNamespace(
                                            index=1,
                                            id="call_2",
                                            type="function",
                                            function=SimpleNamespace(name="web_search", arguments='{"query":'),
                                        ),
                                    ],
                                ),
                                finish_reason=None,
                            )
                        ],
                        usage=None,
                    ),
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    content=None,
                                    tool_calls=[
                                        SimpleNamespace(
                                            index=1,
                                            id=None,
                                            type=None,
                                            function=SimpleNamespace(name=None, arguments='"minicc"}'),
                                        )
                                    ],
                                ),
                                finish_reason="tool_calls",
                            )
                        ],
                        usage=SimpleNamespace(prompt_tokens=20, completion_tokens=8),
                    ),
                ]
            )

        deltas: list[str] = []
        with patch.dict(os.environ, {"TEST_STREAM_API_KEY": "sk-test"}), patch(
            "litellm.completion", side_effect=fake_completion
        ):
            complete = create_model(self._model_config(), "demo")
            reply = complete([{"role": "user", "content": "check"}], (), 30.0, on_text_delta=deltas.append)

        self.assertEqual(deltas, [])
        self.assertEqual(
            reply.calls,
            (
                ToolCall("call_1", "read", '{"path":"a.py"}'),
                ToolCall("call_2", "web_search", '{"query":"minicc"}'),
            ),
        )

    def test_create_model_non_streaming_compatible_without_callback(self) -> None:
        captured_kwargs: dict = {}

        def fake_completion(**kwargs):
            captured_kwargs.update(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(role="assistant", content="同步回复", tool_calls=None),
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=5, completion_tokens=3),
            )

        with patch.dict(os.environ, {"TEST_STREAM_API_KEY": "sk-test"}), patch(
            "litellm.completion", side_effect=fake_completion
        ):
            complete = create_model(self._model_config(), "demo")
            reply = complete([{"role": "user", "content": "hi"}], (), 30.0)

        self.assertIs(captured_kwargs.get("stream"), False)
        self.assertEqual(reply.content, "同步回复")

    def test_chat_session_and_run_turn_forward_on_text_delta_and_keep_3arg_compat(self) -> None:
        deltas: list[str] = []

        def streaming_complete(messages, tools, timeout, *, on_text_delta=None):
            if on_text_delta is not None:
                on_text_delta("流式")
                on_text_delta("内容")
            return ModelReply(
                "流式内容",
                (),
                RequestUsage("demo", 10, 4, None, 0),
            )

        session = ChatSession(streaming_complete, on_text_delta=deltas.append)
        reply = session.send("测试流式透传")
        self.assertEqual(reply, "流式内容")
        self.assertEqual(deltas, ["流式", "内容"])

        # Direct run_turn call with on_text_delta
        turn_deltas: list[str] = []
        turn = TurnRecord(messages=[{"role": "user", "content": "direct"}])
        driver = run_turn([], turn, streaming_complete, None, TurnLimits(), on_text_delta=turn_deltas.append)
        with self.assertRaises(StopIteration) as done:
            next(driver)
        self.assertEqual(done.exception.value, "流式内容")
        self.assertEqual(turn_deltas, ["流式", "内容"])

        # Backward compatibility with legacy 3-positional-arg complete stubs
        def legacy_3arg_complete(messages, tools, timeout):
            return ModelReply("旧桩回复", (), RequestUsage("legacy", 3, 2, None, 0))

        legacy_deltas: list[str] = []
        legacy_session = ChatSession(legacy_3arg_complete, on_text_delta=legacy_deltas.append)
        self.assertEqual(legacy_session.send("兼容测试"), "旧桩回复")
        self.assertEqual(legacy_deltas, [])

    def test_terminal_chat_streaming_does_not_duplicate_output(self) -> None:
        streamed_during_call: list[str] = []
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()

        def streaming_complete(messages, tools, timeout, *, on_text_delta=None):
            self.assertIsNotNone(
                on_text_delta,
                msg="terminal_chat must register an on_text_delta callback on ChatSession for streaming",
            )
            on_text_delta("第一段")
            streamed_during_call.append(stdout_buf.getvalue())
            on_text_delta("第二段")
            return ModelReply("第一段第二段", (), RequestUsage("demo", 8, 6, None, 0))

        session = ChatSession(streaming_complete)
        inputs = iter(["你好"])

        def fake_input(prompt: str = "") -> str:
            try:
                return next(inputs)
            except StopIteration:
                raise EOFError

        with patch("builtins.input", side_effect=fake_input), patch.object(
            sys, "stdout", stdout_buf
        ), patch.object(sys, "stderr", stderr_buf), patch.object(
            sys.stdin, "isatty", return_value=False
        ):
            run_terminal_chat(
                session,
                active_model="demo",
                models={"demo": "Demo Model"},
                select_model=lambda _alias: None,
            )

        self.assertTrue(
            streamed_during_call and "第一段" in streamed_during_call[0],
            msg=f"Expected first delta to flush to stdout before model return, got {streamed_during_call!r}",
        )
        rendered = stdout_buf.getvalue()
        self.assertIn("第一段第二段", rendered)
        self.assertEqual(
            rendered.count("第一段第二段"),
            1,
            msg=f"Streamed text was printed more than once:\n{rendered!r}",
        )


class WebToolsTests(TestCase):
    """Tests for built-in read-only web_search and web_fetch tools and SSRF protection."""

    def test_builtin_registry_registers_web_tools_readonly_no_approval_in_all_modes(self) -> None:
        with TemporaryDirectory() as tmp:
            registry = create_builtin_registry(Path(tmp))
            for mode in ("normal", "plan", "goal"):
                names = {tool.name for tool in registry.all(mode=mode)}
                self.assertIn("web_search", names, msg=f"web_search missing in mode={mode}")
                self.assertIn("web_fetch", names, msg=f"web_fetch missing in mode={mode}")

            for tool_name in ("web_search", "web_fetch"):
                tool = registry.get(tool_name)
                self.assertIsNotNone(tool)
                assert tool is not None
                self.assertTrue(tool.read_only, msg=f"{tool_name} must be read_only=True")
                self.assertFalse(tool.requires_approval, msg=f"{tool_name} must be requires_approval=False")
                self.assertTrue(tool.idempotent, msg=f"{tool_name} must be idempotent=True")

    def test_web_search_default_bing_rss_xml_parsing(self) -> None:
        from src.harness.tools.builtins.web import WebSearchTool

        rss_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            "<rss version=\"2.0\"><channel>"
            "<item>"
            "<title>MiniCC Agent Harness</title>"
            "<link>https://example.com/minicc</link>"
            "<description>Lightweight agent harness with SDD and TDD.</description>"
            "</item>"
            "<item>"
            "<title>Python Docs</title>"
            "<link>https://docs.python.org/3/</link>"
            "<description>Official Python documentation.</description>"
            "</item>"
            "</channel></rss>"
        ).encode("utf-8")

        captured_urls: list[str] = []

        def fake_urlopen(req, timeout=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            captured_urls.append(url)
            return _FakeHTTPResponse(rss_xml, content_type="application/rss+xml; charset=utf-8")

        clean_env = {k: v for k, v in os.environ.items() if k not in {"TAVILY_API_KEY", "BOCHA_API_KEY", "BRAVE_API_KEY"}}
        with patch.dict(os.environ, clean_env, clear=True), patch("urllib.request.urlopen", side_effect=fake_urlopen):
            tool = WebSearchTool()
            output = tool.execute({"query": "MiniCC harness", "max_results": 5}, lambda: None)

        self.assertTrue(captured_urls)
        self.assertIn("MiniCC Agent Harness", output)
        self.assertIn("https://example.com/minicc", output)
        self.assertIn("Lightweight agent harness with SDD and TDD.", output)
        self.assertIn("Python Docs", output)
        self.assertIn("https://docs.python.org/3/", output)

    def test_web_search_tavily_api_key_json_parsing(self) -> None:
        from src.harness.tools.builtins.web import WebSearchTool

        tavily_payload = json.dumps(
            {
                "results": [
                    {
                        "title": "Tavily Result One",
                        "url": "https://tavily.example.com/one",
                        "content": "Summary from Tavily search API.",
                    }
                ]
            }
        ).encode("utf-8")

        captured_urls: list[str] = []

        def fake_urlopen(req, timeout=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            captured_urls.append(url)
            return _FakeHTTPResponse(tavily_payload, content_type="application/json")

        with patch.dict(os.environ, {"TAVILY_API_KEY": "tvly-test-key"}), patch(
            "urllib.request.urlopen", side_effect=fake_urlopen
        ):
            tool = WebSearchTool()
            output = tool.execute({"query": "python streaming"}, lambda: None)

        self.assertTrue(any("tavily" in u.lower() for u in captured_urls), msg=f"Expected Tavily URL, got {captured_urls}")
        self.assertIn("Tavily Result One", output)
        self.assertIn("https://tavily.example.com/one", output)
        self.assertIn("Summary from Tavily search API.", output)

    def test_web_search_network_error_is_retryable_and_empty_query_fails(self) -> None:
        from src.harness.tools.builtins.web import WebSearchTool

        tool = WebSearchTool()
        with self.assertRaises(ToolFailure) as empty_ctx:
            tool.execute({"query": "   "}, lambda: None)
        self.assertFalse(empty_ctx.exception.retryable)

        def fail_network(req, timeout=None):
            raise urllib.error.URLError("temporary DNS failure")

        clean_env = {k: v for k, v in os.environ.items() if k not in {"TAVILY_API_KEY", "BOCHA_API_KEY", "BRAVE_API_KEY"}}
        with patch.dict(os.environ, clean_env, clear=True), patch("urllib.request.urlopen", side_effect=fail_network):
            with self.assertRaises(ToolFailure) as net_ctx:
                tool.execute({"query": "retry test"}, lambda: None)
        self.assertTrue(net_ctx.exception.retryable)

    def test_web_fetch_strips_script_style_and_respects_max_chars(self) -> None:
        from src.harness.tools.builtins.web import WebFetchTool

        html = (
            "<html><head>"
            "<style>body { color: red; display: none; }</style>"
            "<script>window.alert('xss-secret');</script>"
            "</head><body>"
            "<main><h1>文章标题</h1><p>这是一段干净的正文内容，用于验证去标签和裁剪能力。</p></main>"
            "</body></html>"
        ).encode("utf-8")

        fake_addrinfo = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        with patch("socket.getaddrinfo", return_value=fake_addrinfo), patch(
            "urllib.request.urlopen", return_value=_FakeHTTPResponse(html)
        ):
            tool = WebFetchTool()
            full_text = tool.execute({"url": "https://example.com/article"}, lambda: None)
            self.assertIn("文章标题", full_text)
            self.assertIn("这是一段干净的正文内容", full_text)
            self.assertNotIn("xss-secret", full_text)
            self.assertNotIn("color: red", full_text)

            short_text = tool.execute({"url": "https://example.com/article", "max_chars": 20}, lambda: None)
            self.assertLess(len(short_text), len(full_text))

    def test_web_fetch_blocks_ssrf_and_invalid_schemes_without_network_call(self) -> None:
        from src.harness.tools.builtins.web import WebFetchTool

        blocked_urls = [
            "http://127.0.0.1:8080/secret",
            "http://localhost/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/",
            "file:///etc/passwd",
        ]
        tool = WebFetchTool()
        network_calls: list[object] = []

        def forbid_urlopen(*args, **kwargs):
            network_calls.append((args, kwargs))
            raise AssertionError("SSRF URL must never trigger a network request")

        with patch("urllib.request.urlopen", side_effect=forbid_urlopen):
            for url in blocked_urls:
                with self.subTest(url=url):
                    with self.assertRaises(ToolFailure) as ctx:
                        tool.execute({"url": url}, lambda: None)
                    self.assertIn(ctx.exception.code, {"SSRF_BLOCKED", "INVALID_URL"})

        self.assertEqual(network_calls, [])
