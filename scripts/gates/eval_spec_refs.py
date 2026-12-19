"""Eval case spec_ref existence gate."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any


def check_eval_spec_refs(repo_root: Path) -> dict[str, Any]:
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
