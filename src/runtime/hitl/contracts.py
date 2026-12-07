"""Human-in-the-loop (HITL) tools for structured clarification (ask_user) and plan management (update_plan)."""

from __future__ import annotations

from collections.abc import Callable

from src.harness.tools.base import ApprovalAction, ApprovalSpec, BaseTool, ToolFailure
from src.harness.tools.executor import ClarificationPause
from src.runtime.task.state import PLAN_STEP_STATUSES, TaskStateStore


class AskUserTool(BaseTool):
    name = "ask_user"
    description = (
        "Ask the user a clarifying question with 2-4 choices when key requirements are ambiguous and "
        "guessing would risk doing the wrong work."
    )
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "question": {"type": "string", "minLength": 2, "maxLength": 1000},
            "options": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 300}, "maxItems": 6},
            "allow_custom": {"type": "boolean", "default": True},
        },
        "required": ["question"],
        "additionalProperties": False,
    }

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        checkpoint()
        options = tuple(str(opt).strip() for opt in arguments.get("options", ()) if str(opt).strip())
        raise ClarificationPause(arguments["question"].strip(), options, bool(arguments.get("allow_custom", True)))


class UpdatePlanTool(BaseTool):
    name = "update_plan"
    description = (
        "Create or update the structured task plan (goal, ordered steps with pending/in_progress/completed/failed/blocked status, "
        "optional note/replan_reason/preserve_completed, and optional verification command). "
        "Set submit_for_approval=true in Plan mode when ready for user review."
    )
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "goal": {"type": "string", "minLength": 1, "maxLength": 1000},
            "steps": {
                "type": "array",
                "minItems": 1,
                "maxItems": 20,
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "minLength": 1, "maxLength": 300},
                        "status": {"type": "string", "enum": sorted(PLAN_STEP_STATUSES)},
                        "note": {"type": "string", "maxLength": 500},
                    },
                    "required": ["title", "status"],
                    "additionalProperties": False,
                },
            },
            "verification_command": {"type": "string", "maxLength": 500},
            "submit_for_approval": {"type": "boolean", "default": False},
            "replan_reason": {"type": "string", "maxLength": 500},
            "preserve_completed": {"type": "boolean", "default": True},
        },
        "required": ["steps"],
        "additionalProperties": False,
    }

    def __init__(self, store: TaskStateStore) -> None:
        self.store = store

    def approval(self, arguments: dict, checkpoint: Callable[[], None]) -> ApprovalAction | None:
        checkpoint()
        if not arguments.get("submit_for_approval", False):
            return None
        goal, steps, verify = arguments.get("goal"), arguments["steps"], arguments.get("verification_command")
        replan_reason = str(arguments.get("replan_reason") or "")
        preserve_completed = bool(arguments.get("preserve_completed", True))
        lines = ["【实施计划确认】", *([f"目标：{goal}"] if goal else []), "步骤："]
        lines.extend(
            f"  {i}. [{s['status']}] {s['title']}" + (f"（{s['note']}）" if s.get("note") else "")
            for i, s in enumerate(steps, 1)
        )
        if verify:
            lines.append(f"验证命令：{verify}")

        def approve_plan(cp: Callable[[], None]) -> str:
            cp()
            state = self.store.update_plan(
                goal=goal,
                steps=steps,
                verification_command=verify,
                plan_approved=True,
                replan_reason=replan_reason,
                preserve_completed=preserve_completed,
            )
            return _format_plan_summary(state, approved=True)

        return ApprovalSpec(preview="\n".join(lines), run=approve_plan, kind="plan")

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        checkpoint()
        try:
            state = self.store.update_plan(
                goal=arguments.get("goal"),
                steps=arguments["steps"],
                verification_command=arguments.get("verification_command"),
                replan_reason=str(arguments.get("replan_reason") or ""),
                preserve_completed=bool(arguments.get("preserve_completed", True)),
            )
        except ValueError as error:
            raise ToolFailure("INVALID_PLAN", str(error)) from error
        return _format_plan_summary(state, approved=state.plan_approved)


def _format_plan_summary(state, *, approved: bool) -> str:
    lines = [f"任务计划{'已获批' if approved else '已更新'}（目标：{state.goal or '未指定'}）："]
    lines.extend(
        f"{i}. [{s.status}] {s.title}" + (f"（{s.note}）" if getattr(s, "note", "") else "")
        for i, s in enumerate(state.plan_steps, 1)
    )
    if state.verification_command:
        lines.append(f"验证命令：{state.verification_command}")
    return "\n".join(lines)
