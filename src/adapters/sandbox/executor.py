"""Process-level sandbox execution adapter (macOS Seatbelt sandbox-exec + fallback process group)."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from src.adapters.storage.json_file import state_root


@dataclass(frozen=True)
class SandboxPolicy:
    workspace: Path
    allow_network: bool = False
    extra_writable: tuple[Path, ...] = ()


@lru_cache(maxsize=1)
def sandbox_available() -> bool:
    """Return True only when macOS sandbox-exec exists and is not blocked by an outer sandbox."""
    if sys.platform != "darwin" or (sb_bin := shutil.which("sandbox-exec")) is None:
        return False
    try:
        probe = subprocess.run(
            [sb_bin, "-p", "(version 1)(allow default)", "/usr/bin/true"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        return probe.returncode == 0
    except OSError:
        return False


def build_seatbelt_profile(policy: SandboxPolicy) -> str:
    """Build a macOS Seatbelt profile restricting file writes to workspace, state_root, and /tmp."""
    writable = {
        str(policy.workspace.resolve()),
        str(state_root().expanduser().resolve()),
        "/tmp",
        "/private/tmp",
        "/private/var/tmp",
        "/private/var/folders",
        str(Path(tempfile.gettempdir()).resolve()),
    }
    for extra in policy.extra_writable:
        try:
            writable.add(str(extra.expanduser().resolve()))
        except OSError:
            continue

    escape = lambda p: p.replace("\\", "\\\\").replace('"', '\\"')
    subpaths = "\n  ".join(f'(subpath "{escape(item)}")' for item in sorted(writable))
    net = "(allow network*)" if policy.allow_network else "(deny network*)\n(allow network* (remote unix-socket))"
    return (
        f"(version 1)\n(allow default)\n(deny file-write*)\n{net}\n"
        '(allow file-write*\n  (literal "/dev/null")\n  (literal "/dev/zero")\n  (literal "/dev/tty")\n'
        f'  (literal "/dev/ptmx")\n  (regex #"^/dev/ttys[0-9]+$")\n  {subpaths}\n)\n'
    )


def wrap_sandbox_command(
    shell: str, command: str, policy: SandboxPolicy, *, unsandboxed: bool = False
) -> tuple[list[str], bool]:
    base_cmd = [shell, "--noprofile", "--norc", "-c", command]
    sb_bin = shutil.which("sandbox-exec")
    if unsandboxed or not sandbox_available() or sb_bin is None:
        return base_cmd, False
    return [sb_bin, "-p", build_seatbelt_profile(policy), *base_cmd], True
