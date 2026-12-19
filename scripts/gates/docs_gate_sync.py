"""Verify registered gate IDs stay strictly synced with docs/rules/repo-gates.md."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

_DOC_PATH = Path("docs/rules/repo-gates.md")
_TABLE_ID_RE = re.compile(r"^\|\s*`([a-z0-9_]+)`\s*\|", re.MULTILINE)


def check_docs_gate_sync(repo_root: Path, *, registered_ids: list[str]) -> dict[str, Any]:
    doc_file = repo_root / _DOC_PATH
    if not doc_file.is_file():
        return {
            "passed": False,
            "reason": "missing_doc",
            "doc_path": _DOC_PATH.as_posix(),
            "missing_in_doc": sorted(registered_ids),
            "extra_in_doc": [],
        }

    text = doc_file.read_text(encoding="utf-8")
    doc_ids = set(_TABLE_ID_RE.findall(text))
    code_ids = set(registered_ids)
    missing_in_doc = sorted(code_ids - doc_ids)
    extra_in_doc = sorted(doc_ids - code_ids)
    return {
        "passed": not missing_in_doc and not extra_in_doc,
        "doc_path": _DOC_PATH.as_posix(),
        "missing_in_doc": missing_in_doc,
        "extra_in_doc": extra_in_doc,
    }
