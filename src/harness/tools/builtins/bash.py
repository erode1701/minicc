"""Bash command execution with macOS Seatbelt sandbox-exec and elevated unsandboxed approval."""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
from time import monotonic

from src.adapters.sandbox.executor import SandboxPolicy, sandbox_available, wrap_sandbox_command
from src.harness.tools.base import ApprovalAction, ApprovalSpec, BaseTool, ToolFailure, ToolTimeout

_MAX_COMMAND = 7_000
_MAX_OUTPUT = 256 * 1024
_COMMAND_TIMEOUT = 300


class BashTool(BaseTool):
    name = "bash"
    description = (
        "Run a Bash command in the workspace. On macOS, commands run inside a Seatbelt sandbox restricting "
        "file writes to the workspace, ~/.minicc, and /tmp. Set allow_unsandboxed=true only when outside "
        "write or network access is required (always requires explicit user approval)."
    )
    requires_approval = True
    read_only = False
    timeout_seconds: float | None = 300.0
    parameters = {
        "type": "object",
        "properties": {
            "command": {"type": "string", "minLength": 1, "maxLength": _MAX_COMMAND},
            "allow_unsandboxed": {"type": "boolean", "default": False},
        },
        "required": ["command"],
        "additionalProperties": False,
    }

    def __init__(self, cwd: Path, *, allow_network: bool = False, use_sandbox: bool = True) -> None:
        self.cwd = Path(cwd).resolve(strict=True)
        if not self.cwd.is_dir():
            raise ValueError("Bash 工作目录必须是目录。")
        self.policy = SandboxPolicy(workspace=self.cwd, allow_network=allow_network)
        self.use_sandbox = use_sandbox

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        raise ToolFailure("APPROVAL_REQUIRED", "bash 命令需要先经用户批准。")

    def approval(self, arguments: dict, checkpoint: Callable[[], None]) -> ApprovalAction:
        command = arguments["command"]
        elevated = bool(arguments.get("allow_unsandboxed", False))
        unsandboxed = elevated or not self.use_sandbox
        shell = shutil.which("bash")
        if shell is None:
            raise ToolFailure("BASH_UNAVAILABLE", "系统中找不到 Bash。")
        checkpoint()
        if not unsandboxed and sandbox_available():
            note = "沙箱保护：已启用 macOS Seatbelt 沙箱（仅允许写入当前工作区、~/.minicc 与 /tmp）。"
        elif elevated:
            note = "【提权请求】此命令请求在沙箱外（allow_unsandboxed=true）运行，可访问工作区外的文件和网络！"
        else:
            note = "此命令以当前用户权限运行，可访问工作区外的文件和网络；系统没有限制它只能操作工作区。"
        preview = f"工作目录：{self.cwd}\n命令：\n{command}\n\n{note}"
        return ApprovalSpec(
            preview=preview,
            run=lambda cp: _run_bash(self.cwd, shell, command, self.policy, unsandboxed, cp),
            kind="bash",
            elevated=elevated,
        )


def _stop_process_group(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    for sig, wait_s in ((signal.SIGTERM, 0.5), (signal.SIGKILL, 1.0)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        try:
            process.wait(timeout=wait_s)
            break
        except subprocess.TimeoutExpired:
            continue


def _run_bash(
    cwd: Path, shell: str, command: str, policy: SandboxPolicy, unsandboxed: bool, checkpoint: Callable[[], None],
) -> str:
    checkpoint()
    argv, _ = wrap_sandbox_command(shell, command, policy, unsandboxed=unsandboxed)
    try:
        process = subprocess.Popen(
            argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=os.environ.copy(), start_new_session=True,
        )
    except OSError as error:
        raise ToolFailure("BASH_START_FAILED", "无法启动已批准的 Bash 命令。") from error

    assert process.stdout is not None
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    output = bytearray()
    truncated = False
    deadline = monotonic() + _COMMAND_TIMEOUT
    try:
        while selector.get_map():
            checkpoint()
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ToolTimeout("TOOL_TIMEOUT", f"Bash 命令运行超过 {_COMMAND_TIMEOUT} 秒，已停止进程组。")
            for key, _ in selector.select(min(0.1, remaining)):
                chunk = os.read(key.fd, 8192)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                room = _MAX_OUTPUT - len(output)
                output.extend(chunk[:room])
                if len(chunk) > room:
                    truncated = True
                    _stop_process_group(process)
                    selector.unregister(key.fileobj)
                    break
            if process.poll() is not None and not selector.get_map():
                break
        process.wait(timeout=1)
    except (ToolTimeout, subprocess.TimeoutExpired) as error:
        _stop_process_group(process)
        if isinstance(error, ToolTimeout):
            raise
        raise ToolTimeout("TOOL_TIMEOUT", "Bash 命令未能按时退出，已停止进程组。") from error
    finally:
        selector.close()
        process.stdout.close()
        _stop_process_group(process)

    text = output.decode("utf-8", errors="replace").strip()
    if truncated:
        raise ToolFailure("BASH_OUTPUT_LIMIT", text + "\n[输出超过 256 KiB，进程组已停止。]")
    if process.returncode:
        msg = f"Bash 退出码：{process.returncode}" + (f"\n{text}" if text else "")
        if not unsandboxed and sandbox_available():
            lowered = text.lower()
            if any(marker in lowered for marker in ("operation not permitted", "permission denied", "read-only file system", "not permitted")):
                msg += (
                    "\n[提示] 当前命令运行在 macOS Seatbelt 沙箱内，上述错误可能由沙箱拦截工作区外写入或网络访问导致。"
                    "如确需访问工作区外路径或监听/访问网络，请重试并设置 allow_unsandboxed=true（将触发用户显式审批）。"
                )
        raise ToolFailure(f"BASH_EXIT_{process.returncode}", msg)
    return text or "命令执行成功，没有输出。"
