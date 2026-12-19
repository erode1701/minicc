"""Staged-file secrets, PII, local-path, and temp-dir reference gate."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
from typing import Any

_FORBIDDEN_FILENAMES = re.compile(r"(^|/)(\.env(\..+)?|models\.json|id_rsa|id_ed25519)$")
_ALLOWED_EXAMPLES = (".env.example", "models.example.json")

_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("openai_like_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("local_home_path", re.compile(r"/Users/[A-Za-z0-9._-]+/")),
]

_TASKS_REF_RE = re.compile(r"\btasks/")
_OFFICIAL_DOCS_PREFIXES = ("docs/", ".agents/notes/", "src/")
_OFFICIAL_DOCS_FILES = {"README.md"}


def _get_staged_files(repo_root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _get_staged_content(repo_root: Path, rel_path: str) -> str:
    proc = subprocess.run(
        ["git", "show", f":{rel_path}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
        errors="replace",
    )
    return proc.stdout if proc.returncode == 0 else ""


def _is_official_doc_or_code(rel_path: str) -> bool:
    if rel_path in _OFFICIAL_DOCS_FILES:
        return True
    return rel_path.startswith(_OFFICIAL_DOCS_PREFIXES)


def scan_text(rel_path: str, text: str) -> list[dict[str, Any]]:
    """Scan a single file's content for secrets, local paths, and tasks/ refs."""
    findings: list[dict[str, Any]] = []
    if rel_path.endswith(_ALLOWED_EXAMPLES):
        return findings

    if _FORBIDDEN_FILENAMES.search(rel_path):
        findings.append({"file": rel_path, "line": 0, "rule": "forbidden_file"})
        return findings

    check_tasks = _is_official_doc_or_code(rel_path)
    for line_no, line in enumerate(text.splitlines(), start=1):
        for rule, pattern in _SECRET_PATTERNS:
            if pattern.search(line):
                findings.append({"file": rel_path, "line": line_no, "rule": rule})
        if check_tasks and _TASKS_REF_RE.search(line):
            findings.append({"file": rel_path, "line": line_no, "rule": "tasks_dir_reference"})
    return findings


def check_staged_secrets(repo_root: Path, *, files: list[str] | None = None) -> dict[str, Any]:
    target_files = files if files is not None else _get_staged_files(repo_root)
    findings: list[dict[str, Any]] = []
    for rel_path in target_files:
        if rel_path.startswith("scripts/gates/staged_secrets.py"):
            continue
        content = _get_staged_content(repo_root, rel_path) if files is None else ""
        if files is not None:
            candidate = repo_root / rel_path
            if candidate.is_file():
                content = candidate.read_text(encoding="utf-8", errors="replace")
        findings.extend(scan_text(rel_path, content))
    return {"passed": len(findings) == 0, "checked_files": len(target_files), "findings": findings}
