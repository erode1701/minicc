"""Mechanical repository verification gate for MiniCC.

Implements the seven-gate contract defined in docs/contracts/repo-verification-evals.md:
1. markdown_links
2. source_contract_mapping
3. architecture_and_budget
4. diff_contract_sync
5. eval_spec_refs
6. unit_tests (with MINICC_VERIFY_REPO_ACTIVE=1 reentrancy guard)
7. offline_evals
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MAX_SRC_LINES: int | None = None
_IGNORED_PARTS = {".git", ".venv", ".local-archive", "__pycache__", ".agents", ".codex"}
_IGNORED_PREFIXES = (
    ("evals", "tools", "reports"),
    ("docs", "decisions"),
    ("docs", "workflow"),
    ("docs", "rules"),
)
_EXTERNAL_SCHEMES = ("http://", "https://", "mailto:", "file://", "conversation://")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`)(.*?)(?<!`)\1(?!`)", re.DOTALL)
_MD_LINK_RE = re.compile(r"(?<!\!)\[[^\]]*\]\(([^)]+)\)")
_SRC_PATH_RE = re.compile(r"src/[A-Za-z0-9_./-]+\.py")

_KNOWN_LAYERS = {"app", "client", "runtime", "harness", "adapters"}
_LAYER_ALLOWED: dict[str, set[str]] = {
    "app": {"app", "client", "runtime", "harness", "adapters"},
    "client": {"client", "runtime", "harness", "adapters"},
    "runtime": {"runtime", "harness", "adapters"},
    "harness": {"harness", "adapters"},
    "adapters": {"adapters"},
}
_HARNESS_RUNTIME_WHITELIST = ("src.runtime.task.state",)
_ADAPTERS_PORT_SUBLAYERS = {"models", "mcp"}
_ADAPTERS_HARNESS_WHITELIST = (
    "src.harness.tools.base",
    "src.harness.tools.registry",
    "src.harness.agent_loop.run_turn",
)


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
    no_fences = "\n".join(kept_lines)
    return _INLINE_CODE_RE.sub(" ", no_fences)


def _extract_link_path(raw_target: str) -> str:
    target = raw_target.strip()
    if not target:
        return ""
    if target.startswith("<") and ">" in target:
        target = target[1 : target.index(">")].strip()
    elif " " in target:
        # Strip optional markdown link title like (path/to/file.md "title")
        head, tail = target.split(None, 1)
        if tail.startswith(('"', "'", "(")):
            target = head
    return target


def _collect_markdown_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for name in ("README.md",):
        candidate = repo_root / name
        if candidate.is_file():
            files.append(candidate)
    for folder in ("docs", "evals"):
        base = repo_root / folder
        if not base.is_dir():
            continue
        for md_file in sorted(base.rglob("*.md")):
            if not md_file.is_file():
                continue
            rel_parts = md_file.relative_to(repo_root).parts
            if _is_ignored_path(rel_parts):
                continue
            files.append(md_file)
    return files


def _check_markdown_links(repo_root: Path) -> dict[str, Any]:
    broken_links: list[dict[str, Any]] = []
    for md_file in _collect_markdown_files(repo_root):
        raw_text = md_file.read_text(encoding="utf-8")
        cleaned = _strip_markdown_code(raw_text)
        source_rel = md_file.relative_to(repo_root).as_posix()
        for match in _MD_LINK_RE.finditer(cleaned):
            target = _extract_link_path(match.group(1))
            if not target or target.startswith("#"):
                continue
            lowered = target.lower()
            if lowered.startswith(_EXTERNAL_SCHEMES):
                continue
            path_part = target.split("#", 1)[0].strip()
            if not path_part:
                continue
            resolved = (md_file.parent / path_part).resolve()
            if not resolved.is_relative_to(repo_root):
                broken_links.append(
                    {"source": source_rel, "target": target, "reason": "escapes_repo_root"}
                )
            elif not resolved.exists():
                broken_links.append(
                    {"source": source_rel, "target": target, "reason": "not_found"}
                )
    return {"passed": len(broken_links) == 0, "broken_links": broken_links}


def _collect_src_py_files(repo_root: Path) -> list[Path]:
    src_dir = repo_root / "src"
    if not src_dir.is_dir():
        return []
    return sorted(
        path
        for path in src_dir.rglob("*.py")
        if path.is_file() and "__pycache__" not in path.parts
    )


def _check_source_contract_mapping(repo_root: Path) -> dict[str, Any]:
    src_paths = _collect_src_py_files(repo_root)
    src_rel_list = [p.relative_to(repo_root).as_posix() for p in src_paths]
    contracts_dir = repo_root / "docs" / "contracts"
    if not contracts_dir.is_dir():
        return {
            "passed": False,
            "total_src_files": len(src_rel_list),
            "unmapped_files": src_rel_list,
        }

    mapped: set[str] = set()
    for contract_md in sorted(contracts_dir.glob("*.md")):
        if not contract_md.is_file():
            continue
        text = contract_md.read_text(encoding="utf-8")
        for match in _SRC_PATH_RE.finditer(text):
            mapped.add(match.group(0))
        for match in _MD_LINK_RE.finditer(text):
            target = _extract_link_path(match.group(1))
            if not target or target.startswith("#") or target.lower().startswith(_EXTERNAL_SCHEMES):
                continue
            path_part = target.split("#", 1)[0].strip()
            if not path_part:
                continue
            resolved = (contract_md.parent / path_part).resolve()
            if resolved.is_relative_to(repo_root):
                rel_posix = resolved.relative_to(repo_root).as_posix()
                if rel_posix.startswith("src/") and rel_posix.endswith(".py"):
                    mapped.add(rel_posix)

    unmapped = [rel for rel in src_rel_list if rel not in mapped]
    return {
        "passed": len(unmapped) == 0,
        "total_src_files": len(src_rel_list),
        "unmapped_files": unmapped,
    }


def _resolve_import_targets(rel_path: Path, node: ast.AST) -> list[str]:
    targets: list[str] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name == "src" or alias.name.startswith("src."):
                targets.append(alias.name)
        return targets

    if isinstance(node, ast.ImportFrom):
        if node.level == 0:
            base = node.module or ""
        else:
            pkg_parts = list(rel_path.with_suffix("").parts)
            if rel_path.name == "__init__.py":
                pkg_parts = pkg_parts[:-1]
            else:
                pkg_parts = pkg_parts[:-1]
            up = node.level - 1
            if up > len(pkg_parts):
                return targets
            base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
            if node.module:
                base_parts = [*base_parts, *node.module.split(".")]
            base = ".".join(base_parts)

        if not (base == "src" or base.startswith("src.")):
            return targets

        if not node.names:
            targets.append(base)
        else:
            for alias in node.names:
                if alias.name == "*":
                    targets.append(base)
                else:
                    targets.append(f"{base}.{alias.name}")
    return targets


def _is_whitelisted(target: str, whitelist: tuple[str, ...]) -> bool:
    return any(target == item or target.startswith(item + ".") for item in whitelist)


def _check_architecture_and_budget(repo_root: Path) -> dict[str, Any]:
    src_paths = _collect_src_py_files(repo_root)
    total_lines = 0
    layer_violations: list[dict[str, Any]] = []

    for py_file in src_paths:
        rel_path = py_file.relative_to(repo_root)
        rel_posix = rel_path.as_posix()
        source = py_file.read_text(encoding="utf-8")
        total_lines += len(source.splitlines())

        parts = rel_path.parts
        if len(parts) < 2 or parts[0] != "src" or parts[1] not in _KNOWN_LAYERS:
            continue
        src_layer = parts[1]
        src_sublayer = parts[2] if len(parts) >= 3 else ""
        allowed_layers = _LAYER_ALLOWED[src_layer]

        if src_layer == "harness":
            whitelist = _HARNESS_RUNTIME_WHITELIST
        elif src_layer == "adapters" and src_sublayer in _ADAPTERS_PORT_SUBLAYERS:
            whitelist = _ADAPTERS_HARNESS_WHITELIST
        else:
            whitelist = ()

        tree = ast.parse(source, filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            for target in _resolve_import_targets(rel_path, node):
                target_parts = target.split(".")
                if len(target_parts) < 2 or target_parts[0] != "src":
                    continue
                target_layer = target_parts[1]
                if target_layer not in _KNOWN_LAYERS:
                    continue
                if target_layer in allowed_layers or _is_whitelisted(target, whitelist):
                    continue
                layer_violations.append(
                    {
                        "source": rel_posix,
                        "line": getattr(node, "lineno", 0),
                        "source_layer": src_layer,
                        "target_layer": target_layer,
                        "target": target,
                    }
                )

    passed = len(layer_violations) == 0
    return {
        "passed": passed,
        "total_src_lines": total_lines,
        "max_src_lines": None,
        "layer_violations": layer_violations,
    }


def _collect_git_changed_files(repo_root: Path) -> list[str]:
    changed: set[str] = set()
    status_proc = subprocess.run(
        ["git", "status", "--porcelain", "-uall"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if status_proc.returncode == 0:
        for line in status_proc.stdout.splitlines():
            if len(line) < 4:
                continue
            entry = line[3:].strip()
            if " -> " in entry:
                entry = entry.split(" -> ", 1)[1].strip()
            entry = entry.strip('"').replace("\\", "/")
            if entry:
                changed.add(entry)

    diff_proc = subprocess.run(
        ["git", "diff", "--name-only", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_proc.returncode == 0:
        for line in diff_proc.stdout.splitlines():
            entry = line.strip().strip('"').replace("\\", "/")
            if entry:
                changed.add(entry)

    return sorted(changed)


def _check_diff_contract_sync(
    repo_root: Path,
    *,
    check_diff: bool,
    changed_files: list[str] | None,
) -> dict[str, Any]:
    if not check_diff and changed_files is None:
        return {"passed": True, "skipped": True, "missing_contract_sync": []}

    files = (
        [item.replace("\\", "/").lstrip("./") for item in changed_files]
        if changed_files is not None
        else _collect_git_changed_files(repo_root)
    )
    changed_src = sorted({p for p in files if p.startswith("src/") and p.endswith(".py")})
    has_contract = any(p.startswith("docs/contracts/") and p.endswith(".md") for p in files)
    missing = changed_src if (changed_src and not has_contract) else []
    return {
        "passed": len(missing) == 0,
        "skipped": False,
        "missing_contract_sync": missing,
    }


def _check_eval_spec_refs(repo_root: Path) -> dict[str, Any]:
    cases_path = repo_root / "evals" / "tools" / "cases.py"
    if not cases_path.is_file():
        return {"passed": True, "missing_spec_refs": []}

    spec = importlib.util.spec_from_file_location("_minicc_verify_eval_cases", cases_path)
    if spec is None or spec.loader is None:
        return {
            "passed": False,
            "missing_spec_refs": [{"case_id": "<loader>", "spec_ref": str(cases_path)}],
        }
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        build_live_cases = getattr(module, "build_live_cases")
        cases = build_live_cases()
    finally:
        sys.modules.pop(spec.name, None)

    missing_refs: list[dict[str, str]] = []
    for case in cases:
        case_id = str(getattr(case, "case_id", "<unknown>"))
        for ref in getattr(case, "spec_refs", ()):
            ref_str = str(ref)
            resolved = (repo_root / ref_str).resolve()
            if not resolved.is_relative_to(repo_root) or not resolved.exists():
                missing_refs.append({"case_id": case_id, "spec_ref": ref_str})
    return {"passed": len(missing_refs) == 0, "missing_spec_refs": missing_refs}


def _check_unit_tests(repo_root: Path, *, run_suites: bool) -> dict[str, Any]:
    if not run_suites or os.environ.get("MINICC_VERIFY_REPO_ACTIVE") == "1":
        return {"passed": True, "skipped": True}
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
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


def _check_offline_evals(*, run_suites: bool) -> dict[str, Any]:
    if not run_suites:
        return {"passed": True, "skipped": True}
    from evals.run_eval_suite import run_offline_suite

    result = run_offline_suite()
    return {**result, "skipped": False}


def verify_repository(
    repo_root: Path,
    *,
    check_diff: bool = False,
    run_suites: bool = True,
    changed_files: list[str] | None = None,
) -> dict[str, Any]:
    """Run all seven repository verification gates and return a structured report."""
    resolved_root = Path(repo_root).resolve()
    checks: dict[str, dict[str, Any]] = {
        "markdown_links": _check_markdown_links(resolved_root),
        "source_contract_mapping": _check_source_contract_mapping(resolved_root),
        "architecture_and_budget": _check_architecture_and_budget(resolved_root),
        "diff_contract_sync": _check_diff_contract_sync(
            resolved_root, check_diff=check_diff, changed_files=changed_files
        ),
        "eval_spec_refs": _check_eval_spec_refs(resolved_root),
        "unit_tests": _check_unit_tests(resolved_root, run_suites=run_suites),
        "offline_evals": _check_offline_evals(run_suites=run_suites),
    }
    return {
        "passed": all(bool(item.get("passed")) for item in checks.values()),
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MiniCC mechanical repository verification gate.")
    parser.add_argument("--check-diff", action="store_true", help="Enforce src/ -> docs/contracts/ sync.")
    parser.add_argument("--skip-suites", action="store_true", help="Skip unit_tests and offline_evals.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report.")
    args = parser.parse_args(argv)

    report = verify_repository(
        REPO_ROOT,
        check_diff=args.check_diff,
        run_suites=not args.skip_suites,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["passed"] else "FAIL"
        print(f"[verify_repo] {status}")
        for name, detail in report["checks"].items():
            flag = "SKIP" if detail.get("skipped") else ("PASS" if detail.get("passed") else "FAIL")
            print(f"  - {name}: {flag}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
