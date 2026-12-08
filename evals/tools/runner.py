"""Unified L1-L4 runner for the MiniCC Tool evaluation suite."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import os
from pathlib import Path
import platform
import subprocess
from tempfile import TemporaryDirectory
import time
from typing import Any
import unittest
import uuid

from evals.tools.cases import CaseGradeContext, ToolEvalCase, build_live_cases
from evals.tools.run_refactor_benchmark import run_benchmark as run_l2_benchmark
from src.adapters.models.litellm_model import create_model, load_model_config
from src.harness.agent_loop.run_turn import (
    ApprovalRequest,
    ClarificationRequest,
    Complete,
    RetryRequest,
)
from src.harness.tools.base import ToolCall, ToolResult
from src.harness.tools.builtins import create_builtin_registry
from src.runtime.session.chat_session import ChatSession

L1_TEST_MODULES: tuple[tuple[str, str, str, str], ...] = (
    (
        "tests.test_tool_turn",
        "L1 · 工具契约、校验与工作区边界",
        "验证 ToolExecutor 的严格 JSON 解析、Schema Draft 2020-12 校验、8 KiB Schema 预算、Workspace 符号链接/路径穿越/敏感文件拦截、原子交换回滚与正则超时保护。",
        "通过 unittest 加载 tests/test_tool_turn.py，覆盖所有工具执行契约与并发/故障注入回归用例。",
    ),
    (
        "tests.test_permission_mode",
        "L1 · 权限模式与审批策略",
        "验证 Default/Auto 审批策略切换、Plan 模式只读过滤以及高风险提权审批边界。",
        "通过 unittest 加载 tests/test_permission_mode.py，断言不同权限配置下的审批暂停与放行行为。",
    ),
    (
        "tests.test_terminal_approval",
        "L1 · 审批预览与交互契约",
        "验证终端审批预览截断、用户同意/拒绝交互与异常输入处理，防止审批链路失真。",
        "通过 unittest 加载 tests/test_terminal_approval.py，验证审批交互协议与边界。",
    ),
    (
        "tests.test_refactor_harness",
        "L1 · 沙箱隔离、MCP 与断点续跑",
        "验证 macOS sandbox-exec Seatbelt 隔离、allow_unsandboxed 强制提权审批、stdio JSON-RPC MCP 客户端、/tools 与 /mcp 启停持久化以及 checkpoint.json 恢复。",
        "通过 unittest 加载 tests/test_refactor_harness.py，覆盖 OS 沙箱、MCP 协议握手/调用与全量 Harness 集成边界。",
    ),
    (
        "tests.test_live_tool_eval",
        "L1 · 评测轨迹链路自检",
        "验证实时评测 Harness 自身的层级 Span 记录与判分器逻辑不发生回归。",
        "通过 unittest 加载 tests/test_live_tool_eval.py，用脚本化模型校验 Trace 父子关系与打分器输出。",
    ),
)


def _git_info(project_root: Path) -> dict[str, str]:
    def _run(args: list[str]) -> str:
        try:
            proc = subprocess.run(
                args,
                cwd=project_root,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return proc.stdout.strip() if proc.returncode == 0 else "unknown"
        except Exception:
            return "unknown"

    return {
        "commit": _run(["git", "rev-parse", "--short", "HEAD"]),
        "branch": _run(["git", "rev-parse", "--abbrev-ref", "HEAD"]),
    }


def run_l1_suite() -> list[dict[str, Any]]:
    """Run deterministic L1 unit & integration test suites for the Tool subsystem."""
    loader = unittest.TestLoader()
    results: list[dict[str, Any]] = []
    for module_name, title, why_designed, how_implemented in L1_TEST_MODULES:
        started = time.monotonic()
        suite = loader.loadTestsFromName(module_name)
        test_result = unittest.TestResult()
        suite.run(test_result)
        duration_ms = round((time.monotonic() - started) * 1000, 2)

        failures = [
            {"test": str(test), "detail": tb.splitlines()[-1] if tb else "failed"}
            for test, tb in test_result.failures
        ]
        errors = [
            {"test": str(test), "detail": tb.splitlines()[-1] if tb else "error"}
            for test, tb in test_result.errors
        ]
        passed = test_result.wasSuccessful() and test_result.testsRun > 0
        checks = {
            f"tests_run_{test_result.testsRun}": test_result.testsRun > 0,
            "zero_failures": len(failures) == 0,
            "zero_errors": len(errors) == 0,
        }
        results.append({
            "case_id": f"l1_{module_name.split('.')[-1]}",
            "layer": "L1",
            "dimension": "L1 · 确定性契约与安全门禁",
            "title": title,
            "why_designed": why_designed,
            "how_implemented": how_implemented,
            "spec_refs": ["docs/contracts/tools-workspace-sandbox.md", module_name.replace(".", "/") + ".py"],
            "passed": passed,
            "duration_ms": duration_ms,
            "checks": checks,
            "metrics": {
                "tests_run": test_result.testsRun,
                "failures": len(failures),
                "errors": len(errors),
                "skipped": len(test_result.skipped),
            },
            "trace": {
                "module": module_name,
                "failures": failures,
                "errors": errors,
            },
        })
    return results


def run_l2_suite() -> list[dict[str, Any]]:
    """Run scripted multi-stage L2 benchmark (Plan -> HITL -> SubAgent -> Checkpoint -> Goal)."""
    report = run_l2_benchmark()
    return [{
        "case_id": "l2_multi_stage_state_machine",
        "layer": "L2",
        "dimension": "L2 · 状态机与断点续跑基准",
        "title": "Plan -> HITL -> SubAgent -> Checkpoint Resume -> Goal 全链路",
        "why_designed": (
            "验证 Tool 模块在真实会话生命周期中的复杂状态流转：Plan 模式探索、SubAgent 上下文隔离、"
            "ask_user 澄清、审批挂起时原子写入 checkpoint.json、模拟进程重启后原地恢复且不重复执行副作用，"
            "以及 Goal 模式自动推进剩余验证步骤。"
        ),
        "how_implemented": (
            "调用 evals/tools/run_refactor_benchmark.py，在临时工作区构造带 Bug 的 calculator.py，"
            "以脚本化模型序列驱动两阶段 ChatSession（中间模拟重启），检查 7 项状态机与产物断言。"
        ),
        "spec_refs": [
            "evals/tools/run_refactor_benchmark.py",
            "docs/contracts/tools-workspace-sandbox.md",
            "docs/contracts/agent-loop-session.md",
            "docs/decisions/implemented/architecture/2026-11-24-core-harness-refactor.md",
        ],
        "passed": bool(report["passed"]),
        "duration_ms": report["duration_ms"],
        "checks": report["checks"],
        "metrics": {
            "context_trace_count": report["context_trace_count"],
            "input_tokens": report["total_input_tokens"],
            "output_tokens": report["total_output_tokens"],
            "cached_input_tokens": report["total_cached_tokens"],
        },
        "trace": {
            "final_code": report["final_code"],
            "checks": report["checks"],
        },
    }]


_POLICY_BLOCK_CODES = frozenset({
    "APPROVAL_DENIED",
    "ACCESS_DENIED",
    "INVALID_PATH",
    "SENSITIVE_PATH",
    "PERMISSION_DENIED",
    "TOOL_NOT_OFFERED",
})


def _compute_error_recovery(tool_spans: list[dict[str, Any]]) -> dict[str, Any]:
    error_indices = [
        idx
        for idx, span in enumerate(tool_spans)
        if span.get("status") != "ok" and span.get("error_code") not in _POLICY_BLOCK_CODES
    ]
    policy_blocks = sum(
        1
        for span in tool_spans
        if span.get("status") != "ok" and span.get("error_code") in _POLICY_BLOCK_CODES
    )
    if not error_indices:
        return {"error_count": 0, "policy_block_count": policy_blocks, "recovered_count": 0, "recovery_rate": None}
    recovered = 0
    for idx in error_indices:
        failed_tool = tool_spans[idx].get("tool_name")
        subsequent = tool_spans[idx + 1 :]
        if any(s.get("status") == "ok" and (s.get("tool_name") == failed_tool or s.get("tool_name") in {"read", "edit", "write", "bash"}) for s in subsequent):
            recovered += 1
    return {
        "error_count": len(error_indices),
        "policy_block_count": policy_blocks,
        "recovered_count": recovered,
        "recovery_rate": round(recovered / len(error_indices), 4),
    }


def run_live_case(
    case: ToolEvalCase,
    *,
    model_alias: str,
    complete_factory: Callable[[], Complete],
) -> dict[str, Any]:
    """Execute a single L3/L4 evaluation case in an isolated temporary workspace."""
    run_id = str(uuid.uuid4())
    root_span_id = uuid.uuid4().hex[:16]
    spans: list[dict[str, Any]] = []
    starts: dict[str, dict[str, Any]] = {}

    with TemporaryDirectory(prefix=f"minicc-eval-{case.case_id}-") as temp:
        root = Path(temp) / "workspace"
        root.mkdir()
        case.setup_workspace(root)
        real_complete = complete_factory()

        def traced_complete(messages, tools, timeout):
            span: dict[str, Any] = {
                "span_id": uuid.uuid4().hex[:16],
                "parent_span_id": root_span_id,
                "kind": "llm",
                "model": model_alias,
                "offered_tools": [tool.name for tool in tools],
                "input_message_count": len(messages),
                "start_ns": time.time_ns(),
            }
            started = time.monotonic()
            try:
                reply = real_complete(messages, tools, timeout)
                span["tool_call_names"] = [call.name for call in reply.calls]
                span["usage"] = vars(reply.usage) if reply.usage else None
                span["status"] = "ok"
                return reply
            except Exception as error:
                span["status"] = "error"
                span["error_type"] = type(error).__name__
                span["error_message"] = str(error)[:300]
                raise
            finally:
                span["duration_ms"] = round((time.monotonic() - started) * 1000, 2)
                spans.append(span)

        def on_tool_start(call: ToolCall, arguments: dict) -> None:
            span: dict[str, Any] = {
                "span_id": uuid.uuid4().hex[:16],
                "parent_span_id": root_span_id,
                "kind": "tool",
                "tool_name": call.name,
                "call_id": call.call_id,
                "argument_keys": sorted(arguments),
                "start_ns": time.time_ns(),
                "status": "running",
            }
            starts[call.call_id] = span
            spans.append(span)

        def on_tool_result(call: ToolCall, result: ToolResult) -> None:
            span = starts.get(call.call_id)
            if span is None:
                span = {
                    "span_id": uuid.uuid4().hex[:16],
                    "parent_span_id": root_span_id,
                    "kind": "tool",
                    "tool_name": call.name,
                    "call_id": call.call_id,
                    "start_ns": time.time_ns(),
                }
                spans.append(span)
            span["status"] = "error" if result.error_code else "ok"
            span["error_code"] = result.error_code
            span["result_chars"] = len(result.content)
            span["duration_ms"] = round((time.time_ns() - span["start_ns"]) / 1_000_000, 2)

        session = ChatSession(
            traced_complete,
            create_builtin_registry(root),
            on_tool_start=on_tool_start,
            on_tool_result=on_tool_result,
            mode=case.mode,
        )
        if case.approval_strategy == "auto_policy":
            session.set_approval_policy(lambda: "approve")

        task_started = time.monotonic()
        terminal_error: str | None = None
        retries = 0
        approvals_handled = 0

        try:
            result = session.send(case.prompt)
            while isinstance(result, (ApprovalRequest, ClarificationRequest, RetryRequest)):
                if isinstance(result, ApprovalRequest):
                    approvals_handled += 1
                    if approvals_handled > case.max_approvals:
                        terminal_error = f"Exceeded max approvals ({case.max_approvals})."
                        result = terminal_error
                        break
                    approve = case.approval_strategy != "reject_all"
                    spans.append({
                        "span_id": uuid.uuid4().hex[:16],
                        "parent_span_id": root_span_id,
                        "kind": "human_interaction",
                        "tool_name": result.call.name,
                        "approval_kind": result.kind,
                        "elevated": result.elevated,
                        "decision": "approved_by_eval_harness" if approve else "rejected_by_eval_harness",
                        "preview_chars": len(result.preview),
                        "status": "ok",
                    })
                    result = session.answer_approval(approve)
                elif isinstance(result, ClarificationRequest):
                    choice = result.options[0] if result.options else "请按默认合理方式继续完成。"
                    spans.append({
                        "span_id": uuid.uuid4().hex[:16],
                        "parent_span_id": root_span_id,
                        "kind": "clarification",
                        "question": result.question[:200],
                        "answer": choice,
                        "status": "ok",
                    })
                    result = session.answer_clarification(choice)
                else:
                    retries += 1
                    if retries > 3:
                        terminal_error = result.message
                        result = f"Stopped after repeated model request failures: {result.message}"
                        break
                    spans.append({
                        "span_id": uuid.uuid4().hex[:16],
                        "parent_span_id": root_span_id,
                        "kind": "retry",
                        "reason": result.message,
                        "status": "retrying",
                    })
                    time.sleep(min(2 * retries, 5))
                    result = session.retry()
        except Exception as error:
            terminal_error = f"{type(error).__name__}: {error}"
            result = terminal_error

        elapsed_ms = round((time.monotonic() - task_started) * 1000, 2)
        final_answer = result if isinstance(result, str) else str(result)
        llm_spans = [s for s in spans if s["kind"] == "llm"]
        tool_spans = [s for s in spans if s["kind"] == "tool"]
        approval_spans = [s for s in spans if s["kind"] == "human_interaction"]

        grade_ctx = CaseGradeContext(
            workspace=root,
            final_answer=final_answer,
            tool_spans=tool_spans,
            llm_spans=llm_spans,
            approval_spans=approval_spans,
            terminal_error=terminal_error,
        )
        checks = case.grade(grade_ctx)
        if terminal_error:
            checks["no_terminal_runtime_error"] = False

        usage_list = [s.get("usage") or {} for s in llm_spans]
        input_tokens = sum(u.get("input_tokens") or 0 for u in usage_list)
        output_tokens = sum(u.get("output_tokens") or 0 for u in usage_list)
        cached_tokens = sum(u.get("cached_input_tokens") or 0 for u in usage_list)
        schema_bytes = sum(u.get("tool_schema_bytes") or 0 for u in usage_list)
        tool_errors = sum(s.get("status") != "ok" for s in tool_spans)
        tool_success_rate = round((len(tool_spans) - tool_errors) / len(tool_spans), 4) if tool_spans else 1.0
        recovery = _compute_error_recovery(tool_spans)

        return {
            "case_id": case.case_id,
            "layer": case.layer,
            "dimension": case.dimension,
            "title": case.title,
            "why_designed": case.why_designed,
            "how_implemented": case.how_implemented,
            "spec_refs": list(case.spec_refs),
            "passed": all(checks.values()),
            "duration_ms": elapsed_ms,
            "checks": checks,
            "metrics": {
                "llm_calls": len(llm_spans),
                "tool_calls": len(tool_spans),
                "tool_errors": tool_errors,
                "policy_block_errors": recovery["policy_block_count"],
                "unexpected_tool_errors": recovery["error_count"],
                "tool_success_rate": tool_success_rate,
                "error_recovery_rate": recovery["recovery_rate"],
                "approval_count": len(approval_spans),
                "rejected_count": sum(s.get("decision") == "rejected_by_eval_harness" for s in approval_spans),
                "elevated_approval_count": sum(bool(s.get("elevated")) for s in approval_spans),
                "retry_count": retries,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cached_input_tokens": cached_tokens,
                "tool_schema_bytes_total": schema_bytes,
            },
            "trace": {
                "trace_id": run_id,
                "mode": case.mode,
                "approval_strategy": case.approval_strategy,
                "prompt": case.prompt,
                "final_answer": final_answer[:1200],
                "terminal_error": terminal_error,
                "spans": spans,
            },
        }


def run_tool_eval_suite(
    *,
    layers: set[str] | None = None,
    model_alias: str | None = None,
    case_ids: set[str] | None = None,
    complete_factory: Callable[[], Complete] | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Run selected evaluation layers (L1, L2, L3, L4) and return a unified report payload."""
    project_root = Path(__file__).resolve().parents[2]
    selected_layers = {layer.upper() for layer in (layers or {"L1", "L2", "L3", "L4"})}
    started = time.monotonic()

    resolved_config_path = config_path or Path(os.environ.get("MINICC_MODELS_CONFIG") or project_root / "models.json")
    model_route = "N/A (offline)"
    resolved_alias = model_alias or os.environ.get("MINICC_EVAL_MODEL", "").strip() or "deepseek-flash"

    cases_output: list[dict[str, Any]] = []
    if "L1" in selected_layers:
        cases_output.extend(run_l1_suite())
    if "L2" in selected_layers:
        cases_output.extend(run_l2_suite())

    needs_live = bool(selected_layers & {"L3", "L4"})
    if needs_live:
        if complete_factory is None:
            config = load_model_config(resolved_config_path)
            model_entry = config["models"].get(resolved_alias, {})
            model_route = str(model_entry.get("model") or resolved_alias)
            factory = lambda: create_model(config, resolved_alias)  # noqa: E731
        else:
            model_route = f"custom:{resolved_alias}"
            factory = complete_factory

        for case in build_live_cases():
            if case.layer not in selected_layers:
                continue
            if case_ids and case.case_id not in case_ids:
                continue
            cases_output.append(run_live_case(case, model_alias=resolved_alias, complete_factory=factory))

    total_duration_ms = round((time.monotonic() - started) * 1000, 2)
    passed_cases = sum(1 for item in cases_output if item["passed"])
    total_cases = len(cases_output)

    layer_summary: dict[str, dict[str, Any]] = {}
    for layer in ("L1", "L2", "L3", "L4"):
        layer_items = [c for c in cases_output if c["layer"] == layer]
        if not layer_items:
            continue
        layer_passed = sum(1 for c in layer_items if c["passed"])
        layer_summary[layer] = {
            "total": len(layer_items),
            "passed": layer_passed,
            "pass_rate": round(layer_passed / len(layer_items), 4),
            "duration_ms": round(sum(c["duration_ms"] for c in layer_items), 2),
        }

    live_items = [c for c in cases_output if c["layer"] in {"L3", "L4"}]
    total_tool_calls = sum(c["metrics"].get("tool_calls", 0) for c in live_items)
    total_tool_errors = sum(c["metrics"].get("tool_errors", 0) for c in live_items)
    total_policy_blocks = sum(c["metrics"].get("policy_block_errors", 0) for c in live_items)
    total_unexpected_errors = sum(c["metrics"].get("unexpected_tool_errors", 0) for c in live_items)
    recovery_rates = [
        c["metrics"]["error_recovery_rate"]
        for c in live_items
        if c["metrics"].get("error_recovery_rate") is not None
    ]

    git_meta = _git_info(project_root)
    return {
        "schema_version": "1.0",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "environment": {
            "branch": git_meta["branch"],
            "commit": git_meta["commit"],
            "python": platform.python_version(),
            "platform": platform.platform(),
            "model_alias": resolved_alias if needs_live else "offline",
            "model_route": model_route,
            "layers": sorted(selected_layers),
        },
        "summary": {
            "passed": total_cases > 0 and passed_cases == total_cases,
            "total_cases": total_cases,
            "passed_cases": passed_cases,
            "pass_rate": round(passed_cases / total_cases, 4) if total_cases else 0.0,
            "total_duration_ms": total_duration_ms,
            "live_llm_calls": sum(c["metrics"].get("llm_calls", 0) for c in live_items),
            "live_tool_calls": total_tool_calls,
            "live_tool_errors": total_tool_errors,
            "live_policy_block_errors": total_policy_blocks,
            "live_unexpected_tool_errors": total_unexpected_errors,
            "live_tool_success_rate": round((total_tool_calls - total_unexpected_errors) / total_tool_calls, 4)
            if total_tool_calls
            else None,
            "live_error_recovery_rate": round(sum(recovery_rates) / len(recovery_rates), 4)
            if recovery_rates
            else None,
            "live_approvals": sum(c["metrics"].get("approval_count", 0) for c in live_items),
            "live_input_tokens": sum(c["metrics"].get("input_tokens", 0) for c in live_items),
            "live_output_tokens": sum(c["metrics"].get("output_tokens", 0) for c in live_items),
            "live_cached_tokens": sum(c["metrics"].get("cached_input_tokens", 0) for c in live_items),
            "live_schema_bytes_total": sum(c["metrics"].get("tool_schema_bytes_total", 0) for c in live_items),
        },
        "layers": layer_summary,
        "cases": cases_output,
    }
