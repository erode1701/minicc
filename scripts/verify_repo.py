"""Thin CLI entrypoint for MiniCC's decoupled repository verification gates."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.gates import GATE_IDS, GATES
from scripts.gates.architecture import check_architecture
from scripts.gates.dead_code import check_dead_code
from scripts.gates.docs_gate_sync import check_docs_gate_sync
from scripts.gates.eval_spec_refs import check_eval_spec_refs
from scripts.gates.markdown_links import check_markdown_links
from scripts.gates.staged_secrets import check_staged_secrets
from scripts.gates.suites import check_offline_evals, check_unit_tests


def verify_repository(
    repo_root: Path,
    *,
    run_suites: bool = True,
    staged_only: bool = False,
    strict_dead_code: bool = False,
) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    if staged_only:
        checks = {"staged_secrets": check_staged_secrets(root)}
    else:
        dead_result = check_dead_code(root)
        if strict_dead_code and dead_result.get("finding_count", 0) > 0:
            dead_result["passed"] = False
        checks = {
            "markdown_links": check_markdown_links(root),
            "architecture": check_architecture(root),
            "eval_spec_refs": check_eval_spec_refs(root),
            "staged_secrets": check_staged_secrets(root),
            "docs_gate_sync": check_docs_gate_sync(root, registered_ids=GATE_IDS),
            "dead_code": dead_result,
            "unit_tests": check_unit_tests(root, run_suites=run_suites),
            "offline_evals": check_offline_evals(root, run_suites=run_suites),
        }
    return {
        "passed": all(bool(item.get("passed")) for item in checks.values()),
        "checks": checks,
    }


def _print_list() -> None:
    print("Registered repository gates:")
    for spec in GATES:
        mode = "blocking" if spec.blocking else "advisory"
        print(f"  - {spec.gate_id} [{spec.when}, {mode}]: {spec.summary}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MiniCC decoupled repository verification gates.")
    parser.add_argument("--list", action="store_true", help="List all registered gates and exit.")
    parser.add_argument("--skip-suites", action="store_true", help="Skip unit_tests and offline_evals.")
    parser.add_argument("--staged-only", action="store_true", help="Run only staged_secrets check.")
    parser.add_argument("--strict-dead-code", action="store_true", help="Fail if dead_code finds issues.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report.")
    args = parser.parse_args(argv)

    if args.list:
        _print_list()
        return 0

    report = verify_repository(
        REPO_ROOT,
        run_suites=not args.skip_suites,
        staged_only=args.staged_only,
        strict_dead_code=args.strict_dead_code,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["passed"] else "FAIL"
        print(f"[verify_repo] {status}")
        for name, detail in report["checks"].items():
            if detail.get("skipped"):
                flag = "SKIP"
            elif not detail.get("passed"):
                flag = "FAIL"
            elif name == "dead_code" and detail.get("finding_count", 0) > 0:
                flag = f"WARN ({detail['finding_count']})"
            else:
                flag = "PASS"
            print(f"  - {name}: {flag}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
