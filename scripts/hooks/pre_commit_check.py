"""Antigravity PreToolUse hook: gate `git commit` with staged_secrets + fast checks."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys

_GIT_COMMIT_RE = re.compile(r"\bgit\s+commit\b")


def main() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return 0

    tool_input = payload.get("tool_input") or payload.get("toolInput") or {}
    cmd = str(tool_input.get("CommandLine") or tool_input.get("command") or "")
    if not _GIT_COMMIT_RE.search(cmd):
        return 0

    repo_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [sys.executable, "scripts/verify_repo.py", "--skip-suites"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return 0

    message = (proc.stdout + "\n" + proc.stderr).strip()
    sys.stderr.write(f"[minicc-pre-commit-gate] Blocked git commit:\n{message}\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
