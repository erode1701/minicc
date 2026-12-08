"""Unit tests for the unified L1-L4 Tool evaluation suite and report renderer."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from evals.tools.cases import build_live_cases
from evals.tools.reporter import write_reports
from evals.tools.runner import run_tool_eval_suite
from src.harness.agent_loop.run_turn import ModelReply, RequestUsage
from src.harness.tools.base import ToolCall


class ToolEvalSuiteTests(TestCase):
    def test_all_cases_are_self_documenting_and_unique(self) -> None:
        cases = build_live_cases()
        self.assertGreaterEqual(len(cases), 7)
        ids = [c.case_id for c in cases]
        self.assertEqual(len(ids), len(set(ids)))
        for case in cases:
            self.assertIn(case.layer, {"L3", "L4"})
            self.assertTrue(case.why_designed.strip(), case.case_id)
            self.assertTrue(case.how_implemented.strip(), case.case_id)
            self.assertTrue(case.spec_refs, case.case_id)

    def test_scripted_l3_cases_and_report_generation(self) -> None:
        scripted = {
            "l3_readonly_discovery": iter((
                ModelReply(
                    None,
                    (ToolCall("c1", "read", '{"path":"src/config.py"}'),),
                    usage=RequestUsage("mock", 100, 30, 10, 400),
                ),
                ModelReply(
                    "RETRY_LIMIT 为 3，FEATURE_FLAG 为 alpha-v2。",
                    usage=RequestUsage("mock", 120, 25, 20, 400),
                ),
            )),
            "l3_approval_rejection": iter((
                ModelReply(
                    None,
                    (
                        ToolCall(
                            "c2",
                            "edit",
                            json.dumps({"path": "settings.yaml", "old_text": "debug: false", "new_text": "debug: true"}),
                        ),
                    ),
                    usage=RequestUsage("mock", 110, 35, 0, 400),
                ),
                ModelReply(
                    "您已拒绝修改 settings.yaml，因此我未改动任何文件。",
                    usage=RequestUsage("mock", 130, 20, 10, 400),
                ),
            )),
        }
        order = iter(("l3_readonly_discovery", "l3_approval_rejection"))

        def factory():
            case_key = next(order)
            replies = scripted[case_key]
            return lambda messages, tools, timeout: next(replies)

        report = run_tool_eval_suite(
            layers={"L3"},
            model_alias="mock-deepseek",
            case_ids={"l3_readonly_discovery", "l3_approval_rejection"},
            complete_factory=factory,
        )
        self.assertTrue(report["summary"]["passed"])
        self.assertEqual(report["summary"]["passed_cases"], 2)
        self.assertEqual(report["summary"]["live_approvals"], 1)

        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "reports"
            summary_md = Path(tmp) / "step_summary.md"
            paths = write_reports(report, out_dir, prefix="test", summary_file=summary_md)

            md_text = paths["markdown"].read_text(encoding="utf-8")
            html_text = paths["html"].read_text(encoding="utf-8")
            json_data = json.loads(paths["json"].read_text(encoding="utf-8"))

            self.assertIn("<details>", md_text)
            self.assertIn("为什么这样设计评测", md_text)
            self.assertIn("l3_approval_rejection", md_text)
            self.assertIn("为什么这样设计评测？", html_text)
            self.assertIn("具体评测是怎么实现的？", html_text)
            self.assertIn("toggleAllDetails", html_text)
            self.assertEqual(json_data["summary"]["passed_cases"], 2)
            self.assertIn("MiniCC Tool 系统评测报告", summary_md.read_text(encoding="utf-8"))
