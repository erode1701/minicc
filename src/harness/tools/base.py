"""Shared tool contracts and data passed through the agent loop."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
import json
from threading import Event
from typing import Protocol


class ToolFailure(Exception):
    """Expected, safe-to-return failure from a tool operation."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class ToolTimeout(Exception):
    def __init__(self, code: str = "TOOL_TIMEOUT", message: str = "工具执行超时，已停止该操作。") -> None:
        super().__init__(message)
        self.code = code


class ToolCancelled(Exception):
    """Raised when a running tool or turn is cooperatively cancelled."""

    def __init__(self, code: str = "TOOL_CANCELLED", message: str = "操作已取消。") -> None:
        super().__init__(message)
        self.code = code


class CancellationToken:
    """Thread-safe cooperative cancellation primitive."""

    def __init__(self) -> None:
        self._event = Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise ToolCancelled()


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    content: str
    error_code: str | None = None

    def model_content(self) -> str:
        return f"[{self.error_code}] {self.content}" if self.error_code else self.content


class ApprovalAction(Protocol):
    @property
    def preview(self) -> str: ...

    def execute(self, checkpoint: Callable[[], None]) -> str: ...


@dataclass(frozen=True)
class ApprovalSpec:
    preview: str
    run: Callable[[Callable[[], None]], str]
    kind: str = "tool"
    elevated: bool = False

    def execute(self, checkpoint: Callable[[], None]) -> str:
        return self.run(checkpoint)


class BaseTool(ABC):
    name: str
    description: str
    parameters: dict
    requires_approval: bool = False
    read_only: bool = False
    idempotent: bool = False
    timeout_seconds: float | None = 30.0

    @abstractmethod
    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        """Run validated arguments and check long operations with checkpoint."""

    def approval(self, arguments: dict, checkpoint: Callable[[], None]) -> ApprovalAction | None:
        return None


def tool_definitions(tools: tuple[BaseTool, ...]) -> list[dict]:
    return [
        {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
        for t in tools
    ]


def schema_size(tools: tuple[BaseTool, ...]) -> int:
    return len(json.dumps(tool_definitions(tools), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
