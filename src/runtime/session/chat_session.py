"""Session lifecycle, runtime modes (Normal / Plan / Goal), HITL pauses, and checkpoint resume."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
import logging
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any
from uuid import uuid4

from src.adapters.storage.json_file import (
    FileLease,
    atomic_write_json,
    ensure_private_dir,
    file_lock,
    read_json,
    read_verified_snapshot,
    write_verified_snapshot,
)
from src.adapters.storage.trace_log import SessionTraceLogger
from src.harness.agent_loop.run_turn import (
    ApprovalRequest,
    ClarificationRequest,
    Complete,
    Message,
    RequestUsage,
    RetryRequest,
    TurnDriver,
    TurnLimits,
    TurnPause,
    TurnRecord,
    invoke_complete,
    run_turn,
)
from src.harness.context.assembler import CompactionNode, ContextAssembler
from src.harness.tools.base import CancellationToken, ToolCall, ToolResult
from src.harness.tools.registry import ToolRegistry

SESSION_MODES = {"normal", "plan", "goal"}


@dataclass
class _ActiveTurn:
    record: TurnRecord
    driver: TurnDriver
    waiting: TurnPause | None = None
    goal_remaining_rounds: int = 0
    cancel_token: CancellationToken = field(default_factory=CancellationToken)
    pending_resume: bool = False
    goal_stall_count: int = 0
    prev_completed_count: int | None = None
    started_at: float = field(default_factory=monotonic)


class ChatSession:
    def __init__(
        self,
        complete: Complete,
        registry: ToolRegistry | None = None,
        limits: TurnLimits = TurnLimits(),
        on_tool_start: Callable[[ToolCall, dict], None] | None = None,
        on_tool_result: Callable[[ToolCall, ToolResult], None] | None = None,
        context: ContextAssembler | None = None,
        history_path: Path | None = None,
        checkpoint_path: Path | None = None,
        mode: str = "normal",
        max_goal_rounds: int = 8,
        artifact_dir: Path | None = None,
        on_text_delta: Callable[[str], None] | None = None,
        trace_dir: Path | None = None,
        trace_logger: SessionTraceLogger | None = None,
        start_fresh: bool = False,
    ) -> None:
        if mode not in SESSION_MODES:
            raise ValueError(f"运行模式必须是 {', '.join(sorted(SESSION_MODES))}。")
        self._complete, self._registry, self._limits = complete, registry, limits
        self._on_tool_start, self._on_tool_result, self._context = on_tool_start, on_tool_result, context
        self._on_text_delta = on_text_delta
        self._history_path = history_path
        self._checkpoint_path = checkpoint_path or (history_path.parent / "checkpoint.json" if history_path else None)
        self._lease_path = self._checkpoint_path.parent / "run.lease.json" if self._checkpoint_path is not None else None
        self._artifact_dir = Path(artifact_dir) if artifact_dir is not None else None
        self._approval_policy: Callable[[], str] | None = None
        self._max_goal_rounds = max(1, max_goal_rounds)
        self._session_id, self._history, loaded_mode, self._compactions = self._load_history(history_path)
        self._last_context_status: tuple[int, int] | None = None
        if start_fresh and self._history and history_path is not None and not (
            self._checkpoint_path is not None and self._checkpoint_path.exists()
        ):
            self._archive_current_history_file()
            self._session_id, self._history, self._compactions = uuid4().hex, [], []
            loaded_mode = mode
        self._trace_dir = Path(trace_dir) if trace_dir is not None else None
        if trace_logger is not None:
            self._trace_logger: SessionTraceLogger | None = trace_logger
        elif self._trace_dir is not None or self._history_path is not None:
            target_trace_dir = self._trace_dir if self._trace_dir is not None else self._history_path.parent / "traces"  # type: ignore[union-attr]
            self._trace_logger = SessionTraceLogger(
                target_trace_dir / _trace_filename(self._session_id),
                session_id=self._session_id,
            )
        else:
            self._trace_logger = None
        self._lease = (
            FileLease(self._lease_path, owner_id=f"{self._session_id}-{uuid4().hex[:8]}")
            if self._lease_path is not None
            else None
        )
        self._mode = loaded_mode if (loaded_mode in SESSION_MODES and mode == "normal") else mode
        self._active: _ActiveTurn | None = None
        self._cancel_token: CancellationToken | None = None
        self._turn_lock = Lock()
        self._restore_checkpoint()

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def context_status(self) -> tuple[int, int, float] | None:
        if self._last_context_status is None:
            return None
        used, avail = self._last_context_status
        if avail <= 0:
            return None
        return used, avail, used * 100.0 / avail

    def compact(self, focus: str = "") -> dict[str, Any]:
        """Force a persistent non-destructive compaction node over older uncovered turns."""
        with self._turn_lock:
            if self._active is not None:
                raise RuntimeError("当前轮次正在执行中，请等待完成后再执行 /compact。")
            if self._context is None:
                raise RuntimeError("当前会话未启用 ContextAssembler，无法压缩。")
            messages: list[Message] = [
                {**m, "_source_turn_id": r.turn_id}
                for r in self._history
                for m in r.messages
            ]
            node, before_tokens, after_tokens = self._context.compact(
                messages,
                compactions=tuple(self._compactions),
                focus=focus,
            )
            if node is None:
                return {
                    "compacted": False,
                    "before_tokens": before_tokens,
                    "after_tokens": after_tokens,
                    "covered_turns": len(self._compactions[-1].covered_turn_ids) if self._compactions else 0,
                    "source": None,
                }
            self._compactions.append(node)
            self._save_history()
            avail = self._context.budget.available_input_tokens
            # Refresh live status bar immediately using the compacted estimate.
            self._last_context_status = (min(after_tokens, max(0, avail)), avail) if avail > 0 else None
            return {
                "compacted": True,
                "before_tokens": before_tokens,
                "after_tokens": after_tokens,
                "covered_turns": len(node.covered_turn_ids),
                "source": node.source,
            }

    def recent_display_messages(self, limit: int = 12) -> list[tuple[str, str]]:
        """Return recent visible (role, content) pairs for restoring the TUI transcript on reopen."""
        items: list[tuple[str, str]] = []
        for record in self._history:
            for message in record.messages:
                role = message.get("role")
                content = message.get("content")
                if role in {"user", "assistant"} and isinstance(content, str) and content.strip():
                    items.append((role, content))
        return items[-max(0, limit) :]

    @property
    def trace_path(self) -> Path | None:
        return self._trace_logger.trace_path if self._trace_logger is not None else None

    @property
    def trace_html_path(self) -> Path | None:
        return self._trace_logger.html_path if self._trace_logger is not None else None

    @property
    def trace_logger(self) -> SessionTraceLogger | None:
        return self._trace_logger

    @property
    def registry(self) -> ToolRegistry | None:
        return self._registry

    @property
    def has_pending_checkpoint(self) -> bool:
        return self._active is not None and (self._active.waiting is not None or self._active.pending_resume)

    @property
    def pending_pause(self) -> TurnPause | None:
        return self._active.waiting if self._active is not None else None

    def set_mode(self, mode: str) -> str:
        if mode not in SESSION_MODES:
            raise ValueError("运行模式必须是 normal、plan 或 goal。")
        with self._turn_lock:
            self._mode = mode
            self._save_history()
            return self._mode

    def set_model(self, complete: Complete) -> None:
        with self._turn_lock:
            if self._active is not None and not self.has_pending_checkpoint:
                raise RuntimeError("当前轮次正在执行中，请等待完成或暂停后再切换模型。")
            self._complete = complete

    def set_context_budget(self, budget) -> None:
        with self._turn_lock:
            if self._context is not None:
                self._context.budget = budget
                if self._last_context_status is not None and budget.available_input_tokens > 0:
                    used, _ = self._last_context_status
                    self._last_context_status = (used, budget.available_input_tokens)

    def get_model(self) -> Complete:
        return self._complete

    def set_tool_observer(self, observer: Callable[[ToolCall, dict], None] | None) -> None:
        with self._turn_lock:
            self._on_tool_start = observer

    def set_tool_result_observer(self, observer: Callable[[ToolCall, ToolResult], None] | None) -> None:
        with self._turn_lock:
            self._on_tool_result = observer

    def set_on_text_delta(self, callback: Callable[[str], None] | None) -> None:
        with self._turn_lock:
            self._on_text_delta = callback

    def set_approval_policy(self, policy: Callable[[], str] | None) -> None:
        with self._turn_lock:
            self._approval_policy = policy

    def get_approval_policy(self) -> Callable[[], str] | None:
        return self._approval_policy

    def _make_driver(
        self,
        record: TurnRecord,
        *,
        resume_pause: TurnPause | None = None,
        cancel_token: CancellationToken | None = None,
    ) -> TurnDriver:
        def _call_model(
            msgs: list[Message],
            tools: tuple,
            timeout: float,
            *,
            on_text_delta: Callable[[str], None] | None = None,
        ):
            cb = on_text_delta if on_text_delta is not None else self._on_text_delta
            return invoke_complete(self._complete, msgs, tools, timeout, cb)

        def _on_trace(event: str, payload: dict[str, Any]) -> None:
            if event == "llm_response":
                usage = payload.get("usage")
                actual_in = usage.get("input_tokens") if isinstance(usage, dict) else getattr(usage, "input_tokens", None)
                if isinstance(actual_in, int) and actual_in > 0 and self._context is not None:
                    avail = self._context.budget.available_input_tokens
                    if avail > 0:
                        self._last_context_status = (actual_in, avail)
            if self._trace_logger is not None:
                self._trace_logger.log(event, turn_id=record.turn_id, **payload)
                if event == "hitl_pause":
                    self._trace_logger.write_html_report()

        return run_turn(
            [{**m, "_source_turn_id": r.turn_id} for r in self._history for m in r.messages],
            record,
            _call_model,
            self._registry,
            self._limits,
            lambda call, args: self._on_tool_start(call, args) if self._on_tool_start else None,
            lambda call, res: self._on_tool_result(call, res) if self._on_tool_result else None,
            self._assemble_context if self._context is not None else None,
            lambda: self._approval_policy() if self._approval_policy is not None else "ask",
            mode=self._mode,
            resume_pause=resume_pause,
            cancel_token=cancel_token,
            artifact_dir=self._artifact_dir,
            on_step_checkpoint=self._handle_step_checkpoint,
            on_text_delta=self._on_text_delta,
            on_trace_event=_on_trace if self._trace_logger is not None else None,
        )

    def _handle_step_checkpoint(self, record: TurnRecord) -> None:
        if self._active is None or self._active.record is not record:
            return
        if self._lease is not None:
            try:
                self._lease.renew()
            except OSError:
                logging.getLogger(__name__).exception("Unable to renew worker lease")
        self._save_checkpoint(self._active)

    def _release_lease(self) -> None:
        if self._lease is not None:
            try:
                self._lease.release()
            except OSError:
                logging.getLogger(__name__).exception("Unable to release worker lease")

    def request_cancel(self) -> bool:
        """Signal cooperative cancellation for the active turn without acquiring _turn_lock."""
        token = self._cancel_token
        if token is None:
            return False
        token.cancel()
        return True

    def _is_clean_retry_pause(self) -> bool:
        """True when paused on a retryable model error with zero side effects (no tool calls or replies)."""
        return (
            self._active is not None
            and isinstance(self._active.waiting, RetryRequest)
            and len(self._active.record.messages) <= 1
        )

    def send(self, content: str) -> str | TurnPause:
        if not content.strip():
            raise ValueError("请输入消息。")
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError("请等当前回复结束。")
        try:
            if self._active is not None:
                if self._is_clean_retry_pause():
                    self._active.driver.close()
                    self._settle_partial(self._active)
                else:
                    raise RuntimeError("本轮尚未完成，请继续处理（/resume、/retry 或回答待决问题）或输入 /cancel。")
            return self._start_turn(content, goal_remaining_rounds=self._max_goal_rounds - 1 if self._mode == "goal" else 0)
        finally:
            self._turn_lock.release()

    def answer_approval(self, approved: bool) -> str | TurnPause:
        with self._turn_lock:
            if self._active is None or not isinstance(self._active.waiting, ApprovalRequest):
                raise RuntimeError("当前没有等待审批的操作。")
            return self._advance_approval(approved)

    def answer_clarification(self, answer: str) -> str | TurnPause:
        with self._turn_lock:
            if self._active is None or not isinstance(self._active.waiting, ClarificationRequest):
                raise RuntimeError("当前没有等待回答的澄清问题。")
            return self._advance(self._active, answer)

    def retry(self) -> str | TurnPause:
        with self._turn_lock:
            if self._active is None or not isinstance(self._active.waiting, RetryRequest):
                raise RuntimeError("当前没有可以重试的模型请求。")
            return self._advance(self._active)

    def resume(self, decision: bool | str | None = None) -> str | TurnPause:
        with self._turn_lock:
            turn = self._active
            if turn is None or (turn.waiting is None and not turn.pending_resume):
                raise RuntimeError("当前没有可恢复的挂起轮次。")
            if turn.pending_resume:
                turn.pending_resume = False
                return self._advance(turn, None)
            if isinstance(turn.waiting, ApprovalRequest):
                if not isinstance(decision, bool):
                    raise ValueError("恢复待审批操作需要提供布尔值（True 批准 / False 拒绝）。")
                return self._advance_approval(decision)
            if isinstance(turn.waiting, ClarificationRequest):
                if not isinstance(decision, str) or not decision.strip():
                    raise ValueError("恢复待澄清问题需要提供非空回答文本。")
                return self._advance(turn, decision)
            return self._advance(turn, None)

    def _advance_approval(self, approved: bool) -> str | TurnPause:
        assert self._active is not None and isinstance(self._active.waiting, ApprovalRequest)
        was_plan = self._active.waiting.kind == "plan"
        outcome = self._advance(self._active, approved)
        if was_plan and approved and self._mode == "plan":
            self._mode = "normal"
            self._save_history()
        return outcome

    def cancel(self) -> bool:
        self.request_cancel()
        with self._turn_lock:
            if self._active is None:
                return False
            self._active.driver.close()
            self._settle_partial(self._active)
            return True

    def _archive_current_history_file(self) -> Path | None:
        if self._history_path is None or not self._history_path.exists():
            return None
        archive = self._history_path.parent / "sessions" / f"session-{self._session_id}.json"
        ensure_private_dir(archive.parent)
        self._history_path.replace(archive)
        return archive

    def list_saved_sessions(self, limit: int = 20) -> list[dict[str, Any]]:
        """List archived sessions for /resume, newest first."""
        if self._history_path is None:
            return []
        sessions_dir = self._history_path.parent / "sessions"
        if not sessions_dir.is_dir():
            return []
        import json

        entries: list[dict[str, Any]] = []
        for path in sessions_dir.glob("session-*.json"):
            try:
                stat = path.stat()
                raw = json.loads(path.read_text(encoding="utf-8"))
                turns = raw.get("turns", []) if isinstance(raw, dict) else raw
                if not isinstance(turns, list) or not turns:
                    continue
                sid = (raw.get("session_id") if isinstance(raw, dict) else None) or path.stem.removeprefix("session-")
                title = ""
                for turn in turns:
                    msgs = turn.get("messages", []) if isinstance(turn, dict) else []
                    first_user = next(
                        (str(m.get("content") or "").strip() for m in msgs if isinstance(m, dict) and m.get("role") == "user" and str(m.get("content") or "").strip()),
                        "",
                    )
                    if first_user:
                        title = " ".join(first_user.split())[:60]
                        break
                entries.append({
                    "session_id": str(sid),
                    "path": path,
                    "title": title or "未命名会话",
                    "turn_count": len(turns),
                    "updated_at": stat.st_mtime,
                    "size_bytes": stat.st_size,
                })
            except (OSError, ValueError, TypeError):
                continue
        entries.sort(key=lambda item: float(item["updated_at"]), reverse=True)
        return entries[: max(1, limit)]

    def restore_session_by_id(self, session_id_prefix: str) -> int:
        """Find and restore a saved (or current) session by full ID or unique prefix."""
        needle = session_id_prefix.strip()
        if not needle:
            raise ValueError("请提供有效的会话 ID。")
        if self._session_id.startswith(needle):
            return sum(len(r.messages) for r in self._history)
        saved = self.list_saved_sessions(limit=200)
        matches = [s for s in saved if str(s["session_id"]).startswith(needle)]
        if not matches:
            raise RuntimeError(f"未找到匹配的会话 ID：{needle}")
        if len(matches) > 1:
            ids = ", ".join(str(m["session_id"])[:8] for m in matches[:5])
            raise RuntimeError(f"会话 ID 前缀不唯一（匹配：{ids}），请输入更长的前缀。")
        return self.restore_session(Path(matches[0]["path"]))

    def restore_session(self, session_path: Path) -> int:
        """Archive the current non-empty session and load the chosen saved session."""
        with self._turn_lock:
            if self._active is not None:
                if self._is_clean_retry_pause():
                    self._active.driver.close()
                    self._settle_partial(self._active)
                else:
                    raise RuntimeError("请先结束当前轮次，再恢复其他会话。")
            sid, turns, mode, compactions = self._load_history(session_path)
            if self._history and self._history_path is not None and self._history_path.exists():
                self._archive_current_history_file()
            self._clear_checkpoint()
            self._session_id = sid
            self._history = turns
            self._mode = mode if mode in SESSION_MODES else "normal"
            self._compactions = compactions
            self._last_context_status = None
            if self._trace_dir is not None or self._history_path is not None:
                target_trace_dir = self._trace_dir if self._trace_dir is not None else self._history_path.parent / "traces"  # type: ignore[union-attr]
                self._trace_logger = SessionTraceLogger(
                    target_trace_dir / _trace_filename(self._session_id),
                    session_id=self._session_id,
                )
            self._save_history()
            return sum(len(r.messages) for r in self._history)

    def new_chat(self) -> str:
        with self._turn_lock:
            if self._active is not None:
                if self._is_clean_retry_pause():
                    self._active.driver.close()
                    self._settle_partial(self._active)
                else:
                    raise RuntimeError("请先结束当前轮次，再开始新聊天。")
            previous_id = self._session_id
            if self._history_path is not None and self._history_path.exists():
                archive = self._history_path.parent / "sessions" / f"session-{previous_id}.json"
                ensure_private_dir(archive.parent)
                self._history_path.replace(archive)
            if self._context is not None:
                self._context.archive_task_state(previous_id)
            self._clear_checkpoint()
            self._session_id, self._history, self._compactions = uuid4().hex, [], []
            self._last_context_status = None
            if self._trace_dir is not None or self._history_path is not None:
                target_trace_dir = self._trace_dir if self._trace_dir is not None else self._history_path.parent / "traces"  # type: ignore[union-attr]
                self._trace_logger = SessionTraceLogger(
                    target_trace_dir / _trace_filename(self._session_id),
                    session_id=self._session_id,
                )
            self._save_history()
            return self._session_id

    def _start_turn(
        self,
        content: str,
        *,
        goal_remaining_rounds: int = 0,
        goal_stall_count: int = 0,
        prev_completed_count: int | None = None,
    ) -> str | TurnPause:
        record = TurnRecord(messages=[{"role": "user", "content": content}])
        if self._trace_logger is not None:
            self._trace_logger.log(
                "turn_start",
                turn_id=record.turn_id,
                mode=self._mode,
                user_input=content,
            )
        if (mem_tool := (self._registry.get("memory_remember") if self._registry else None)) and hasattr(mem_tool, "set_source_ref"):
            mem_tool.set_source_ref(self._session_id, record.turn_id, content)
        token = CancellationToken()
        self._cancel_token = token
        self._active = _ActiveTurn(
            record,
            self._make_driver(record, cancel_token=token),
            goal_remaining_rounds=goal_remaining_rounds,
            cancel_token=token,
            goal_stall_count=goal_stall_count,
            prev_completed_count=prev_completed_count,
        )
        return self._advance(self._active)

    def _advance(self, turn: _ActiveTurn, decision: object = None) -> str | TurnPause:
        self._cancel_token = turn.cancel_token
        if self._lease is not None:
            self._lease.acquire()
        try:
            turn.waiting = turn.driver.send(decision)
            self._save_checkpoint(turn)
            self._release_lease()
            return turn.waiting
        except StopIteration as done:
            reply = done.value
            if self._trace_logger is not None:
                total_in = sum(u.input_tokens or 0 for u in turn.record.usage)
                total_out = sum(u.output_tokens or 0 for u in turn.record.usage)
                self._trace_logger.log(
                    "turn_end",
                    turn_id=turn.record.turn_id,
                    state=turn.record.state,
                    reply=reply,
                    reply_preview=reply[:200] if isinstance(reply, str) else "",
                    model_requests=turn.record.model_requests,
                    total_input_tokens=total_in,
                    total_output_tokens=total_out,
                    duration_ms=round((monotonic() - turn.started_at) * 1000, 2),
                )
                self._trace_logger.write_html_report()
            turn.record.messages.append({"role": "assistant", "content": reply})
            self._history.append(turn.record)
            self._save_history()
            self._clear_checkpoint()
            remaining, self._active, self._cancel_token = turn.goal_remaining_rounds, None, None
            if self._mode == "goal" and remaining > 0 and self._context is not None and not turn.cancel_token.is_cancelled:
                state = self._context.task_state.load()
                if state.has_incomplete_steps:
                    completed_steps = [s for s in state.plan_steps if s.status == "completed"]
                    completed_now = len(completed_steps)
                    failed_blocked = state.failed_or_blocked_steps
                    stalled = turn.prev_completed_count is not None and completed_now <= turn.prev_completed_count
                    next_stall = (turn.goal_stall_count + 1) if stalled else 0
                    needs_replan = bool(failed_blocked) or next_stall >= 2
                    if needs_replan:
                        if state.replan_count >= state.max_replans:
                            return _format_replan_exhausted(reply, state)
                        completed_summary = "、".join(s.title for s in completed_steps) or "无"
                        reason_items = [
                            f"{s.title}（{s.status}{f': {s.note}' if s.note else ''}）"
                            for s in failed_blocked
                        ] or ["连续两轮未取得步骤推进"]
                        reason_text = "；".join(reason_items)
                        prompt = (
                            f"【Goal 模式触发局部 Re-plan】检测到受阻或失败：{reason_text}。"
                            f"已完成步骤：{completed_summary}。"
                            "请保留已完成步骤（preserve_completed=true），分析原因并调用 update_plan（填入 replan_reason）调整未完成步骤后继续推进。"
                        )
                        next_out = self._start_turn(
                            prompt,
                            goal_remaining_rounds=remaining - 1,
                            goal_stall_count=0,
                            prev_completed_count=completed_now,
                        )
                        return f"{reply}\n\n---\n[Goal 自动重规划]\n{next_out}" if isinstance(next_out, str) else next_out
                    next_step = next((s.title for s in state.plan_steps if s.status != "completed"), "完成最终验证")
                    verify = f" 并执行验证命令 `{state.verification_command}`" if state.verification_command else ""
                    prompt = f"【Goal 模式自动推进】当前仍有未完成的计划步骤（下一步：{next_step}）。请继续执行下一步，完成后调用 update_plan 将对应步骤标记为 completed{verify}。"
                    next_out = self._start_turn(
                        prompt,
                        goal_remaining_rounds=remaining - 1,
                        goal_stall_count=next_stall,
                        prev_completed_count=completed_now,
                    )
                    return f"{reply}\n\n---\n[Goal 自动推进]\n{next_out}" if isinstance(next_out, str) else next_out
            return reply
        except (Exception, KeyboardInterrupt):
            self._settle_partial(turn)
            raise

    def _settle_partial(self, turn: _ActiveTurn) -> None:
        messages = turn.record.messages
        results = {m["call_id"] for m in messages if m["role"] == "tool"}
        for call in [c for m in messages for c in m.get("tool_calls", ()) if c.call_id not in results]:
            messages.append({"role": "tool", "content": "[CANCELLED] 本轮已中止，未记录该调用的最终结果。", "call_id": call.call_id})
        if len(messages) > 1:
            messages.append({"role": "assistant", "content": "本轮已中止，工具记录已保留。"})
            self._history.append(turn.record)
            self._save_history()
        self._clear_checkpoint()
        self._active = None
        self._cancel_token = None

    def _assemble_context(self, messages: list[Message], tools: tuple) -> tuple[list[Message], dict]:
        assert self._context is not None
        res = self._context.assemble(messages, tools, mode=self._mode, compactions=tuple(self._compactions))
        if res.new_compaction is not None:
            self._compactions.append(res.new_compaction)
            self._save_history()
        if res.trace.available_input_tokens > 0:
            self._last_context_status = (res.trace.estimated_tokens, res.trace.available_input_tokens)
        return res.messages, {**res.trace.__dict__, "session_id": self._session_id, "_record": self._context.record}

    def _save_checkpoint(self, turn: _ActiveTurn) -> None:
        if self._checkpoint_path is None:
            return
        try:
            p = turn.waiting
            if isinstance(p, ApprovalRequest):
                pdata: dict | None = {"type": "approval", "call": p.call.__dict__, "preview": p.preview, "kind": p.kind, "elevated": p.elevated}
            elif isinstance(p, ClarificationRequest):
                pdata = {"type": "clarification", "call": p.call.__dict__, "question": p.question, "options": list(p.options), "allow_custom": p.allow_custom}
            elif isinstance(p, RetryRequest):
                pdata = {"type": "retry", "message": p.message}
            else:
                pdata = None
            payload = {
                "session_id": self._session_id,
                "mode": self._mode,
                "turn_id": turn.record.turn_id,
                "state": turn.record.state,
                "current_step": turn.record.current_step,
                "retry_count": turn.record.retry_count,
                "model_requests": turn.record.model_requests,
                "goal_remaining_rounds": turn.goal_remaining_rounds,
                "usage": [asdict(u) for u in turn.record.usage],
                "tool_ledger": turn.record.tool_ledger,
                "messages": _serialize_messages(turn.record.messages),
                "pause": pdata,
            }
            write_verified_snapshot(self._checkpoint_path, payload)
        except OSError:
            logging.getLogger(__name__).exception("Unable to persist turn checkpoint")

    def _clear_checkpoint(self) -> None:
        if self._checkpoint_path is not None:
            try:
                bak_path = self._checkpoint_path.with_suffix(self._checkpoint_path.suffix + ".bak")
                with file_lock(self._checkpoint_path):
                    self._checkpoint_path.unlink(missing_ok=True)
                    bak_path.unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).exception("Unable to remove turn checkpoint")
        self._release_lease()

    def _restore_checkpoint(self) -> None:
        if self._checkpoint_path is None:
            return
        raw = read_verified_snapshot(self._checkpoint_path)
        if not isinstance(raw, dict):
            legacy = read_json(self._checkpoint_path, {})
            if isinstance(legacy, dict) and "sha256" not in legacy and "messages" in legacy:
                raw = legacy
            else:
                return
        try:
            usage = [RequestUsage(**u) for u in raw.get("usage", []) if isinstance(u, dict)]
            tool_ledger = dict(raw.get("tool_ledger", {})) if isinstance(raw.get("tool_ledger"), dict) else {}
            pause_raw = raw.get("pause")
            state = str(raw.get("state") or ("paused" if pause_raw else "running"))
            record = TurnRecord(
                _deserialize_messages(raw.get("messages", [])),
                str(raw.get("turn_id") or uuid4().hex),
                usage=usage,
                model_requests=int(raw.get("model_requests", 0)),
                state=state,
                current_step=int(raw.get("current_step", 0)),
                retry_count=int(raw.get("retry_count", 0)),
                tool_ledger=tool_ledger,
            )
            if (saved_mode := str(raw.get("mode", ""))) in SESSION_MODES:
                self._mode = saved_mode
            token = CancellationToken()
            self._cancel_token = token
            if isinstance(pause_raw, dict) and pause_raw.get("type"):
                ptype = pause_raw.get("type")
                if ptype == "approval":
                    waiting: TurnPause = ApprovalRequest(ToolCall(**pause_raw["call"]), str(pause_raw.get("preview", "")), str(pause_raw.get("kind", "tool")), bool(pause_raw.get("elevated", False)))
                elif ptype == "clarification":
                    waiting = ClarificationRequest(ToolCall(**pause_raw["call"]), str(pause_raw.get("question", "")), tuple(str(x) for x in pause_raw.get("options", ())), bool(pause_raw.get("allow_custom", True)))
                elif ptype == "retry":
                    waiting = RetryRequest(str(pause_raw.get("message", "模型请求中断，可重试。")))
                else:
                    return
                driver = self._make_driver(record, resume_pause=waiting, cancel_token=token)
                self._active = _ActiveTurn(
                    record,
                    driver,
                    waiting=next(driver),
                    goal_remaining_rounds=int(raw.get("goal_remaining_rounds", 0)),
                    cancel_token=token,
                )
            elif state == "running":
                if self._lease is not None and not self._lease.is_expired():
                    return
                driver = self._make_driver(record, cancel_token=token)
                self._active = _ActiveTurn(
                    record,
                    driver,
                    waiting=None,
                    goal_remaining_rounds=int(raw.get("goal_remaining_rounds", 0)),
                    cancel_token=token,
                    pending_resume=True,
                )
        except Exception:
            logging.getLogger(__name__).warning("Skipping invalid checkpoint file %s", self._checkpoint_path)

    def _save_history(self) -> None:
        if self._history_path is not None:
            try:
                payload = {
                    "session_id": self._session_id,
                    "mode": self._mode,
                    "turns": [{"turn_id": r.turn_id, "messages": _serialize_messages(r.messages)} for r in self._history],
                    "compactions": [c.to_dict() for c in self._compactions],
                }
                with file_lock(self._history_path):
                    atomic_write_json(self._history_path, payload)
            except OSError:
                logging.getLogger(__name__).exception("Unable to persist session history")

    @staticmethod
    def _load_history(path: Path | None) -> tuple[str, list[TurnRecord], str, list[CompactionNode]]:
        if path is None or not path.exists():
            return uuid4().hex, [], "normal", []
        try:
            import json

            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                sid = raw.get("session_id") or uuid4().hex
                mode = str(raw.get("mode", "normal"))
                turns = raw["turns"]
                raw_compactions = raw.get("compactions") or []
            else:
                sid, mode, turns, raw_compactions = uuid4().hex, "normal", raw, []
            compactions = [
                CompactionNode.from_dict(c) for c in raw_compactions if isinstance(c, dict) and c.get("summary")
            ]
            return (
                sid,
                [TurnRecord(_deserialize_messages(t["messages"]), t.get("turn_id") or uuid4().hex) for t in turns],
                mode,
                compactions,
            )
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise RuntimeError(f"无法恢复会话历史 {path}: {error}") from error


def _format_replan_exhausted(reply: str, state) -> str:
    completed = [s.title for s in state.plan_steps if s.status == "completed"]
    blocked = [
        f"{s.title}（{s.status}{f': {s.note}' if s.note else ''}）"
        for s in state.plan_steps
        if s.status in {"failed", "blocked"}
    ]
    lines = [
        reply,
        "",
        "---",
        f"[Goal 已停止自动推进：已达到最大重规划上限（{state.replan_count}/{state.max_replans}）]",
        f"已完成进度：{'、'.join(completed) if completed else '无'}",
        f"阻塞/失败原因：{'；'.join(blocked) if blocked else '连续多轮未能推进未完成步骤'}",
        "请人工介入排查阻塞项后继续。",
    ]
    return "\n".join(lines)


def _trace_filename(session_id: str) -> str:
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    return f"{stamp}_{session_id[:8]}.jsonl"


def _serialize_messages(messages: list[Message]) -> list[dict]:
    return [{**m, **({"tool_calls": [c.__dict__ for c in m["tool_calls"]]} if m.get("tool_calls") else {})} for m in messages]


def _deserialize_messages(raw_messages: list[dict]) -> list[Message]:
    return [
        {**m, **({"tool_calls": tuple(c if isinstance(c, ToolCall) else ToolCall(**c) for c in m["tool_calls"])} if m.get("tool_calls") else {})}  # type: ignore[misc]
        for m in raw_messages
    ]
