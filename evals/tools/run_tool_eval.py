"""CLI entrypoint for the MiniCC Tool system evaluation suite (L1-L4)."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from evals.tools.reporter import write_reports
from evals.tools.runner import run_tool_eval_suite


def _parse_layers(raw: str) -> set[str]:
    text = raw.strip().lower()
    if text == "all":
        return {"L1", "L2", "L3", "L4"}
    layers = {part.strip().upper() for part in text.split(",") if part.strip()}
    valid = {"L1", "L2", "L3", "L4"}
    unknown = layers - valid
    if unknown:
        raise argparse.ArgumentTypeError(f"Unknown layers: {', '.join(sorted(unknown))}. Use l1,l2,l3,l4 or all.")
    if not layers:
        raise argparse.ArgumentTypeError("At least one layer must be selected.")
    return layers


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run MiniCC Tool system evaluation suite and generate reports.")
    parser.add_argument(
        "--layers",
        type=_parse_layers,
        default={"L1", "L2", "L3", "L4"},
        help="Evaluation layers to run: 'all' or comma-separated subset of l1,l2,l3,l4 (default: all).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Configured model alias from models.json (default: MINICC_EVAL_MODEL or deepseek-flash).",
    )
    parser.add_argument(
        "--cases",
        default="",
        help="Optional comma-separated L3/L4 case IDs to run.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("evals/tools/reports"),
        help="Directory to write latest.json, latest.md, and latest.html.",
    )
    parser.add_argument(
        "--prefix",
        default="latest",
        help="Report filename prefix inside --output-dir (default: latest).",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=None,
        help="Optional path (e.g. $GITHUB_STEP_SUMMARY) to append the Markdown report.",
    )
    args = parser.parse_args(argv)
    case_ids = {c.strip() for c in args.cases.split(",") if c.strip()} or None

    report = run_tool_eval_suite(
        layers=args.layers,
        model_alias=args.model,
        case_ids=case_ids,
    )
    paths = write_reports(
        report,
        args.output_dir,
        prefix=args.prefix,
        summary_file=args.summary_file,
    )
    summary = report["summary"]
    status = "PASS" if summary["passed"] else "FAIL"
    print(
        f"[Tool Eval] {status}: {summary['passed_cases']}/{summary['total_cases']} passed "
        f"({summary['total_duration_ms']:.1f} ms)"
    )
    print(f"  HTML report : {paths['html']}")
    print(f"  MD report   : {paths['markdown']}")
    print(f"  JSON report : {paths['json']}")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
