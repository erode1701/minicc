"""Tool definition/argument validation, schema budget filtering, and execution boundary."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
import inspect
import json
import logging
import math
import os
from pathlib import Path
import re
from time import monotonic, sleep
from uuid import uuid4

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from src.harness.tools.base import (
    BaseTool,
    CancellationToken,
    ToolCall,
    ToolCancelled,
    ToolFailure,
    ToolResult,
    ToolTimeout,
    schema_size,
)

logger = logging.getLogger(__name__)
_MAX_RESULT_CHARS = 8_000
_MAX_ARGUMENT_BYTES = 64 * 1024
_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SAFE_FILENAME = re.compile(r"[^A-Za-z0-9_.-]+")
_ERROR_LINE_RE = re.compile(r"(traceback|error|exception|failed|assert|fatal|panic|errno)", re.IGNORECASE)
_WRITE_STATE_CHECK_GUIDANCE = "\n[未自动重试写操作，请先核查目标状态或人工确认后再决定是否重试。]"


@dataclass
class PendingApproval:
    call: ToolCall
    preview: str
    _run: Callable[[Callable[[], None]], str] = field(repr=False)
    _arguments: dict = field(default_factory=dict, repr=False)
    _on_start: Callable[[ToolCall, dict], None] | None = field(default=None, repr=False)
    kind: str = "tool"
    elevated: bool = False
    _read_only: bool = field(default=False, repr=False)
    _timeout_seconds: float | None = field(default=30.0, repr=False)
    _resolved: bool = field(default=False, init=False, repr=False)


@dataclass
class PendingClarification:
    call: ToolCall
    question: str
    options: tuple[str, ...]
    allow_custom: bool = True
    _resolved: bool = field(default=False, init=False, repr=False)


class ClarificationPause(Exception):
    """Raised by ask_user tool to pause the loop for human clarification."""

    def __init__(self, question: str, options: tuple[str, ...] = (), allow_custom: bool = True) -> None:
        super().__init__(question)
        self.question = question
        self.options = options
        self.allow_custom = allow_custom


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate object key")
        result[key] = value
    return result


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number


def _check_references(value: object) -> None:
    if isinstance(value, dict):
        for key, inner in value.items():
            if key in {"$ref", "$dynamicRef", "$recursiveRef"} and (
                not isinstance(inner, str) or not inner.startswith("#")
            ):
                raise ToolFailure("INVALID_TOOL_DEFINITION", "Tool schemas may only reference local definitions.")
            _check_references(inner)
    elif isinstance(value, list):
        for inner in value:
            _check_references(inner)


def _validated_tool(tool: BaseTool) -> Draft202012Validator:
    name, desc, params = getattr(tool, "name", None), getattr(tool, "description", None), getattr(tool, "parameters", None)
    if not isinstance(name, str) or _TOOL_NAME.fullmatch(name) is None:
        raise ToolFailure("INVALID_TOOL_DEFINITION", "Tool name must match [A-Za-z0-9_-]{1,64}.")
    if not isinstance(desc, str) or not desc.strip():
        raise ToolFailure("INVALID_TOOL_DEFINITION", "Tool description must be a non-empty string.")
    if not isinstance(params, dict) or params.get("type") != "object":
        raise ToolFailure("INVALID_TOOL_DEFINITION", "Tool argument schema must be a JSON object schema.")
    try:
        json.dumps(params, ensure_ascii=False, allow_nan=False)
        _check_references(params)
        Draft202012Validator.check_schema(params)
        return Draft202012Validator(params, format_checker=FormatChecker())
    except ToolFailure:
        raise
    except (TypeError, ValueError, SchemaError, RecursionError) as error:
        raise ToolFailure("INVALID_TOOL_DEFINITION", "Tool argument schema is invalid.") from error


def _parse_strict_json(raw: str) -> object:
    if not isinstance(raw, str):
        raise ToolFailure("INVALID_JSON", "Provide tool arguments as a JSON object.")
    if len(raw.encode("utf-8")) > _MAX_ARGUMENT_BYTES:
        raise ToolFailure("ARGUMENTS_TOO_LARGE", "Tool arguments exceed 64 KiB.")
    try:
        return json.loads(raw, object_pairs_hook=_unique_object, parse_float=_finite_float, parse_constant=_finite_float)
    except (TypeError, ValueError, RecursionError, UnicodeError) as error:
        raise ToolFailure("INVALID_JSON", "Provide valid JSON without repeated keys or non-finite numbers.") from error


def _validate_arguments(raw: str, tool: BaseTool, validator: Draft202012Validator) -> dict:
    arguments = _parse_strict_json(raw)
    if not isinstance(arguments, dict):
        raise ToolFailure("INVALID_ARGUMENTS", "Provide tool arguments as a JSON object.")
    try:
        validator.validate(arguments)
    except ValidationError as error:
        field_name = next(iter(error.path), None)
        label = f"Field {field_name!r}" if field_name in tool.parameters.get("properties", {}) else "Tool arguments"
        message = f"{label} failed schema rule {error.validator!r}."
        if error.validator == "required" and not error.path:
            missing = [name for name in error.validator_value if name not in arguments]
            if missing:
                message = "Missing required field: " + ", ".join(missing)
        elif error.validator == "type":
            expected = (
                " or ".join(str(t) for t in error.validator_value)
                if isinstance(error.validator_value, list)
                else str(error.validator_value)
            )
            message = f"{label} expected type {expected}."
        elif error.validator == "enum" and isinstance(error.validator_value, list):
            allowed = ", ".join(repr(v) for v in error.validator_value[:10])
            message = f"{label} must be one of: {allowed}."
        elif error.validator == "additionalProperties" and isinstance(error.instance, dict):
            defined = set(error.schema.get("properties", ())) if isinstance(error.schema, dict) else set()
            extra = sorted(str(k) for k in error.instance if k not in defined)
            if extra:
                message = f"{label} has unexpected field(s): {', '.join(extra)}."
        raise ToolFailure("INVALID_ARGUMENTS", message[:400]) from error
    except Exception as error:
        raise ToolFailure("INVALID_TOOL_DEFINITION", "Tool argument schema could not be resolved.") from error
    return arguments


def fingerprint_arguments(raw: str) -> str:
    if not isinstance(raw, str):
        return repr(raw)
    try:
        value = _parse_strict_json(raw)
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ToolFailure, TypeError, ValueError, RecursionError, UnicodeError):
        return raw


def _failure(call: ToolCall, error: Exception, *, suffix: str = "") -> ToolResult:
    if isinstance(error, (ToolFailure, ToolTimeout, ToolCancelled)):
        text = f"{error}{suffix}"
        if len(text) > _MAX_RESULT_CHARS:
            text = text[: _MAX_RESULT_CHARS - len(suffix)] + suffix
        return ToolResult(call.call_id, text, error.code)
    return ToolResult(call.call_id, "工具执行失败。请检查参数或换一种做法。", "TOOL_ERROR")


def _spill_artifact(artifact_dir: Path, call_id: str, content: str) -> Path | None:
    try:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        safe_id = _SAFE_FILENAME.sub("_", call_id).strip("._") or "output"
        target = artifact_dir / f"{safe_id}.log"
        tmp = artifact_dir / f".{safe_id}.{uuid4().hex}.tmp"
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, target)
        return target
    except OSError as error:
        logger.warning("Failed to spill oversized tool output for %s: %s", call_id, error)
        return None


def _invoke_summarizer(summarizer: Callable[..., str], call: ToolCall, content: str) -> str:
    params = list(inspect.signature(summarizer).parameters.values())
    positional = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    if len(positional) >= 3 or (has_varargs and len(positional) > 1):
        return summarizer(call.name, call.call_id, content)
    return summarizer(content)


def _format_oversized_result(
    call: ToolCall,
    content: str,
    *,
    artifact_dir: Path | None,
    result_summarizer: Callable[..., str] | None,
) -> str:
    artifact_path = _spill_artifact(artifact_dir, call.call_id, content) if artifact_dir is not None else None
    lines = content.splitlines()
    total_lines = len(lines)
    total_chars = len(content)
    header = f"[输出已截断：共 {total_lines} 行 / {total_chars} 字符]"
    path_line = f"[完整原文已落盘：{artifact_path}]" if artifact_path is not None else ""

    if result_summarizer is not None:
        try:
            custom = _invoke_summarizer(result_summarizer, call, content)
            if isinstance(custom, str) and custom.strip():
                meta = "\n".join(part for part in (header, path_line) if part)
                budget = _MAX_RESULT_CHARS - len(meta) - 2
                body = custom.strip()
                if len(body) > budget:
                    body = body[: max(0, budget - 3)] + "..."
                return f"{meta}\n\n{body}"
        except Exception as error:
            logger.warning("result_summarizer failed for %s: %s", call.name, error)

    head_count = min(20, total_lines)
    tail_count = min(20, max(0, total_lines - head_count))
    head_text = "\n".join(lines[:head_count])[:2_000]
    tail_start = max(head_count, total_lines - tail_count)
    tail_text = "\n".join(lines[tail_start:])[-2_000:] if tail_count else ""

    middle_lines = lines[head_count:tail_start]
    error_snippets: list[str] = []
    for idx, line in enumerate(middle_lines, start=head_count + 1):
        if _ERROR_LINE_RE.search(line):
            error_snippets.append(f"L{idx}: {line}")
            if sum(len(s) + 1 for s in error_snippets) >= 2_000:
                break
    error_text = "\n".join(error_snippets)[:2_000]

    sections = [part for part in (header, path_line) if part]
    if head_text:
        sections.append(f"--- 首部摘录 ---\n{head_text}")
    if error_text:
        sections.append(f"--- 关键错误行 ---\n{error_text}")
    if tail_text:
        sections.append(f"--- 尾部摘录 ---\n{tail_text}")
    summary = "\n\n".join(sections)
    if len(summary) <= _MAX_RESULT_CHARS:
        return summary
    reserve = len(header) + len(path_line) + 32
    return f"{header}\n{path_line}\n{summary[len(header):_MAX_RESULT_CHARS - reserve]}".strip()[:_MAX_RESULT_CHARS]


class ToolExecutor:
    def __init__(
        self,
        on_tool_start: Callable[[ToolCall, dict], None] | None = None,
        *,
        artifact_dir: Path | None = None,
        result_summarizer: Callable[..., str] | None = None,
        max_read_retries: int = 2,
        read_retry_base_delay: float = 0.25,
    ) -> None:
        self._on_tool_start = on_tool_start
        self._artifact_dir = Path(artifact_dir) if artifact_dir is not None else None
        self._result_summarizer = result_summarizer
        self._max_read_retries = max(0, int(max_read_retries))
        self._read_retry_base_delay = max(0.0, float(read_retry_base_delay))

    def offered_tools(self, tools: tuple[BaseTool, ...], *, schema_byte_limit: int = 8_192) -> tuple[BaseTool, ...]:
        if isinstance(schema_byte_limit, bool) or not isinstance(schema_byte_limit, int) or schema_byte_limit < 1:
            raise ValueError("schema_byte_limit must be a positive integer.")
        visible: list[BaseTool] = []
        for tool in tools:
            try:
                _validated_tool(tool)
                if schema_size((*visible, tool)) <= schema_byte_limit:
                    visible.append(tool)
            except (ToolFailure, TypeError, ValueError, RecursionError):
                continue
        return tuple(visible)

    def execute(
        self,
        call: ToolCall,
        offered: tuple[BaseTool, ...],
        checkpoint: Callable[[], None],
        *,
        cancel_token: CancellationToken | None = None,
    ) -> ToolResult | PendingApproval | PendingClarification:
        try:
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            checkpoint()
            tool = next((candidate for candidate in offered if candidate.name == call.name), None)
            if tool is None:
                raise ToolFailure("TOOL_NOT_OFFERED", "This tool was not offered in this request.")
            arguments = _validate_arguments(call.arguments, tool, _validated_tool(tool))
            run = partial(tool.execute, arguments)
            action = tool.approval(arguments, checkpoint)
            if tool.requires_approval or action is not None:
                preview = action.preview if action is not None else json.dumps(arguments, ensure_ascii=False, indent=2)
                if not preview.strip() or len(preview.encode("utf-8")) > _MAX_RESULT_CHARS:
                    raise ToolFailure("APPROVAL_PREVIEW_INVALID", "无法完整展示该操作，请缩小操作范围。")
                checkpoint()
                return PendingApproval(
                    call,
                    f"{tool.name}\n{preview}",
                    action.execute if action is not None else run,
                    arguments,
                    self._on_tool_start,
                    kind=str(getattr(action, "kind", "tool")),
                    elevated=bool(getattr(action, "elevated", False)),
                    _read_only=bool(getattr(tool, "read_only", False)),
                    _timeout_seconds=getattr(tool, "timeout_seconds", 30.0),
                )
            return self._run(
                call,
                run,
                checkpoint,
                arguments,
                read_only=bool(getattr(tool, "read_only", False)),
                elevated=False,
                timeout_seconds=getattr(tool, "timeout_seconds", 30.0),
                cancel_token=cancel_token,
            )
        except ClarificationPause as pause:
            return PendingClarification(call, pause.question, pause.options, pause.allow_custom)
        except Exception as error:
            return _failure(call, error)

    def resume(
        self,
        pending: PendingApproval,
        approved: bool,
        checkpoint: Callable[[], None],
        *,
        cancel_token: CancellationToken | None = None,
    ) -> ToolResult:
        if pending._resolved:
            return ToolResult(pending.call.call_id, "这项审批已经处理。", "APPROVAL_RESOLVED")
        pending._resolved = True
        if not approved:
            return ToolResult(pending.call.call_id, "用户拒绝了这个操作。请勿原样再次请求。", "APPROVAL_DENIED")
        return self._run(
            pending.call,
            pending._run,
            checkpoint,
            pending._arguments,
            pending._on_start,
            read_only=pending._read_only,
            elevated=pending.elevated,
            timeout_seconds=pending._timeout_seconds,
            cancel_token=cancel_token,
        )

    def resume_clarification(self, pending: PendingClarification, answer: str) -> ToolResult:
        if pending._resolved:
            return ToolResult(pending.call.call_id, "这项澄清问题已经处理。", "CLARIFICATION_RESOLVED")
        pending._resolved = True
        cleaned = (answer or "").strip()
        if not cleaned:
            return ToolResult(pending.call.call_id, "用户未提供回答。", "CLARIFICATION_EMPTY")
        return ToolResult(pending.call.call_id, f"用户回答：{cleaned}")

    def _run(
        self,
        call: ToolCall,
        run: Callable[[Callable[[], None]], str],
        checkpoint: Callable[[], None],
        arguments: dict,
        on_start: Callable[[ToolCall, dict], None] | None = None,
        *,
        read_only: bool = False,
        elevated: bool = False,
        timeout_seconds: float | None = 30.0,
        cancel_token: CancellationToken | None = None,
    ) -> ToolResult:
        def outer_checkpoint() -> None:
            if cancel_token is not None:
                cancel_token.raise_if_cancelled()
            checkpoint()

        def sleep_with_checkpoint(delay: float) -> None:
            end = monotonic() + delay
            while True:
                outer_checkpoint()
                rem = end - monotonic()
                if rem <= 0:
                    return
                sleep(min(0.02, rem))

        can_retry = read_only and not elevated
        max_attempts = (1 + self._max_read_retries) if can_retry else 1

        try:
            outer_checkpoint()
            observer = on_start or self._on_tool_start
            if observer is not None:
                try:
                    observer(call, arguments)
                except Exception as obs_error:
                    logger.debug("Tool start observer failed for %s: %s", call.name, obs_error)

            for attempt in range(max_attempts):
                tool_deadline = (
                    monotonic() + timeout_seconds
                    if (timeout_seconds is not None and timeout_seconds > 0)
                    else None
                )

                def tool_checkpoint() -> None:
                    outer_checkpoint()
                    if tool_deadline is not None and monotonic() >= tool_deadline:
                        raise ToolTimeout("TOOL_TIMEOUT", f"工具 {call.name} 执行超时，已停止该操作。")

                try:
                    tool_checkpoint()
                    content = run(tool_checkpoint)
                    tool_checkpoint()
                    if not isinstance(content, str):
                        raise ToolFailure("TOOL_ERROR", "工具返回了无法读取的结果。")
                    if len(content) > _MAX_RESULT_CHARS:
                        content = _format_oversized_result(
                            call,
                            content,
                            artifact_dir=self._artifact_dir,
                            result_summarizer=self._result_summarizer,
                        )
                    return ToolResult(call.call_id, content)
                except ToolCancelled as error:
                    return _failure(call, error)
                except ToolTimeout as error:
                    if error.code == "TURN_TIMEOUT":
                        return _failure(call, error)
                    if can_retry and attempt + 1 < max_attempts:
                        sleep_with_checkpoint(self._read_retry_base_delay * (2**attempt))
                        continue
                    suffix = _WRITE_STATE_CHECK_GUIDANCE if not can_retry else ""
                    return _failure(call, error, suffix=suffix)
                except ToolFailure as error:
                    if can_retry and error.retryable and attempt + 1 < max_attempts:
                        sleep_with_checkpoint(self._read_retry_base_delay * (2**attempt))
                        continue
                    suffix = _WRITE_STATE_CHECK_GUIDANCE if (not can_retry and error.retryable) else ""
                    return _failure(call, error, suffix=suffix)

            return ToolResult(call.call_id, "工具执行失败。请检查参数或换一种做法。", "TOOL_ERROR")
        except ClarificationPause:
            raise
        except Exception as error:
            return _failure(call, error)
