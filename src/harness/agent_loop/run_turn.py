"""Core ReAct agent loop with generator-based HITL pauses, checkpoint resume, and turn budgets."""

from __future__ import annotations

from collections.abc import Callable, Generator
from dataclasses import dataclass, field
import inspect
import logging
from pathlib import Path
from time import monotonic
from typing import Any, Literal, TypedDict
from uuid import uuid4

from src.harness.tools.base import BaseTool, CancellationToken, ToolCall, ToolCancelled, ToolResult, ToolTimeout
from src.harness.tools.executor import PendingApproval, PendingClarification, ToolExecutor, fingerprint_arguments
from src.harness.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)
_INVALID_ARG_CODES = frozenset({"INVALID_JSON", "INVALID_ARGUMENTS", "ARGUMENTS_TOO_LARGE"})
_CIRCUIT_BREAKER_THRESHOLD = 3


class _MessageContent(TypedDict, total=False):
    tool_calls: tuple[ToolCall, ...]
    call_id: str
    _source_turn_id: str
    cache_control: dict[str, str]


class Message(_MessageContent):
    role: Literal["system", "user", "assistant", "tool"]
    content: str | None


@dataclass(frozen=True)
class RequestUsage:
    model: str
    input_tokens: int | None
    output_tokens: int | None
    cached_input_tokens: int | None
    tool_schema_bytes: int
    cost_usd: float = 0.0


@dataclass(frozen=True)
class ModelReply:
    content: str | None
    calls: tuple[ToolCall, ...] = ()
    usage: RequestUsage | None = None


class ModelRequestError(RuntimeError):
    pass


Complete = Callable[..., ModelReply]


def invoke_complete(
    complete: Complete,
    messages: list[Message],
    offered: tuple[BaseTool, ...],
    timeout: float,
    on_text_delta: Callable[[str], None] | None = None,
) -> ModelReply:
    if on_text_delta is not None:
        try:
            params = inspect.signature(complete).parameters
            accepts_delta = "on_text_delta" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_delta = False
        if accepts_delta:
            return complete(messages, offered, timeout, on_text_delta=on_text_delta)
    return complete(messages, offered, timeout)


@dataclass(frozen=True)
class ApprovalRequest:
    call: ToolCall
    preview: str
    kind: str = "tool"
    elevated: bool = False


@dataclass(frozen=True)
class ClarificationRequest:
    call: ToolCall
    question: str
    options: tuple[str, ...] = ()
    allow_custom: bool = True


@dataclass(frozen=True)
class RetryRequest:
    message: str


TurnPause = ApprovalRequest | ClarificationRequest | RetryRequest
TurnDriver = Generator[TurnPause, Any, str]

_TOOL_APPROVAL_POLICY = (
    "启用工作区工具时，MiniCC 提供 read、write、edit、tool_search、bash、glob、grep，以及免审批的只读联网工具 web_search、web_fetch；"
    "还可通过 update_plan 管理任务计划、ask_user 向用户提问、delegate_subagent 委派子 Agent，"
    "以及通过 search_skills、install_skill、manage_skill 和 load_skill 管理本机 Skill。"
    "创建或覆盖文件调用 write，精确修改现有文件调用 edit；命令操作调用 bash。"
    "Default 权限模式下，write、edit、install_skill、manage_skill(action='uninstall') 和每一条 bash 命令会触发宿主审批；用户可显式切换本会话 Auto 模式，"
    "让宿主自动批准沙箱内操作，但 allow_unsandboxed=true 的提权请求始终需要用户明确审批。"
    "不要只用文字声称正在等待批准；只有宿主实际暂停并返回审批请求后，才可以说操作正在等待用户决定。"
    "Default 模式下获批前不得声称副作用已执行，也不得绕过宿主权限策略。"
    "仅当用户明确提出查找、安装、卸载或启停 Skill 时，才调用 search_skills、install_skill 或 manage_skill；安装后再用 load_skill 读取。"
    "不要自动扫描其他 Agent 的本地目录，也不要自动执行已安装 Skill 中的脚本。"
    "memory_remember 按工具说明自动记录有长期价值的信息；memory_search 用于自动召回之外的定向查询。普通闲聊不要写入记忆。"
)


@dataclass(frozen=True)
class TurnLimits:
    requests: int = 40
    tool_attempts: int = 80
    seconds: float = 900
    max_total_tokens: int | None = None
    max_cost_usd: float | None = None


@dataclass
class TurnRecord:
    messages: list[Message]
    turn_id: str = field(default_factory=lambda: uuid4().hex)
    usage: list[RequestUsage] = field(default_factory=list)
    model_requests: int = 0
    context_traces: list[dict] = field(default_factory=list)
    state: str = "running"
    current_step: int = 0
    retry_count: int = 0
    tool_ledger: dict[str, dict[str, Any]] = field(default_factory=dict)


def _is_oscillation_loop(history: list[tuple[str, str]], candidate: tuple[str, str]) -> bool:
    seq = [*history, candidate]
    for period in (2, 3):
        if len(seq) >= period * 2:
            tail = seq[-period:]
            if tail == seq[-period * 2 : -period] and len(set(tail)) > 1:
                return True
    return False


def _serialize_trace_messages(messages: list[Message]) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for msg in messages:
        entry: dict[str, Any] = dict(msg)
        calls = msg.get("tool_calls")
        if calls:
            entry["tool_calls"] = [
                {"call_id": c.call_id, "name": c.name, "arguments": c.arguments}
                for c in calls
            ]
        serialized.append(entry)
    return serialized


def run_turn(
    history: list[Message],
    turn: TurnRecord,
    complete: Complete,
    registry: ToolRegistry | None,
    limits: TurnLimits,
    on_tool_start: Callable[[ToolCall, dict], None] | None = None,
    on_tool_result: Callable[[ToolCall, ToolResult], None] | None = None,
    assemble_context: Callable[[list[Message], tuple[BaseTool, ...]], tuple[list[Message], dict]] | None = None,
    approval_policy: Callable[[], str] | None = None,
    mode: str = "normal",
    resume_pause: TurnPause | None = None,
    cancel_token: CancellationToken | None = None,
    artifact_dir: Path | None = None,
    on_step_checkpoint: Callable[[TurnRecord], None] | None = None,
    on_text_delta: Callable[[str], None] | None = None,
    on_trace_event: Callable[[str, dict[str, Any]], None] | None = None,
) -> TurnDriver:
    deadline = monotonic() + limits.seconds
    turn.state = "running"

    def emit_trace(event: str, **payload: Any) -> None:
        if on_trace_event is None:
            return
        try:
            on_trace_event(event, payload)
        except Exception as trace_error:
            logger.debug("Trace observer failed for %s: %s", event, trace_error)

    def emit_checkpoint() -> None:
        if on_step_checkpoint is not None:
            on_step_checkpoint(turn)

    def checkpoint() -> None:
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()
        if monotonic() >= deadline:
            raise ToolTimeout("TURN_TIMEOUT", "本轮已达到执行时间上限。")

    def pause(event: TurnPause) -> Generator[TurnPause, Any, Any]:
        nonlocal deadline
        started = monotonic()
        turn.state = "paused"
        if isinstance(event, ApprovalRequest):
            emit_trace("hitl_pause", kind="approval", detail=event.preview)
        elif isinstance(event, ClarificationRequest):
            emit_trace("hitl_pause", kind="clarification", detail=event.question)
        else:
            turn.retry_count += 1
            emit_trace("hitl_pause", kind="retry", detail=event.message)
        emit_checkpoint()
        decision = yield event
        turn.state = "running"
        deadline += monotonic() - started
        return decision

    tool_started_at: dict[str, float] = {}

    def _handle_tool_start(call: ToolCall, args: dict) -> None:
        tool_started_at[call.call_id] = monotonic()
        emit_trace("tool_start", call_id=call.call_id, name=call.name, arguments=args)
        if on_tool_start is not None:
            on_tool_start(call, args)

    executor = ToolExecutor(_handle_tool_start, artifact_dir=artifact_dir)
    invalid_arg_counts: dict[str, int] = {}
    tripped_tools: set[str] = set()
    available_tools = lambda: (
        executor.offered_tools(tuple(registry.all(mode=mode)))
        if registry is not None else ()
    )
    seen_ids: set[str] = {c.call_id for m in turn.messages for c in m.get("tool_calls", ())}
    denied: set[tuple[str, str]] = set()
    active_approved_writes: set[tuple[str, str]] = set()
    attempts = sum(1 for m in turn.messages if m["role"] == "tool")
    last_call: tuple[str, str] | None = None
    last_result: str | None = None
    repeats = 0
    recent_calls: list[tuple[str, str]] = []

    def mark_ledger_started(call: ToolCall, key: tuple[str, str]) -> None:
        turn.tool_ledger[call.call_id] = {
            "call_id": call.call_id,
            "name": call.name,
            "idempotency_key": f"{call.name}:{key[1]}",
            "status": "started",
            "result": None,
        }
        emit_checkpoint()

    def record_outcome(call: ToolCall, key: tuple[str, str], same_call: bool, outcome: ToolResult) -> str | None:
        nonlocal last_call, last_result, repeats
        stop_reason: str | None = None
        if outcome.error_code in _INVALID_ARG_CODES:
            count = invalid_arg_counts.get(call.name, 0) + 1
            invalid_arg_counts[call.name] = count
            if count >= _CIRCUIT_BREAKER_THRESHOLD:
                tripped_tools.add(call.name)
                outcome = ToolResult(
                    outcome.call_id,
                    f"{outcome.content}\n工具 {call.name} 连续 {count} 次参数非法，已触发熔断（TOOL_CIRCUIT_OPEN）并在本轮屏蔽该工具，请换用其他工具或做法。",
                    "TOOL_CIRCUIT_OPEN",
                )
        elif outcome.error_code == "APPROVAL_DENIED":
            denied.add(key)
        elif outcome.error_code == "TURN_TIMEOUT":
            stop_reason = "timeout"
        elif outcome.error_code == "TOOL_CANCELLED":
            stop_reason = "cancelled"
        elif outcome.error_code is None:
            invalid_arg_counts.pop(call.name, None)
            if call.name in {"write", "edit"}:
                active_approved_writes.add(key)
            elif call.name == "bash":
                active_approved_writes.clear()

        result = outcome.model_content()
        if not (same_call and repeats >= 3):
            repeats = repeats + 1 if same_call and result == last_result else 1
            last_call, last_result = key, result
        if repeats == 3 and result == last_result and not result.startswith("[REPEATED_CALL]"):
            result += "\n该调用已多次得到相同结果，请换一种做法。"
        if outcome.error_code != "OSCILLATION_LOOP":
            recent_calls.append(key)
            if len(recent_calls) > 12:
                del recent_calls[:-12]
        started_ts = tool_started_at.pop(call.call_id, None)
        tool_latency_ms = round((monotonic() - started_ts) * 1000, 2) if started_ts is not None else 0.0
        emit_trace(
            "tool_result",
            call_id=call.call_id,
            name=call.name,
            ok=outcome.error_code is None,
            error_code=outcome.error_code,
            output=outcome.content,
            latency_ms=tool_latency_ms,
        )
        if on_tool_result is not None:
            try:
                on_tool_result(call, outcome)
            except Exception as obs_error:
                logger.debug("Tool result observer failed for %s: %s", call.name, obs_error)
        turn.tool_ledger[call.call_id] = {
            "call_id": call.call_id,
            "name": call.name,
            "idempotency_key": f"{call.name}:{key[1]}",
            "status": "completed",
            "result": result,
        }
        turn.messages.append({"role": "tool", "content": result, "call_id": outcome.call_id})
        emit_checkpoint()
        return stop_reason

    def execute_batch(calls: tuple[ToolCall, ...], offered: tuple[BaseTool, ...]) -> Generator[TurnPause, Any, str | None]:
        nonlocal attempts
        stop_reason: str | None = None
        for call in calls:
            key = (call.name, fingerprint_arguments(call.arguments))
            same_call = key == last_call
            if cancel_token is not None and cancel_token.is_cancelled:
                outcome = ToolResult(call.call_id, "操作已取消。", "TOOL_CANCELLED")
            elif monotonic() >= deadline:
                outcome = ToolResult(call.call_id, "本轮已达到执行时间上限。", "TURN_TIMEOUT")
            elif attempts >= limits.tool_attempts:
                outcome = ToolResult(call.call_id, "本轮剩余工具预算不足。", "TOOL_BUDGET")
            else:
                attempts += 1
                if key in denied:
                    outcome = ToolResult(call.call_id, "用户已拒绝这个操作。请换一种做法。", "APPROVAL_DENIED")
                elif call.name in tripped_tools:
                    outcome = ToolResult(
                        call.call_id,
                        f"工具 {call.name} 已因连续参数非法触发熔断（TOOL_CIRCUIT_OPEN），本轮禁止再次调用，请换用其他工具或做法。",
                        "TOOL_CIRCUIT_OPEN",
                    )
                elif key in active_approved_writes and same_call:
                    outcome = ToolResult(call.call_id, "本轮已执行过这项获批操作。请检查已有结果。", "DUPLICATE_APPROVED_CALL")
                elif same_call and repeats >= 3:
                    outcome = ToolResult(call.call_id, "相同调用多次没有新结果。请换一种做法。", "REPEATED_CALL")
                elif _is_oscillation_loop(recent_calls, key):
                    outcome = ToolResult(
                        call.call_id,
                        "检测到周期性震荡调用循环，请停止重复交替调用并换用其他做法或汇总当前进展。",
                        "OSCILLATION_LOOP",
                    )
                else:
                    mark_ledger_started(call, key)
                    step = executor.execute(call, offered, checkpoint, cancel_token=cancel_token)
                    policy = approval_policy() if approval_policy is not None else "ask"
                    if isinstance(step, PendingApproval):
                        if (step.elevated or step.kind == "plan") and policy != "deny":
                            approved = (yield from pause(ApprovalRequest(step.call, step.preview, step.kind, step.elevated))) is True
                        elif policy in {"approve", "deny"}:
                            approved = policy == "approve"
                        else:
                            approved = (yield from pause(ApprovalRequest(step.call, step.preview, step.kind, step.elevated))) is True
                        if approved:
                            mark_ledger_started(call, key)
                        outcome = executor.resume(step, approved, checkpoint, cancel_token=cancel_token)
                    elif isinstance(step, PendingClarification):
                        if policy == "deny":
                            outcome = ToolResult(
                                call.call_id,
                                "非交互模式下无法向用户提问，请根据现有上下文作出最稳妥的选择或报告不确定项。",
                                "CLARIFICATION_UNAVAILABLE",
                            )
                        else:
                            ans = yield from pause(ClarificationRequest(step.call, step.question, step.options, step.allow_custom))
                            outcome = executor.resume_clarification(step, str(ans or ""))
                    else:
                        outcome = step
            if reason := record_outcome(call, key, same_call, outcome):
                stop_reason = stop_reason or reason
        return stop_reason

    def _stop_message(reason: str) -> str:
        turn.state = "failed"
        emit_checkpoint()
        if reason == "cancelled":
            return "本轮已取消。已完成的工具结果已保留。"
        return "本轮已达到执行时间上限。已完成的工具结果已保留。"

    if resume_pause is not None:
        # Always yield first so checkpoint restoration during __init__ has zero side effects.
        decision = yield from pause(resume_pause)
        if isinstance(resume_pause, (ApprovalRequest, ClarificationRequest)):
            offered_now = available_tools()
            call = resume_pause.call
            key = (call.name, fingerprint_arguments(call.arguments))
            attempts += 1
            if isinstance(resume_pause, ApprovalRequest):
                if decision is not True:
                    outcome = ToolResult(call.call_id, "用户拒绝了这个操作。请勿原样再次请求。", "APPROVAL_DENIED")
                else:
                    mark_ledger_started(call, key)
                    step = executor.execute(call, offered_now, checkpoint, cancel_token=cancel_token)
                    outcome = (
                        executor.resume(step, True, checkpoint, cancel_token=cancel_token)
                        if isinstance(step, PendingApproval) else step
                    )
            else:
                cleaned = str(decision or "").strip()
                outcome = (
                    ToolResult(call.call_id, f"用户回答：{cleaned}")
                    if cleaned else ToolResult(call.call_id, "用户未提供回答。", "CLARIFICATION_EMPTY")
                )
            if reason := record_outcome(call, key, key == last_call, outcome):
                return _stop_message(reason)
            answered = {m["call_id"] for m in turn.messages if m["role"] == "tool"}
            last_asst = next((m for m in reversed(turn.messages) if m["role"] == "assistant"), None)
            rest_calls = tuple(c for c in (last_asst.get("tool_calls", ()) if last_asst else ()) if c.call_id not in answered)
            if rest_calls and (reason := (yield from execute_batch(rest_calls, offered_now))):
                return _stop_message(reason)
    elif turn.messages and turn.messages[-1]["role"] == "assistant" and turn.messages[-1].get("tool_calls"):
        # Crash recovery from a running checkpoint: reconcile WAL tool_ledger before next model request.
        answered = {m["call_id"] for m in turn.messages if m["role"] == "tool"}
        pending_calls = tuple(c for c in turn.messages[-1].get("tool_calls", ()) if c.call_id not in answered)
        if pending_calls:
            offered_now = available_tools()
            for call in pending_calls:
                key = (call.name, fingerprint_arguments(call.arguments))
                entry = turn.tool_ledger.get(call.call_id)
                if isinstance(entry, dict) and entry.get("status") == "completed":
                    cached = str(entry.get("result") or "")
                    turn.messages.append({"role": "tool", "content": cached, "call_id": call.call_id})
                    attempts += 1
                    emit_checkpoint()
                elif isinstance(entry, dict) and entry.get("status") == "started":
                    tool_obj = registry.get(call.name) if registry is not None else None
                    if tool_obj is not None and (tool_obj.read_only or tool_obj.idempotent):
                        if reason := (yield from execute_batch((call,), offered_now)):
                            return _stop_message(reason)
                    else:
                        preview = f"检测到上次崩溃前已开始但未确认完成的副作用操作 {call.name}({call.arguments})，请确认是否重新执行。"
                        approved = (yield from pause(ApprovalRequest(call, preview, kind="tool", elevated=True))) is True
                        if approved:
                            if reason := (yield from execute_batch((call,), offered_now)):
                                return _stop_message(reason)
                        else:
                            attempts += 1
                            outcome = ToolResult(call.call_id, "用户拒绝重复执行中断的副作用操作。", "APPROVAL_DENIED")
                            if reason := record_outcome(call, key, False, outcome):
                                return _stop_message(reason)
                else:
                    if reason := (yield from execute_batch((call,), offered_now)):
                        return _stop_message(reason)

    while turn.model_requests < limits.requests:
        if cancel_token is not None and cancel_token.is_cancelled:
            return _stop_message("cancelled")
        total_tokens = sum((u.input_tokens or 0) + (u.output_tokens or 0) for u in turn.usage)
        total_cost = sum(float(u.cost_usd or 0.0) for u in turn.usage)
        token_budget_hit = limits.max_total_tokens is not None and total_tokens >= limits.max_total_tokens
        cost_budget_hit = limits.max_cost_usd is not None and total_cost >= limits.max_cost_usd
        final_only = (
            attempts >= limits.tool_attempts
            or turn.model_requests == limits.requests - 1
            or token_budget_hit
            or cost_budget_hit
        )
        offered = () if final_only else available_tools()
        messages: list[Message] = [
            *([{"role": "system", "content": _TOOL_APPROVAL_POLICY}] if registry is not None else []),
            *history,
            *turn.messages,
        ]
        if final_only and registry is not None:
            messages.append({"role": "user", "content": "本轮工具阶段已结束。请根据已有结果报告进展和未完成事项。"})
        trace: dict = {}
        if assemble_context is not None:
            messages, trace = assemble_context(messages, offered)
            turn.context_traces.append(trace)
        req_started = monotonic()
        try:
            checkpoint()
            turn.model_requests += 1
            emit_trace(
                "llm_request",
                request_index=turn.model_requests,
                step=turn.current_step + 1,
                messages=_serialize_trace_messages(messages),
                tools=[t.name for t in offered],
                tool_schemas=[
                    {"name": t.name, "description": t.description, "parameters": t.parameters}
                    for t in offered
                ],
            )
            req_started = monotonic()
            reply = invoke_complete(complete, messages, offered, min(60, max(0.001, deadline - monotonic())), on_text_delta)
            req_latency_ms = round((monotonic() - req_started) * 1000, 2)
            turn.current_step += 1
            usage_payload = (
                {
                    "model": reply.usage.model,
                    "input_tokens": reply.usage.input_tokens,
                    "output_tokens": reply.usage.output_tokens,
                    "cached_input_tokens": reply.usage.cached_input_tokens,
                    "tool_schema_bytes": reply.usage.tool_schema_bytes,
                    "cost_usd": reply.usage.cost_usd,
                }
                if reply.usage is not None
                else None
            )
            emit_trace(
                "llm_response",
                request_index=turn.model_requests,
                step=turn.current_step,
                latency_ms=req_latency_ms,
                content=reply.content,
                tool_calls=[
                    {"call_id": c.call_id, "name": c.name, "arguments": c.arguments}
                    for c in reply.calls
                ],
                usage=usage_payload,
            )
            if reply.usage is not None:
                turn.usage.append(reply.usage)
                if trace:
                    trace.update(
                        model=reply.usage.model,
                        actual_input_tokens=reply.usage.input_tokens,
                        actual_output_tokens=reply.usage.output_tokens,
                        cached_input_tokens=reply.usage.cached_input_tokens,
                        tool_schema_bytes=reply.usage.tool_schema_bytes,
                    )
            if callable(rec := trace.pop("_record", None)):
                rec(trace)
            checkpoint()
        except ToolCancelled:
            if callable(rec := trace.pop("_record", None)):
                rec(trace)
            return _stop_message("cancelled")
        except ToolTimeout:
            if callable(rec := trace.pop("_record", None)):
                rec(trace)
            return _stop_message("timeout")
        except ModelRequestError as error:
            emit_trace(
                "llm_error",
                request_index=turn.model_requests,
                step=turn.current_step + 1,
                latency_ms=round((monotonic() - req_started) * 1000, 2),
                error=str(error),
            )
            if callable(rec := trace.pop("_record", None)):
                rec(trace)
            if final_only:
                turn.state = "failed"
                emit_checkpoint()
                return f"本轮停止。{error}已完成的工具结果已保留。"
            yield from pause(RetryRequest(str(error)))
            continue

        if not reply.calls:
            if not isinstance(reply.content, str) or not reply.content.strip():
                raise ValueError("模型没有返回可显示的回复。")
            turn.state = "done"
            emit_checkpoint()
            return reply.content
        if final_only or registry is None:
            turn.state = "done"
            emit_checkpoint()
            return "本轮已达到工具预算上限。已完成的工具结果已保留。"

        batch_ids = {c.call_id for c in reply.calls}
        if "" in batch_ids or len(batch_ids) != len(reply.calls) or seen_ids & batch_ids:
            raise ValueError("模型返回了无效或重复的工具调用 ID，本轮已停止。")
        seen_ids.update(batch_ids)
        turn.messages.append({"role": "assistant", "content": reply.content, "tool_calls": reply.calls})
        emit_checkpoint()
        if reason := (yield from execute_batch(reply.calls, offered)):
            return _stop_message(reason)

    turn.state = "failed"
    emit_checkpoint()
    return "本轮已达到模型请求上限。"
