"""Tool registration, mode-aware lookup, and persistent enable/disable controls."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from src.adapters.storage.json_file import load_disabled, save_disabled
from src.harness.tools.base import BaseTool

_PLAN_ALLOWED_NAMES = {"update_plan", "ask_user", "delegate_subagent"}


class ToolRegistry:
    """Keep tools in stable registration order, manage enabled/disabled state, and look them up by name."""

    def __init__(self, tools: Iterable[BaseTool] = (), *, state_path: Path | None = None) -> None:
        self._tools: dict[str, BaseTool] = {}
        self._state_path = state_path
        self._disabled: set[str] = load_disabled(state_path)
        for tool in tools:
            self.register(tool)

    def bind_state_path(self, state_path: Path) -> None:
        self._state_path = state_path
        self._disabled = load_disabled(state_path)

    def register(self, tool: BaseTool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Duplicate tool name: {tool.name!r}")
        self._tools[tool.name] = tool

    def unregister(self, name: str) -> bool:
        return self._tools.pop(name, None) is not None

    def get(self, name: str, *, include_disabled: bool = False) -> BaseTool | None:
        tool = self._tools.get(name)
        if tool is None or (not include_disabled and name in self._disabled):
            return None
        return tool

    def is_enabled(self, name: str) -> bool:
        return name in self._tools and name not in self._disabled

    def set_enabled(self, name: str, enabled: bool) -> bool:
        if name not in self._tools:
            return False
        self._disabled.discard(name) if enabled else self._disabled.add(name)
        save_disabled(self._state_path, self._disabled)
        return True

    def toggle(self, name: str) -> bool | None:
        if name not in self._tools:
            return None
        new_state = not self.is_enabled(name)
        self.set_enabled(name, new_state)
        return new_state

    def all_registered(self) -> tuple[tuple[BaseTool, bool], ...]:
        return tuple((tool, tool.name not in self._disabled) for tool in self._tools.values())

    def all(self, *, mode: str = "normal") -> tuple[BaseTool, ...]:
        tools = tuple(tool for tool in self._tools.values() if tool.name not in self._disabled)
        if mode == "plan":
            return tuple(t for t in tools if getattr(t, "read_only", False) or t.name in _PLAN_ALLOWED_NAMES)
        return tools
