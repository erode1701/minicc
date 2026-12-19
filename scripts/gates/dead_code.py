"""Dead code and unused import/variable check via ruff and vulture."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any


def _find_tool(name: str) -> str | None:
    venv_bin = Path(sys.executable).parent / name
    if venv_bin.is_file():
        return str(venv_bin)
    return shutil.which(name)


def check_dead_code(repo_root: Path) -> dict[str, Any]:
    """Run ruff (F401/F841) and vulture (high-confidence) when available.

    Reported as advisory (warning-only) so existing tech debt is visible without
    blocking unrelated urgent fixes; pass --strict-dead-code to fail on findings.
    """
    issues: dict[str, list[str]] = {}
    targets = [p for p in ("src", "scripts") if (repo_root / p).is_dir()]
    if not targets:
        return {"passed": True, "issues": {}}

    ruff = _find_tool("ruff")
    if ruff:
        proc = subprocess.run(
            [ruff, "check", "--select", "F401,F841,UP", "--output-format", "concise", *targets],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        lines = (
            [
                line.strip()
                for line in proc.stdout.splitlines()
                if line.strip() and not line.startswith(("Found ", "All checks passed!"))
            ]
            if proc.returncode != 0
            else []
        )
        if lines:
            issues["ruff"] = lines

    vulture = _find_tool("vulture")
    if vulture:
        proc = subprocess.run(
            [vulture, "--min-confidence", "80", *targets],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        if lines:
            issues["vulture"] = lines

    return {
        "passed": True,
        "tools_found": {"ruff": bool(ruff), "vulture": bool(vulture)},
        "finding_count": sum(len(v) for v in issues.values()),
        "issues": issues,
    }
