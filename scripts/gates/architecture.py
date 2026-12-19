"""Five-layer AST import boundary gate for MiniCC."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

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


def _collect_src_py_files(repo_root: Path) -> list[Path]:
    src_dir = repo_root / "src"
    if not src_dir.is_dir():
        return []
    return sorted(
        path for path in src_dir.rglob("*.py") if path.is_file() and "__pycache__" not in path.parts
    )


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
            pkg_parts = list(rel_path.with_suffix("").parts)[:-1]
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
                targets.append(base if alias.name == "*" else f"{base}.{alias.name}")
    return targets


def _is_whitelisted(target: str, whitelist: tuple[str, ...]) -> bool:
    return any(target == item or target.startswith(item + ".") for item in whitelist)


def check_architecture(repo_root: Path) -> dict[str, Any]:
    total_lines = 0
    layer_violations: list[dict[str, Any]] = []

    for py_file in _collect_src_py_files(repo_root):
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

    return {
        "passed": len(layer_violations) == 0,
        "total_src_lines": total_lines,
        "layer_violations": layer_violations,
    }
