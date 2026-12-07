"""Persisted task, goal, and plan state kept separate from chat history."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path

from src.adapters.storage.json_file import (
    StateVersionConflictError,
    atomic_write_json,
    cas_write_json,
    file_lock,
)

PLAN_STEP_STATUSES = {"pending", "in_progress", "completed", "failed", "blocked"}


@dataclass
class PlanStep:
    title: str
    status: str = "pending"
    note: str = ""

    def __post_init__(self) -> None:
        self.title = self.title.strip()
        self.note = self.note.strip()
        if not self.title:
            raise ValueError("计划步骤标题不能为空。")
        if self.status not in PLAN_STEP_STATUSES:
            raise ValueError(f"计划步骤状态必须是 {', '.join(sorted(PLAN_STEP_STATUSES))}。")


@dataclass
class TaskState:
    goal: str = ""
    requirements: list[str] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    progress: list[str] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    plan_steps: list[PlanStep] = field(default_factory=list)
    verification_command: str = ""
    plan_approved: bool = False
    updated_at: str = ""
    version: int = 0
    replan_count: int = 0
    max_replans: int = 3
    replan_history: list[str] = field(default_factory=list)

    @property
    def has_incomplete_steps(self) -> bool:
        return bool(self.plan_steps) and any(step.status != "completed" for step in self.plan_steps)

    @property
    def failed_or_blocked_steps(self) -> list[PlanStep]:
        return [step for step in self.plan_steps if step.status in {"failed", "blocked"}]


class TaskStateStore:
    _FIELDS = {"requirement": "requirements", "decision": "decisions", "progress": "progress", "open": "open_questions"}

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> TaskState:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return TaskState()
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(f"无法读取任务状态 {self.path}: {error}") from error
        if not isinstance(data, dict):
            raise RuntimeError(f"任务状态格式无效：{self.path}")
        try:
            raw_steps = data.get("plan_steps", [])
            steps = [
                PlanStep(
                    title=i["title"],
                    status=i.get("status", "pending"),
                    note=str(i.get("note", "")),
                )
                if isinstance(i, dict)
                else PlanStep(title=str(i))
                for i in (raw_steps if isinstance(raw_steps, list) else [])
            ]
            return TaskState(
                goal=str(data.get("goal", "")),
                requirements=list(data.get("requirements", [])),
                decisions=list(data.get("decisions", [])),
                progress=list(data.get("progress", [])),
                open_questions=list(data.get("open_questions", [])),
                plan_steps=steps,
                verification_command=str(data.get("verification_command", "")),
                plan_approved=bool(data.get("plan_approved", False)),
                updated_at=str(data.get("updated_at", "")),
                version=int(data.get("version", 0)),
                replan_count=int(data.get("replan_count", 0)),
                max_replans=max(1, int(data.get("max_replans", 3))),
                replan_history=[str(item) for item in data.get("replan_history", []) if str(item).strip()],
            )
        except (TypeError, KeyError, ValueError) as error:
            raise RuntimeError(f"任务状态格式无效：{self.path}") from error

    def save(self, state: TaskState, *, expected_version: int | None = None) -> TaskState:
        state.updated_at = datetime.now(timezone.utc).isoformat()
        written = cas_write_json(self.path, asdict(state), expected_version=expected_version)
        state.version = int(written["version"])
        return state

    def set_goal(self, goal: str, *, verification_command: str | None = None) -> TaskState:
        return self.update_plan(goal=goal, verification_command=verification_command)

    def update_plan(
        self,
        *,
        goal: str | None = None,
        steps: list[dict] | None = None,
        verification_command: str | None = None,
        plan_approved: bool | None = None,
        replan_reason: str = "",
        preserve_completed: bool = True,
        expected_version: int | None = None,
    ) -> TaskState:
        with file_lock(self.path):
            state = self.load()
            if expected_version is not None and state.version != expected_version:
                raise StateVersionConflictError(
                    f"任务状态版本冲突：期望版本 {expected_version}，当前版本 {state.version}。"
                )
            if goal is not None and goal.strip():
                state.goal = goal.strip()
            if steps is not None:
                incoming = [
                    PlanStep(
                        title=str(i.get("title", "")),
                        status=str(i.get("status", "pending")),
                        note=str(i.get("note", "")),
                    )
                    for i in steps
                ]
                if preserve_completed and state.plan_steps:
                    completed_prev = [s for s in state.plan_steps if s.status == "completed"]
                    completed_map = {s.title: s for s in completed_prev}
                    seen_titles: set[str] = set()
                    merged: list[PlanStep] = []
                    for step in incoming:
                        seen_titles.add(step.title)
                        if step.title in completed_map and step.status != "completed":
                            prev = completed_map[step.title]
                            merged.append(PlanStep(title=step.title, status="completed", note=step.note or prev.note))
                        else:
                            merged.append(step)
                    preserved_missing = [s for s in completed_prev if s.title not in seen_titles]
                    state.plan_steps = [*preserved_missing, *merged]
                else:
                    state.plan_steps = incoming
            if verification_command is not None:
                state.verification_command = verification_command.strip()
            if plan_approved is not None:
                state.plan_approved = bool(plan_approved)
            reason = replan_reason.strip()
            if reason:
                state.replan_count += 1
                state.replan_history.append(reason)
            return self._save_unlocked(state)

    def add(self, kind: str, text: str) -> TaskState:
        field_name = self._FIELDS.get(kind)
        if field_name is None or not text.strip():
            raise ValueError("请提供 requirement、decision、progress、open 类型及内容。")
        with file_lock(self.path):
            state = self.load()
            getattr(state, field_name).append(text.strip())
            return self._save_unlocked(state)

    def clear(self) -> None:
        with file_lock(self.path):
            self.path.unlink(missing_ok=True)

    def _save_unlocked(self, state: TaskState) -> TaskState:
        state.version += 1
        state.updated_at = datetime.now(timezone.utc).isoformat()
        atomic_write_json(self.path, asdict(state))
        return state
