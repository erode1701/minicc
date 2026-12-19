"""Unit tests and offline golden eval suite gates."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Any


def check_unit_tests(repo_root: Path, *, run_suites: bool = True) -> dict[str, Any]:
    if not run_suites or os.environ.get("MINICC_VERIFY_REPO_ACTIVE") == "1":
        return {"passed": True, "skipped": True}
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir() or not any(tests_dir.rglob("test_*.py")):
        return {"passed": True, "skipped": True}

    env = {**os.environ, "MINICC_VERIFY_REPO_ACTIVE": "1"}
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = (proc.stdout + "\n" + proc.stderr).strip()
    return {
        "passed": proc.returncode == 0,
        "skipped": False,
        "returncode": proc.returncode,
        "output_tail": combined[-2000:] if combined else "",
    }


def check_offline_evals(repo_root: Path, *, run_suites: bool = True) -> dict[str, Any]:
    if not run_suites:
        return {"passed": True, "skipped": True}
    suite_path = repo_root / "evals" / "run_eval_suite.py"
    if not suite_path.is_file():
        return {"passed": True, "skipped": True}
    from evals.run_eval_suite import run_offline_suite

    result = run_offline_suite()
    return {**result, "skipped": False}
