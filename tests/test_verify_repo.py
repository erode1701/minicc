"""Contract tests for scripts/verify_repo.py and evals/run_eval_suite.py."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]

EXPECTED_CHECK_KEYS = {
    "markdown_links",
    "source_contract_mapping",
    "architecture_and_budget",
    "diff_contract_sync",
    "eval_spec_refs",
    "unit_tests",
    "offline_evals",
}

EXPECTED_SCENARIO_IDS = [
    "workspace_atomic_io",
    "plan_hitl_goal_loop",
    "checkpoint_cross_process_resume",
    "memory_and_context_compression",
    "skills_and_mcp_stdio",
    "subagent_and_sandbox_guard",
]

EXPECTED_SCENARIO_CONTRACTS = {
    "workspace_atomic_io": "docs/contracts/tools-workspace-sandbox.md",
    "plan_hitl_goal_loop": "docs/contracts/agent-loop-session.md",
    "checkpoint_cross_process_resume": "docs/contracts/agent-loop-session.md",
    "memory_and_context_compression": "docs/contracts/memory-context.md",
    "skills_and_mcp_stdio": "docs/contracts/skills-subagents.md",
    "subagent_and_sandbox_guard": "docs/contracts/skills-subagents.md",
}


def _load_verify_repository():
    from scripts.verify_repo import verify_repository

    return verify_repository


def _load_run_offline_suite():
    from evals.run_eval_suite import run_offline_suite

    return run_offline_suite


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".py":
        ast.parse(content, filename=str(path))
    path.write_text(content, encoding="utf-8")


def _register_all_src_files(repo_root: Path, contract_rel: str = "docs/contracts/core.md") -> None:
    src_files = sorted(
        p.relative_to(repo_root).as_posix()
        for p in (repo_root / "src").rglob("*.py")
        if "__pycache__" not in p.parts
    )
    lines = [
        "# Core Sandbox Contract",
        "",
        "## Implementation Map",
        "",
        *[f"- `{rel_path}`" for rel_path in src_files],
        "",
    ]
    _write_text(repo_root / contract_rel, "\n".join(lines))


def _build_minimal_sandbox_repo(repo_root: Path) -> None:
    _write_text(repo_root / "src" / "__init__.py", '"""Sandbox root package."""\n')
    _write_text(repo_root / "src" / "app" / "__init__.py", '"""App layer."""\n')
    _write_text(
        repo_root / "src" / "app" / "chat.py",
        "def run_app() -> int:\n    return 0\n",
    )
    _register_all_src_files(repo_root)
    _write_text(
        repo_root / "README.md",
        "# Sandbox Repo\n\nSee [Core Contract](docs/contracts/core.md#implementation-map) "
        "and [Top](#sandbox-repo).\n",
    )
    _write_text(
        repo_root / "AGENTS.md",
        "# Sandbox Agents\n\nContract entry: [Core](docs/contracts/core.md).\n",
    )


def _seed_five_layer_stubs(repo_root: Path) -> None:
    _build_minimal_sandbox_repo(repo_root)
    stubs = {
        "src/client/__init__.py": "",
        "src/client/terminal_chat.py": "class TerminalChat:\n    pass\n",
        "src/runtime/__init__.py": "",
        "src/runtime/task/__init__.py": "",
        "src/runtime/task/state.py": "class TaskState:\n    pass\n",
        "src/runtime/session/__init__.py": "",
        "src/runtime/session/chat_session.py": "class ChatSession:\n    pass\n",
        "src/harness/__init__.py": "",
        "src/harness/tools/__init__.py": "",
        "src/harness/tools/base.py": "class ToolCall:\n    pass\n",
        "src/harness/tools/registry.py": "class ToolRegistry:\n    pass\n",
        "src/harness/agent_loop/__init__.py": "",
        "src/harness/agent_loop/run_turn.py": "def run_turn() -> None:\n    return None\n",
        "src/harness/memory/__init__.py": "",
        "src/harness/memory/store.py": "class MemoryStore:\n    pass\n",
        "src/adapters/__init__.py": "",
        "src/adapters/storage/__init__.py": "",
        "src/adapters/models/__init__.py": "",
        "src/adapters/mcp/__init__.py": "",
        "src/adapters/sandbox/__init__.py": "",
    }
    for rel_path, code in stubs.items():
        _write_text(repo_root / rel_path, code)
    _register_all_src_files(repo_root)


class VerifyRepoContractTests(TestCase):
    """Tests for scripts/verify_repo.py seven-gate repository verification."""

    def test_real_repository_static_gates_pass(self) -> None:
        verify_repository = _load_verify_repository()
        report = verify_repository(PROJECT_ROOT, check_diff=False, run_suites=False)

        self.assertIsInstance(report, dict)
        self.assertTrue(report["passed"], msg=json.dumps(report, ensure_ascii=False, indent=2))
        checks = report["checks"]
        self.assertEqual(set(checks.keys()), EXPECTED_CHECK_KEYS)
        for key in EXPECTED_CHECK_KEYS:
            self.assertTrue(checks[key]["passed"], msg=f"Check {key} failed: {checks[key]}")

        self.assertEqual(checks["markdown_links"]["broken_links"], [])
        self.assertEqual(checks["source_contract_mapping"]["total_src_files"], 38)
        self.assertEqual(checks["source_contract_mapping"]["unmapped_files"], [])
        self.assertEqual(checks["architecture_and_budget"]["max_src_lines"], 8000)
        self.assertGreater(checks["architecture_and_budget"]["total_src_lines"], 0)
        self.assertLessEqual(checks["architecture_and_budget"]["total_src_lines"], 8000)
        self.assertEqual(checks["architecture_and_budget"]["layer_violations"], [])
        self.assertTrue(checks["diff_contract_sync"]["skipped"])
        self.assertTrue(checks["unit_tests"]["skipped"])
        self.assertTrue(checks["offline_evals"]["skipped"])

    def test_verify_repo_cli_skip_suites_json(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(PROJECT_ROOT / "scripts" / "verify_repo.py"),
                "--skip-suites",
                "--json",
            ],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["passed"])
        self.assertEqual(set(payload["checks"].keys()), EXPECTED_CHECK_KEYS)

    def test_reentrancy_guard_skips_unit_tests_without_recursion(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _build_minimal_sandbox_repo(repo)
            _write_text(
                repo / "tests" / "test_should_not_run.py",
                "from unittest import TestCase\n\n"
                "class BoomTests(TestCase):\n"
                "    def test_boom(self) -> None:\n"
                "        raise RuntimeError('unit_tests should be skipped when active guard is set')\n",
            )

            verify_repository = _load_verify_repository()
            with patch.dict(os.environ, {"MINICC_VERIFY_REPO_ACTIVE": "1"}):
                report = verify_repository(repo, check_diff=False, run_suites=True)

            self.assertTrue(report["checks"]["unit_tests"]["passed"])
            self.assertTrue(report["checks"]["unit_tests"]["skipped"])
            self.assertTrue(report["checks"]["offline_evals"]["passed"])
            self.assertTrue(report["passed"])

    def test_markdown_links_exempts_code_blocks_and_catches_broken_or_escaped_links(self) -> None:
        with TemporaryDirectory() as tmp:
            outer = Path(tmp)
            outside_doc = outer / "outside.md"
            _write_text(outside_doc, "# Outside Repo\n")

            repo = outer / "nested" / "repo"
            _build_minimal_sandbox_repo(repo)

            guide_with_code_fences = "\n".join(
                [
                    "# Guide",
                    "",
                    "Valid links: [Core](contracts/core.md#implementation-map), "
                    "[Contracts Dir](contracts), [Readme](../README.md), [Anchor](#guide).",
                    "External & special schemes: [HTTPS](https://example.com/doc), "
                    "[HTTP](http://example.com), [Mail](mailto:test@example.com), "
                    "[File](file:///tmp/demo.md), [Conv](conversation://abc).",
                    "Image link ignored: ![Diagram](missing-diagram.png)",
                    "Inline code ignored: `[fake_inline](not_exist_inline.md)` and "
                    "``[fake_double](not_exist_double.md)``.",
                    "",
                    "```markdown",
                    "[fake_in_backtick_fence](not_exist_backtick.md)",
                    "```",
                    "",
                    "~~~~markdown",
                    "[fake_in_tilde_fence](not_exist_tilde.md)",
                    "~~~~",
                    "",
                ]
            )
            _write_text(repo / "docs" / "guide.md", guide_with_code_fences)
            # Broken links in ignored report/archive directories must not trigger false alarms
            _write_text(
                repo / "evals" / "tools" / "reports" / "latest.md",
                "[ignored_report_dead_link](nowhere.md)\n",
            )
            _write_text(
                repo / ".local-archive" / "note.md",
                "[ignored_archive_dead_link](nowhere.md)\n",
            )

            verify_repository = _load_verify_repository()
            clean_report = verify_repository(repo, check_diff=False, run_suites=False)
            self.assertTrue(clean_report["passed"], msg=str(clean_report))
            self.assertTrue(clean_report["checks"]["markdown_links"]["passed"])
            self.assertEqual(clean_report["checks"]["markdown_links"]["broken_links"], [])

            # 1) Non-existent relative link must fail
            _write_text(
                repo / "docs" / "guide.md",
                guide_with_code_fences + "\nBroken: [missing](does-not-exist.md)\n",
            )
            missing_report = verify_repository(repo, check_diff=False, run_suites=False)
            self.assertFalse(missing_report["passed"])
            self.assertFalse(missing_report["checks"]["markdown_links"]["passed"])
            self.assertTrue(missing_report["checks"]["markdown_links"]["broken_links"])

            # 2) Path traversal escaping repo_root (even if outside file exists on disk) must fail
            _write_text(
                repo / "README.md",
                "# Escape Test\n\n[escape](../../outside.md)\n",
            )
            _write_text(repo / "docs" / "guide.md", guide_with_code_fences)
            escape_report = verify_repository(repo, check_diff=False, run_suites=False)
            self.assertFalse(escape_report["passed"])
            self.assertFalse(escape_report["checks"]["markdown_links"]["passed"])
            self.assertTrue(escape_report["checks"]["markdown_links"]["broken_links"])

    def test_source_contract_mapping_catches_orphan_file_and_recovers(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _build_minimal_sandbox_repo(repo)
            _write_text(
                repo / "src" / "orphan_pkg" / "unmapped.py",
                "VALUE = 42\n",
            )

            verify_repository = _load_verify_repository()
            orphan_report = verify_repository(repo, check_diff=False, run_suites=False)
            self.assertFalse(orphan_report["passed"])
            mapping_check = orphan_report["checks"]["source_contract_mapping"]
            self.assertFalse(mapping_check["passed"])
            self.assertIn("src/orphan_pkg/unmapped.py", mapping_check["unmapped_files"])

            # Registering via explicit path or relative markdown link restores green status
            _write_text(
                repo / "src" / "app" / "linked_helper.py",
                "HELPER = True\n",
            )
            core_md = (repo / "docs" / "contracts" / "core.md").read_text(encoding="utf-8")
            _write_text(
                repo / "docs" / "contracts" / "core.md",
                core_md
                + "- `src/orphan_pkg/unmapped.py`\n"
                + "- [linked_helper](../../src/app/linked_helper.py)\n",
            )

            recovered_report = verify_repository(repo, check_diff=False, run_suites=False)
            self.assertTrue(recovered_report["checks"]["source_contract_mapping"]["passed"])
            self.assertEqual(
                recovered_report["checks"]["source_contract_mapping"]["unmapped_files"],
                [],
            )
            self.assertTrue(recovered_report["passed"])

    def test_architecture_layer_whitelists_and_reverse_import_violations(self) -> None:
        with TemporaryDirectory() as tmp:
            ok_repo = Path(tmp) / "ok_repo"
            _seed_five_layer_stubs(ok_repo)
            # Allowed whitelist imports per contract A.2.3
            _write_text(
                ok_repo / "src" / "harness" / "tools" / "ok_state.py",
                "from src.runtime.task.state import TaskState\n",
            )
            _write_text(
                ok_repo / "src" / "adapters" / "models" / "ok.py",
                "from src.harness.tools.base import ToolCall\n",
            )
            _write_text(
                ok_repo / "src" / "adapters" / "mcp" / "ok.py",
                "from src.harness.tools.registry import ToolRegistry\n"
                "from src.harness.agent_loop.run_turn import run_turn\n",
            )
            _register_all_src_files(ok_repo)

            violation_cases = [
                (
                    "adapters_storage_imports_harness_memory",
                    "src/adapters/storage/bad.py",
                    "from src.harness.memory.store import MemoryStore\n",
                ),
                (
                    "adapters_models_imports_non_whitelisted_harness",
                    "src/adapters/models/bad_mem.py",
                    "from src.harness.memory.store import MemoryStore\n",
                ),
                (
                    "harness_imports_runtime_session",
                    "src/harness/tools/bad.py",
                    "from src.runtime.session.chat_session import ChatSession\n",
                ),
                (
                    "runtime_imports_client",
                    "src/runtime/session/bad.py",
                    "from src.client.terminal_chat import TerminalChat\n",
                ),
                (
                    "client_imports_app",
                    "src/client/bad.py",
                    "from src.app.chat import run_app\n",
                ),
                (
                    "client_relative_imports_app",
                    "src/client/rel_bad.py",
                    "from ..app import chat\n",
                ),
            ]
            prepared_bad_repos: list[tuple[str, Path]] = []
            for name, rel_file, bad_code in violation_cases:
                bad_repo = Path(tmp) / name
                _seed_five_layer_stubs(bad_repo)
                _write_text(bad_repo / rel_file, bad_code)
                _register_all_src_files(bad_repo)
                prepared_bad_repos.append((name, bad_repo))

            verify_repository = _load_verify_repository()

            ok_report = verify_repository(ok_repo, check_diff=False, run_suites=False)
            self.assertTrue(ok_report["checks"]["architecture_and_budget"]["passed"], msg=str(ok_report))
            self.assertEqual(ok_report["checks"]["architecture_and_budget"]["layer_violations"], [])
            self.assertTrue(ok_report["passed"])

            for name, bad_repo in prepared_bad_repos:
                with self.subTest(case=name):
                    bad_report = verify_repository(bad_repo, check_diff=False, run_suites=False)
                    self.assertFalse(bad_report["passed"], msg=f"{name} unexpectedly passed")
                    arch_check = bad_report["checks"]["architecture_and_budget"]
                    self.assertFalse(arch_check["passed"], msg=f"{name} arch check unexpectedly passed")
                    self.assertTrue(arch_check["layer_violations"], msg=f"{name} missing violation record")

    def test_architecture_budget_rejects_src_exceeding_8000_lines(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "budget_repo"
            _build_minimal_sandbox_repo(repo)
            huge_body = "".join(f"LINE_{idx} = {idx}\n" for idx in range(8001))
            _write_text(repo / "src" / "app" / "huge.py", huge_body)
            _register_all_src_files(repo)

            verify_repository = _load_verify_repository()
            report = verify_repository(repo, check_diff=False, run_suites=False)

            self.assertTrue(report["checks"]["source_contract_mapping"]["passed"])
            arch_check = report["checks"]["architecture_and_budget"]
            self.assertEqual(arch_check["layer_violations"], [])
            self.assertGreater(arch_check["total_src_lines"], 8000)
            self.assertEqual(arch_check["max_src_lines"], 8000)
            self.assertFalse(arch_check["passed"])
            self.assertFalse(report["passed"])

    def test_diff_contract_sync_enforces_contract_update_when_src_changes(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "diff_repo"
            _build_minimal_sandbox_repo(repo)

            verify_repository = _load_verify_repository()

            # 1) src/ modified without docs/contracts/*.md -> fail
            unsynced = verify_repository(
                repo,
                check_diff=True,
                run_suites=False,
                changed_files=["src/app/chat.py"],
            )
            self.assertFalse(unsynced["passed"])
            self.assertFalse(unsynced["checks"]["diff_contract_sync"]["passed"])
            self.assertIn(
                "src/app/chat.py",
                unsynced["checks"]["diff_contract_sync"]["missing_contract_sync"],
            )

            # 2) src/ modified alongside docs/contracts/*.md -> pass
            synced = verify_repository(
                repo,
                check_diff=True,
                run_suites=False,
                changed_files=["src/app/chat.py", "docs/contracts/terminal-client.md"],
            )
            self.assertTrue(synced["checks"]["diff_contract_sync"]["passed"])
            self.assertEqual(synced["checks"]["diff_contract_sync"]["missing_contract_sync"], [])
            self.assertTrue(synced["passed"])

            # 3) Only non-src files modified -> pass
            tests_only = verify_repository(
                repo,
                check_diff=True,
                run_suites=False,
                changed_files=["tests/test_verify_repo.py"],
            )
            self.assertTrue(tests_only["checks"]["diff_contract_sync"]["passed"])
            self.assertEqual(tests_only["checks"]["diff_contract_sync"]["missing_contract_sync"], [])
            self.assertTrue(tests_only["passed"])

    def test_eval_spec_refs_detects_missing_referenced_spec_files(self) -> None:
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "eval_ref_repo"
            _build_minimal_sandbox_repo(repo)
            _write_text(
                repo / "evals" / "tools" / "cases.py",
                "from dataclasses import dataclass\n\n"
                "@dataclass(frozen=True)\n"
                "class FakeCase:\n"
                "    case_id: str\n"
                "    spec_refs: tuple[str, ...]\n\n"
                "def build_live_cases():\n"
                "    return [\n"
                "        FakeCase(\n"
                "            case_id='stale_ref',\n"
                "            spec_refs=('docs/contracts/core.md', 'docs/specs/deleted.md'),\n"
                "        )\n"
                "    ]\n",
            )

            verify_repository = _load_verify_repository()
            report = verify_repository(repo, check_diff=False, run_suites=False)

            self.assertFalse(report["passed"])
            spec_check = report["checks"]["eval_spec_refs"]
            self.assertFalse(spec_check["passed"])
            missing_refs: list[Any] = spec_check["missing_spec_refs"]
            self.assertTrue(
                any("docs/specs/deleted.md" in str(item) for item in missing_refs)
                or "docs/specs/deleted.md" in missing_refs,
                msg=f"Expected docs/specs/deleted.md in {missing_refs!r}",
            )


class OfflineEvalSuiteContractTests(TestCase):
    """Tests for evals/run_eval_suite.py six offline golden evaluation scenarios."""

    def test_run_offline_suite_covers_all_six_golden_scenarios(self) -> None:
        run_offline_suite = _load_run_offline_suite()
        report = run_offline_suite()

        self.assertIsInstance(report, dict)
        self.assertTrue(report["passed"], msg=json.dumps(report, ensure_ascii=False, indent=2))
        self.assertEqual(report["total_scenarios"], 6)
        self.assertEqual(report["passed_scenarios"], 6)
        self.assertIsInstance(report["total_duration_ms"], (int, float))
        self.assertGreaterEqual(report["total_duration_ms"], 0.0)

        scenarios = report["scenarios"]
        self.assertEqual([s["scenario_id"] for s in scenarios], EXPECTED_SCENARIO_IDS)

        for scenario in scenarios:
            sid = scenario["scenario_id"]
            with self.subTest(scenario_id=sid):
                self.assertTrue(scenario["passed"], msg=str(scenario))
                self.assertIsInstance(scenario["duration_ms"], (int, float))
                self.assertGreaterEqual(scenario["duration_ms"], 0.0)
                self.assertEqual(scenario["contract_ref"], EXPECTED_SCENARIO_CONTRACTS[sid])
                self.assertTrue(
                    (PROJECT_ROOT / scenario["contract_ref"]).is_file(),
                    msg=f"Missing contract file: {scenario['contract_ref']}",
                )
                checks = scenario["checks"]
                self.assertIsInstance(checks, dict)
                self.assertGreater(len(checks), 0)
                self.assertTrue(all(isinstance(v, bool) and v is True for v in checks.values()))

    def test_run_eval_suite_cli_json_output(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "evals.run_eval_suite", "--json"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["total_scenarios"], 6)
        self.assertEqual(payload["passed_scenarios"], 6)
        self.assertEqual(
            [s["scenario_id"] for s in payload["scenarios"]],
            EXPECTED_SCENARIO_IDS,
        )
