"""Markdown local link checker gate."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

_IGNORED_PARTS = {".git", ".venv", ".local-archive", "__pycache__", ".agents", ".codex", "tasks"}
_IGNORED_PREFIXES = (("evals", "tools", "reports"),)
_EXTERNAL_SCHEMES = ("http://", "https://", "mailto:", "file://", "conversation://")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`)(.*?)(?<!`)\1(?!`)", re.DOTALL)
_MD_LINK_RE = re.compile(r"(?<!\!)\[[^\]]*\]\(([^)]+)\)")


def _is_ignored_path(rel_parts: tuple[str, ...]) -> bool:
    if any(part in _IGNORED_PARTS for part in rel_parts):
        return True
    return any(rel_parts[: len(prefix)] == prefix for prefix in _IGNORED_PREFIXES)


def _strip_markdown_code(text: str) -> str:
    kept_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in text.splitlines():
        if fence_char is None:
            match = _FENCE_RE.match(line)
            if match:
                marker = match.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            kept_lines.append(line)
        else:
            stripped = line.strip()
            if stripped and set(stripped) == {fence_char} and len(stripped) >= fence_len:
                fence_char = None
                fence_len = 0
    return _INLINE_CODE_RE.sub(" ", "\n".join(kept_lines))


def _extract_link_path(raw_target: str) -> str:
    target = raw_target.strip()
    if not target:
        return ""
    if target.startswith("<") and ">" in target:
        return target[1 : target.index(">")].strip()
    if " " in target:
        head, tail = target.split(None, 1)
        if tail.startswith(('"', "'", "(")):
            return head
    return target


def _collect_markdown_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    readme = repo_root / "README.md"
    if readme.is_file():
        files.append(readme)
    for folder in ("docs", "evals"):
        base = repo_root / folder
        if not base.is_dir():
            continue
        for md_file in sorted(base.rglob("*.md")):
            if not md_file.is_file():
                continue
            if not _is_ignored_path(md_file.relative_to(repo_root).parts):
                files.append(md_file)
    return files


def check_markdown_links(repo_root: Path) -> dict[str, Any]:
    broken_links: list[dict[str, Any]] = []
    for md_file in _collect_markdown_files(repo_root):
        cleaned = _strip_markdown_code(md_file.read_text(encoding="utf-8"))
        source_rel = md_file.relative_to(repo_root).as_posix()
        for match in _MD_LINK_RE.finditer(cleaned):
            target = _extract_link_path(match.group(1))
            if not target or target.startswith("#"):
                continue
            if target.lower().startswith(_EXTERNAL_SCHEMES):
                continue
            path_part = target.split("#", 1)[0].strip()
            if not path_part:
                continue
            resolved = (md_file.parent / path_part).resolve()
            if not resolved.is_relative_to(repo_root):
                broken_links.append({"source": source_rel, "target": target, "reason": "escapes_repo_root"})
            elif not resolved.exists():
                broken_links.append({"source": source_rel, "target": target, "reason": "not_found"})
    return {"passed": len(broken_links) == 0, "broken_links": broken_links}
