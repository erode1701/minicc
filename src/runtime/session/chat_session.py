"""Session lifecycle, runtime modes (Normal / Plan / Goal), HITL pauses, and checkpoint resume."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
from pathlib import Path
from threading import Lock
from uuid import uuid4

from src.adapters.storage.json_file import atomic_write_json, ensure_private_dir, file_lock, read_json
from src.harness.agent_loop.run_turn import (
    ApprovalRequest,
    ClarificationRequest,
    Complete,
    Message,
    RetryRequest,
    TurnDriver,
    TurnLimits,
    TurnPause,
    TurnRecord,
    run_turn,
)
from src.harness.context.assembler import ContextAssembler
from src.harness.tools.base import ToolCall, ToolResult
from src.harness.tools.registry import ToolRegistry

SESSION_MODES = {"normal", "plan", "goal"}


@dataclass
class _ActiveTurn:
    record: TurnRecord
    driver: TurnDriver
    waiting: TurnPause | None = None
    goal_remaining_rounds: int = 0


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
    ) -> None:
        if mode not in SESSION_MODES:
            raise ValueError(f"运行模式必须是 {', '.join(sorted(SESSION_MODES))}。")
        self._complete, self._registry, self._limits = complete, registry, limits
        self._on_tool_start, self._on_tool_result, self._context = on_tool_start, on_tool_result, context
        self._history_path = history_path
        self._checkpoint_path = checkpoint_path or (history_path.parent / "checkpoint.json" if history_path else None)
        self._approval_policy: Callable[[], str] | None = None
        self._max_goal_rounds = max(1, max_goal_rounds)
        self._session_id, self._history, loaded_mode = self._load_history(history_path)
        self._mode = loaded_mode if (loaded_mode in SESSION_MODES and mode == "normal") else mode
        self._active: _ActiveTurn | None = None
        self._turn_lock = Lock()
        self._restore_checkpoint()

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def registry(self) -> ToolRegistry | None:
        return self._registry

    @property
    def has_pending_checkpoint(self) -> bool:
        return self._active is not None and self._active.waiting is not None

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
            if self._active is not None:
                raise RuntimeError("请先完成当前轮次，或用 /cancel 结束本轮。")
            self._complete = complete

    def get_model(self) -> Complete:
        return self._complete

    def set_tool_observer(self, observer: Callable[[ToolCall, dict], None] | None) -> None:
        with self._turn_lock:
            self._on_tool_start = observer

    def set_tool_result_observer(self, observer: Callable[[ToolCall, ToolResult], None] | None) -> None:
        with self._turn_lock:
            self._on_tool_result = observer

    def set_approval_policy(self, policy: Callable[[], str] | None) -> None:
        with self._turn_lock:
            self._approval_policy = policy

    def get_approval_policy(self) -> Callable[[], str] | None:
        return self._approval_policy

    def _make_driver(self, record: TurnRecord, *, resume_pause: TurnPause | None = None) -> TurnDriver:
        return run_turn(
            [{**m, "_source_turn_id": r.turn_id} for r in self._history for m in r.messages],
            record,
            lambda msgs, tools, timeout: self._complete(msgs, tools, timeout),
            self._registry,
            self._limits,
            lambda call, args: self._on_tool_start(call, args) if self._on_tool_start else None,
            lambda call, res: self._on_tool_result(call, res) if self._on_tool_result else None,
            self._assemble_context if self._context is not None else None,
            lambda: self._approval_policy() if self._approval_policy is not None else "ask",
            mode=self._mode,
            resume_pause=resume_pause,
        )

    def send(self, content: str) -> str | TurnPause:
        if not content.strip():
            raise ValueError("请输入消息。")
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError("请等当前回复结束。")
        try:
            if self._active is not None:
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
            if (turn := self._active) is None or turn.waiting is None:
                raise RuntimeError("当前没有可恢复的挂起轮次。")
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
        with self._turn_lock:
            if self._active is None:
                return False
            self._active.driver.close()
            self._settle_partial(self._active)
            return True

    def new_chat(self) -> str:
        with self._turn_lock:
            if self._active is not None:
                raise RuntimeError("请先结束当前轮次，再开始新聊天。")
            previous_id = self._session_id
            if self._history_path is not None and self._history_path.exists():
                archive = self._history_path.parent / "sessions" / f"session-{previous_id}.json"
                ensure_private_dir(archive.parent)
                self._history_path.replace(archive)
            if self._context is not None:
                self._context.archive_task_state(previous_id)
            self._clear_checkpoint()
            self._session_id, self._history = uuid4().hex, []
            self._save_history()
            return self._session_id

    def _start_turn(self, content: str, *, goal_remaining_rounds: int = 0) -> str | TurnPause:
        record = TurnRecord(messages=[{"role": "user", "content": content}])
        if (mem_tool := (self._registry.get("memory_remember") if self._registry else None)) and hasattr(mem_tool, "set_source_ref"):
            mem_tool.set_source_ref(self._session_id, record.turn_id, content)
        self._active = _ActiveTurn(record, self._make_driver(record), goal_remaining_rounds=goal_remaining_rounds)
        return self._advance(self._active)

    def _advance(self, turn: _ActiveTurn, decision: object = None) -> str | TurnPause:
        try:
            turn.waiting = turn.driver.send(decision)
            self._save_checkpoint(turn)
            return turn.waiting
        except StopIteration as done:
            reply = done.value
            turn.record.messages.append({"role": "assistant", "content": reply})
            self._history.append(turn.record)
            self._save_history()
            self._clear_checkpoint()
            remaining, self._active = turn.goal_remaining_rounds, None
            if self._mode == "goal" and remaining > 0 and self._context is not None:
                state = self._context.task_state.load()
                if state.has_incomplete_steps:
                    next_step = next((s.title for s in state.plan_steps if s.status != "completed"), "完成最终验证")
                    verify = f" 并执行验证命令 `{state.verification_command}`" if state.verification_command else ""
                    prompt = f"【Goal 模式自动推进】当前仍有未完成的计划步骤（下一步：{next_step}）。请继续执行下一步，完成后调用 update_plan 将对应步骤标记为 completed{verify}。"
                    next_out = self._start_turn(prompt, goal_remaining_rounds=remaining - 1)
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

    def _assemble_context(self, messages: list[Message], tools: tuple) -> tuple[list[Message], dict]:
        assert self._context is not None
        res = self._context.assemble(messages, tools, mode=self._mode)
        return res.messages, {**res.trace.__dict__, "session_id": self._session_id, "_record": self._context.record}

    def _save_checkpoint(self, turn: _ActiveTurn) -> None:
        if self._checkpoint_path is None or (p := turn.waiting) is None:
            return
        try:
            if isinstance(p, ApprovalRequest):
                pdata = {"type": "approval", "call": p.call.__dict__, "preview": p.preview, "kind": p.kind, "elevated": p.elevated}
            elif isinstance(p, ClarificationRequest):
                pdata = {"type": "clarification", "call": p.call.__dict__, "question": p.question, "options": list(p.options), "allow_custom": p.allow_custom}
            else:
                pdata = {"type": "retry", "message": p.message}
            payload = {
                "session_id": self._session_id, "mode": self._mode, "turn_id": turn.record.turn_id,
                "model_requests": turn.record.model_requests, "goal_remaining_rounds": turn.goal_remaining_rounds,
                "messages": _serialize_messages(turn.record.messages), "pause": pdata,
            }
            with file_lock(self._checkpoint_path):
                atomic_write_json(self._checkpoint_path, payload)
        except OSError:
            logging.getLogger(__name__).exception("Unable to persist turn checkpoint")

    def _clear_checkpoint(self) -> None:
        if self._checkpoint_path is not None:
            try:
                with file_lock(self._checkpoint_path):
                    self._checkpoint_path.unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).exception("Unable to remove turn checkpoint")

    def _restore_checkpoint(self) -> None:
        if self._checkpoint_path is None or not self._checkpoint_path.exists():
            return
        raw = read_json(self._checkpoint_path, {})
        if not raw:
            return
        try:
            record = TurnRecord(_deserialize_messages(raw.get("messages", [])), str(raw.get("turn_id") or uuid4().hex), model_requests=int(raw.get("model_requests", 0)))
            p, ptype = raw.get("pause", {}), raw.get("pause", {}).get("type")
            if ptype == "approval":
                waiting: TurnPause = ApprovalRequest(ToolCall(**p["call"]), str(p.get("preview", "")), str(p.get("kind", "tool")), bool(p.get("elevated", False)))
            elif ptype == "clarification":
                waiting = ClarificationRequest(ToolCall(**p["call"]), str(p.get("question", "")), tuple(str(x) for x in p.get("options", ())), bool(p.get("allow_custom", True)))
            elif ptype == "retry":
                waiting = RetryRequest(str(p.get("message", "模型请求中断，可重试。")))
            else:
                return
            if (saved_mode := str(raw.get("mode", ""))) in SESSION_MODES:
                self._mode = saved_mode
            driver = self._make_driver(record, resume_pause=waiting)
            self._active = _ActiveTurn(record, driver, waiting=next(driver), goal_remaining_rounds=int(raw.get("goal_remaining_rounds", 0)))
        except Exception:
            logging.getLogger(__name__).warning("Skipping invalid checkpoint file %s", self._checkpoint_path)

    def _save_history(self) -> None:
        if self._history_path is not None:
            try:
                payload = {"session_id": self._session_id, "mode": self._mode, "turns": [{"turn_id": r.turn_id, "messages": _serialize_messages(r.messages)} for r in self._history]}
                with file_lock(self._history_path):
                    atomic_write_json(self._history_path, payload)
            except OSError:
                logging.getLogger(__name__).exception("Unable to persist session history")

    @staticmethod
    def _load_history(path: Path | None) -> tuple[str, list[TurnRecord], str]:
        if path is None or not path.exists():
            return uuid4().hex, [], "normal"
        try:
            import json

            raw = json.loads(path.read_text(encoding="utf-8"))
            sid, mode, turns = (raw.get("session_id") or uuid4().hex, str(raw.get("mode", "normal")), raw["turns"]) if isinstance(raw, dict) else (uuid4().hex, "normal", raw)
            return sid, [TurnRecord(_deserialize_messages(t["messages"]), t.get("turn_id") or uuid4().hex) for t in turns], mode
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise RuntimeError(f"无法恢复会话历史 {path}: {error}") from error


def _serialize_messages(messages: list[Message]) -> list[dict]:
    return [{**m, **({"tool_calls": [c.__dict__ for c in m["tool_calls"]]} if m.get("tool_calls") else {})} for m in messages]


def _deserialize_messages(raw_messages: list[dict]) -> list[Message]:
    return [
        {**m, **({"tool_calls": tuple(c if isinstance(c, ToolCall) else ToolCall(**c) for c in m["tool_calls"])} if m.get("tool_calls") else {})}  # type: ignore[misc]
        for m in raw_messages
    ]
