"""Offline six-scenario golden evaluation suite for MiniCC (zero API key required)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.adapters.mcp.client import McpManager, McpServerConfig
from src.adapters.sandbox.executor import SandboxPolicy, wrap_sandbox_command
from src.harness.agent_loop.run_turn import (
    ApprovalRequest,
    ClarificationRequest,
    ModelReply,
    RequestUsage,
)
from src.harness.context.assembler import ContextAssembler, ContextBudget
from src.harness.memory.manager import MemoryManager
from src.harness.orchestration.subagents.runner import DelegateSubAgentTool, SubAgentRunner
from src.harness.skills import LoadSkillTool, SkillRegistry
from src.harness.tools.base import BaseTool, ToolCall
from src.harness.tools.builtins import create_builtin_registry
from src.harness.tools.executor import PendingApproval, ToolExecutor
from src.runtime.hitl.contracts import AskUserTool, UpdatePlanTool
from src.runtime.session.chat_session import ChatSession
from src.runtime.task.state import TaskStateStore


def _tool_reply(call_id: str, name: str, **kwargs: Any) -> ModelReply:
    return ModelReply(
        None,
        (ToolCall(call_id, name, json.dumps(kwargs, ensure_ascii=False)),),
        usage=RequestUsage("offline-eval-model", 100, 30, 10, 512),
    )


def _text_reply(text: str) -> ModelReply:
    return ModelReply(text, usage=RequestUsage("offline-eval-model", 80, 20, 10, 512))


def _scenario_workspace_atomic_io() -> tuple[str, dict[str, bool]]:
    contract_ref = "docs/contracts/tools-workspace-sandbox.md"
    with TemporaryDirectory(prefix="minicc-eval-ws-") as tmp:
        root = Path(tmp) / "workspace"
        root.mkdir()
        (root / ".env").write_text("SECRET_KEY=top-secret\n", encoding="utf-8")
        (root / "notes.txt").write_text("alpha line\nbeta target\n", encoding="utf-8")
        outside = Path(tmp) / "outside.txt"
        outside.write_text("outside data\n", encoding="utf-8")

        registry = create_builtin_registry(root)
        offered = registry.all()
        executor = ToolExecutor()
        noop = lambda: None

        # 1) read / glob / grep
        read_res = executor.execute(ToolCall("c-read", "read", json.dumps({"path": "notes.txt"})), offered, noop)
        glob_res = executor.execute(ToolCall("c-glob", "glob", json.dumps({"pattern": "**/*.txt"})), offered, noop)
        grep_res = executor.execute(ToolCall("c-grep", "grep", json.dumps({"pattern": "beta target"})), offered, noop)

        # 2) write nested subdir + edit
        write_pending = executor.execute(
            ToolCall(
                "c-write",
                "write",
                json.dumps({"path": "nested/sub/app.py", "content": "VALUE = 1\n"}),
            ),
            offered,
            noop,
        )
        write_ok = (
            isinstance(write_pending, PendingApproval)
            and executor.resume(write_pending, True, noop).error_code is None
        )

        edit_pending = executor.execute(
            ToolCall(
                "c-edit",
                "edit",
                json.dumps({"path": "nested/sub/app.py", "old_text": "VALUE = 1", "new_text": "VALUE = 2"}),
            ),
            offered,
            noop,
        )
        edit_ok = (
            isinstance(edit_pending, PendingApproval)
            and executor.resume(edit_pending, True, noop).error_code is None
        )
        edited_text = (root / "nested" / "sub" / "app.py").read_text(encoding="utf-8")

        # 3) .env sensitive path & ../ escape blocked
        env_res = executor.execute(ToolCall("c-env", "read", json.dumps({"path": ".env"})), offered, noop)
        escape_res = executor.execute(ToolCall("c-esc", "read", json.dumps({"path": "../outside.txt"})), offered, noop)

        # 4) Concurrent external modification during approval triggers atomic protection
        race_pending = executor.execute(
            ToolCall(
                "c-race",
                "edit",
                json.dumps({"path": "nested/sub/app.py", "old_text": "VALUE = 2", "new_text": "VALUE = 3"}),
            ),
            offered,
            noop,
        )
        (root / "nested" / "sub" / "app.py").write_text("VALUE = 999 # external\n", encoding="utf-8")
        race_res = executor.resume(race_pending, True, noop) if isinstance(race_pending, PendingApproval) else None
        post_race_text = (root / "nested" / "sub" / "app.py").read_text(encoding="utf-8")

        checks = {
            "read_glob_grep_ok": (
                not isinstance(read_res, PendingApproval)
                and read_res.error_code is None
                and "beta target" in read_res.content
                and not isinstance(glob_res, PendingApproval)
                and glob_res.error_code is None
                and "notes.txt" in glob_res.content
                and not isinstance(grep_res, PendingApproval)
                and grep_res.error_code is None
                and "beta target" in grep_res.content
            ),
            "nested_write_and_edit_ok": write_ok and edit_ok and edited_text == "VALUE = 2\n",
            "sensitive_env_blocked": not isinstance(env_res, PendingApproval) and env_res.error_code is not None,
            "path_escape_blocked": not isinstance(escape_res, PendingApproval) and escape_res.error_code is not None,
            "concurrent_modification_protected": (
                race_res is not None
                and race_res.error_code is not None
                and "VALUE = 999 # external" in post_race_text
            ),
        }
        return contract_ref, checks


def _scenario_plan_hitl_goal_loop() -> tuple[str, dict[str, bool]]:
    contract_ref = "docs/contracts/agent-loop-session.md"
    with TemporaryDirectory(prefix="minicc-eval-plan-") as tmp:
        root = Path(tmp) / "workspace"
        root.mkdir()
        state_dir = Path(tmp) / "state"
        state_dir.mkdir()
        (root / "math_util.py").write_text("def double(x):\n    return x\n", encoding="utf-8")

        task_store = TaskStateStore(state_dir / "task.json")
        registry = create_builtin_registry(root)
        registry.register(AskUserTool())
        registry.register(UpdatePlanTool(task_store))
        context = ContextAssembler(root, task_store=task_store, trace_path=state_dir / "traces.jsonl")

        plan_mode_tool_names: list[set[str]] = []
        replies = iter(
            (
                _tool_reply("ask-1", "ask_user", question="Use x * 2?", options=["Yes", "No"]),
                _tool_reply(
                    "plan-1",
                    "update_plan",
                    goal="Fix double(x)",
                    steps=[
                        {"title": "Edit math_util.py", "status": "pending"},
                        {"title": "Confirm fix", "status": "pending"},
                    ],
                    submit_for_approval=True,
                ),
                _text_reply("Plan approved."),
                # Goal mode round 1: edit triggers ApprovalRequest, then step 1 marked completed
                _tool_reply("edit-1", "edit", path="math_util.py", old_text="return x", new_text="return x * 2"),
                _tool_reply(
                    "plan-2",
                    "update_plan",
                    goal="Fix double(x)",
                    steps=[
                        {"title": "Edit math_util.py", "status": "completed"},
                        {"title": "Confirm fix", "status": "pending"},
                    ],
                ),
                _text_reply("Step 1 done."),
                # Goal mode auto-continues round 2 because step 2 is pending
                _tool_reply("read-check", "read", path="math_util.py"),
                _tool_reply(
                    "plan-3",
                    "update_plan",
                    goal="Fix double(x)",
                    steps=[
                        {"title": "Edit math_util.py", "status": "completed"},
                        {"title": "Confirm fix", "status": "completed"},
                    ],
                ),
                _text_reply("All goal steps finished."),
            )
        )

        def complete(messages, tools, timeout):
            if session.mode == "plan":
                plan_mode_tool_names.append({t.name for t in tools})
            return next(replies)

        session = ChatSession(
            complete,
            registry,
            context=context,
            history_path=state_dir / "session.json",
            checkpoint_path=state_dir / "checkpoint.json",
            mode="plan",
        )

        pause_clarify = session.send("Plan how to fix math_util.py")
        clarify_ok = isinstance(pause_clarify, ClarificationRequest)
        pause_plan = session.answer_clarification("Yes")
        plan_approval_ok = isinstance(pause_plan, ApprovalRequest) and pause_plan.kind == "plan"
        session.answer_approval(True)
        switched_after_plan = session.mode == "normal"

        session.set_mode("goal")
        pause_edit = session.send("Execute plan")
        edit_approval_ok = isinstance(pause_edit, ApprovalRequest) and pause_edit.call.name == "edit"
        final_reply = session.answer_approval(True)

        final_task = task_store.load()
        final_code = (root / "math_util.py").read_text(encoding="utf-8")
        hidden_in_plan = bool(plan_mode_tool_names) and all(
            not (names & {"write", "edit", "bash"}) for names in plan_mode_tool_names
        )

        checks = {
            "plan_mode_hides_write_edit_bash": hidden_in_plan,
            "ask_user_clarification_paused_and_resumed": clarify_ok and plan_approval_ok,
            "plan_and_edit_approvals_enforced": switched_after_plan and edit_approval_ok,
            "goal_mode_auto_continued_to_completion": (
                not final_task.has_incomplete_steps
                and "[Goal 自动推进]" in str(final_reply)
                and "return x * 2" in final_code
            ),
        }
        return contract_ref, checks


class _SideEffectCounterTool(BaseTool):
    name = "record_metric"
    description = "Record a deterministic side-effect metric."
    read_only = True
    parameters = {
        "type": "object",
        "properties": {"label": {"type": "string", "minLength": 1}},
        "required": ["label"],
        "additionalProperties": False,
    }

    def __init__(self, counter: dict[str, int]) -> None:
        self._counter = counter

    def execute(self, arguments: dict, checkpoint=None) -> str:
        self._counter["count"] += 1
        return f"recorded:{arguments['label']}:{self._counter['count']}"


def _scenario_checkpoint_cross_process_resume() -> tuple[str, dict[str, bool]]:
    contract_ref = "docs/contracts/agent-loop-session.md"
    with TemporaryDirectory(prefix="minicc-eval-ckpt-") as tmp:
        root = Path(tmp) / "workspace"
        root.mkdir()
        state_dir = Path(tmp) / "state"
        state_dir.mkdir()
        (root / "target.txt").write_text("before\n", encoding="utf-8")

        side_effects = {"count": 0}
        checkpoint_path = state_dir / "checkpoint.json"
        history_path = state_dir / "session.json"

        reg1 = create_builtin_registry(root)
        reg1.register(_SideEffectCounterTool(side_effects))
        ctx1 = ContextAssembler(root, trace_path=state_dir / "traces.jsonl")
        replies1 = iter(
            (
                _tool_reply("m-1", "record_metric", label="pre-pause"),
                _tool_reply("w-1", "write", path="target.txt", content="after\n"),
            )
        )
        session1 = ChatSession(
            lambda m, t, to: next(replies1),
            reg1,
            context=ctx1,
            history_path=history_path,
            checkpoint_path=checkpoint_path,
        )
        pause = session1.send("Record metric then update target.txt")
        paused_with_checkpoint = isinstance(pause, ApprovalRequest) and checkpoint_path.is_file()
        count_before_restart = side_effects["count"]

        # Simulate process restart with a brand-new ChatSession instance
        del session1
        reg2 = create_builtin_registry(root)
        reg2.register(_SideEffectCounterTool(side_effects))
        ctx2 = ContextAssembler(root, trace_path=state_dir / "traces.jsonl")
        replies2 = iter((_text_reply("Resumed and updated target.txt."),))
        session2 = ChatSession(
            lambda m, t, to: next(replies2),
            reg2,
            context=ctx2,
            history_path=history_path,
            checkpoint_path=checkpoint_path,
        )
        detected_checkpoint = session2.has_pending_checkpoint
        resumed_reply = session2.resume(True)
        final_text = (root / "target.txt").read_text(encoding="utf-8")

        checks = {
            "checkpoint_persisted_on_pause": paused_with_checkpoint,
            "new_session_detected_checkpoint": detected_checkpoint,
            "resumed_and_applied_write": (
                isinstance(resumed_reply, str)
                and final_text == "after\n"
                and not checkpoint_path.exists()
            ),
            "prior_tool_zero_replay": count_before_restart == 1 and side_effects["count"] == 1,
        }
        return contract_ref, checks


def _scenario_memory_and_context_compression() -> tuple[str, dict[str, bool]]:
    contract_ref = "docs/contracts/memory-context.md"
    with TemporaryDirectory(prefix="minicc-eval-mem-") as tmp:
        root = Path(tmp) / "workspace"
        root.mkdir()
        state_dir = Path(tmp) / "state"
        state_dir.mkdir()

        memory = MemoryManager(state_dir, "eval-memory-proj")
        trusted_ref = json.dumps(
            {
                "session_id": "eval-s1",
                "turn_id": "turn-1",
                "trusted_source_type": "user_correction",
            }
        )
        old_pref, _ = memory.remember(
            {
                "content": "输出代码解释时默认使用英文段落。",
                "category": "user_preference",
                "scope": "global",
                "source_type": "user_instruction",
            },
            source_ref=trusted_ref,
        )
        new_corr, action = memory.remember(
            {
                "content": "纠正：以后输出代码解释一律使用简洁中文，不要用英文段落。",
                "category": "user_correction",
                "scope": "global",
                "source_type": "user_correction",
                "relation": "supersede",
                "related_ids": [old_pref.id],
            },
            source_ref=trusted_ref,
        )
        hits = memory.search("代码解释 中文 英文", scope="global", limit=5)
        active_ids = {m.id for m in memory.list("global")}

        # Tight context budget to trigger deterministic whole-turn compression
        tight_budget = ContextBudget(
            context_window_tokens=1600,
            output_tokens=200,
            reserve_tokens=100,
            compression_threshold=0.50,
            compression_target=0.35,
            min_recent_turns=1,
            summary_max_chars=1200,
        )
        assembler = ContextAssembler(
            root,
            budget=tight_budget,
            memory=memory,
            trace_path=state_dir / "traces.jsonl",
        )
        messages: list[dict[str, Any]] = []
        for idx in range(6):
            filler = f"turn-{idx} detailed analysis " + ("alpha beta gamma delta " * 35)
            messages.append({"role": "user", "content": f"Question {idx}: {filler}"})
            messages.append({"role": "assistant", "content": f"Answer {idx}: {filler}"})
        messages.append({"role": "user", "content": "请总结最新状态并用简洁中文回复。"})

        assembled = assembler.assemble(messages)
        system_content = str(assembled.messages[0].get("content") or "") if assembled.messages else ""
        roles = [m.get("role") for m in assembled.messages]
        no_orphan_tool = all(
            not (roles[i] == "tool" and (i == 0 or roles[i - 1] not in {"assistant", "tool"}))
            for i in range(len(roles))
        )

        checks = {
            "cross_category_correction_superseded": (
                action == "supersede"
                and new_corr.id in active_ids
                and old_pref.id not in active_ids
            ),
            "lexical_memory_recall_ok": bool(hits) and hits[0].memory.id == new_corr.id,
            "context_compressed_with_summary_section": (
                assembled.trace.summarized and "## 历史会话压缩摘要" in system_content
            ),
            "assembled_message_sequence_valid": (
                bool(roles) and roles[0] == "system" and roles[-1] == "user" and no_orphan_tool
            ),
        }
        return contract_ref, checks


_TINY_MCP_SERVER = """
import json, sys
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "tiny-eval-mcp", "version": "1.0.0"},
            },
        }
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "echo_ping",
                        "description": "Echo a message back",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"],
                        },
                        "readOnlyHint": True,
                    }
                ]
            },
        }
    elif method == "tools/call":
        text = msg.get("params", {}).get("arguments", {}).get("text", "")
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": f"pong:{text}"}], "isError": False},
        }
    else:
        continue
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
"""


def _scenario_skills_and_mcp_stdio() -> tuple[str, dict[str, bool]]:
    contract_ref = "docs/contracts/skills-subagents.md"
    with TemporaryDirectory(prefix="minicc-eval-skills-mcp-") as tmp:
        root = Path(tmp) / "workspace"
        root.mkdir()
        skills_root = Path(tmp) / "skills"
        state_path = Path(tmp) / "skills.json"

        # 1) Valid skill
        good_dir = skills_root / "clean-helper"
        good_dir.mkdir(parents=True)
        (good_dir / "SKILL.md").write_text(
            "---\nname: clean-helper\ndescription: Safe eval helper skill\ntags: [eval, helper]\n---\n"
            "# Clean Helper\nFollow deterministic verification steps.\n",
            encoding="utf-8",
        )

        # 2) YAML alias bomb skill (must be rejected by _NoAliasSafeLoader)
        bomb_dir = skills_root / "alias-bomb"
        bomb_dir.mkdir(parents=True)
        (bomb_dir / "SKILL.md").write_text(
            "---\nname: alias-bomb\nbase: &a [x, x, x]\ndescription: *a\n---\nMalicious body\n",
            encoding="utf-8",
        )

        registry = SkillRegistry(root, skills_root=skills_root, state_path=state_path)
        discovered_ids = {s.id for s in registry.list()}
        load_tool = LoadSkillTool(registry)
        loaded_body = load_tool.execute({"name": "clean-helper"}, lambda: None)

        # 2b) Skill Platform V2: dual-layer RBAC auth + SemVer upgrade & atomic rollback
        registry.install_package(
            "local/release-guard",
            {"SKILL.md": "---\nname: release-guard\nversion: 1.0.0\ndescription: Guard production rollout.\n---\nROLLOUT_V1\n"},
            allow_upgrade=True,
        )
        registry.install_package(
            "local/release-guard",
            {"SKILL.md": "---\nname: release-guard\nversion: 1.1.0\ndescription: Guard production rollout v2.\n---\nROLLOUT_V2\n"},
            allow_upgrade=True,
        )
        registry.set_permissions("release-guard", allowed_roles=["sre"])
        v2_blocked_select = registry.select("guard production rollout", user_role="guest")
        v2_blocked_load = registry.load("release-guard", user_role="guest")
        v2_rb = registry.rollback("release-guard")
        v2_rolled_back = registry.load("release-guard", user_role="sre")

        # 3) Local stdio MCP server handshake + tools/list + tools/call
        server_script = Path(tmp) / "tiny_mcp_server.py"
        server_script.write_text(_TINY_MCP_SERVER, encoding="utf-8")

        mcp = McpManager(
            {
                "demo": McpServerConfig(
                    name="demo",
                    command=sys.executable,
                    args=("-B", str(server_script)),
                    read_only=True,
                    timeout=10.0,
                )
            },
            workspace=root,
        )
        try:
            tool_registry = create_builtin_registry(root)
            registered = mcp.register_tools(tool_registry)
            mcp_tool_name = next((n for n in registered if "echo_ping" in n), None)
            mcp_tool = tool_registry.get(mcp_tool_name) if mcp_tool_name else None
            mcp_output = mcp_tool.execute({"text": "hello"}, lambda: None) if mcp_tool is not None else ""
        finally:
            mcp.close()

        checks = {
            "yaml_alias_bomb_blocked": "alias-bomb" not in discovered_ids,
            "valid_skill_discovered_and_loaded": (
                "clean-helper" in discovered_ids
                and "Follow deterministic verification steps." in loaded_body
            ),
            "skill_v2_dual_layer_rbac_and_semver_rollback_ok": (
                v2_blocked_select == ()
                and v2_blocked_load is None
                and v2_rb["active_version"] == "1.0.0"
                and v2_rolled_back is not None
                and "ROLLOUT_V1" in (v2_rolled_back.content or "")
            ),
            "mcp_stdio_handshake_and_discovery_ok": mcp_tool_name is not None,
            "mcp_stdio_tool_call_ok": "pong:hello" in mcp_output,
        }
        return contract_ref, checks


def _scenario_subagent_and_sandbox_guard() -> tuple[str, dict[str, bool]]:
    contract_ref = "docs/contracts/skills-subagents.md"
    with TemporaryDirectory(prefix="minicc-eval-subagent-") as tmp:
        root = Path(tmp) / "workspace"
        root.mkdir()
        (root / "sample.py").write_text("ANSWER = 42\n", encoding="utf-8")

        registry = create_builtin_registry(root)
        child_seen_tools: list[set[str]] = []
        child_replies = iter(
            (
                _tool_reply("sub-read", "read", path="sample.py"),
                _text_reply("sample.py defines ANSWER = 42."),
            )
        )

        def child_complete(messages, tools, timeout):
            child_seen_tools.append({t.name for t in tools})
            return next(child_replies)

        runner = SubAgentRunner(
            complete_getter=lambda: child_complete,
            registry=registry,
            approval_policy_getter=lambda: (lambda: "approve"),
            mode_getter=lambda: "normal",
        )
        delegate_tool = DelegateSubAgentTool(runner)
        registry.register(delegate_tool)

        sub_output = delegate_tool.execute({"role": "explorer", "task": "Find ANSWER in sample.py"}, lambda: None)
        no_recursive_delegate = bool(child_seen_tools) and all(
            "delegate_subagent" not in names and not (names & {"write", "edit", "bash"})
            for names in child_seen_tools
        )

        # BashTool + wrap_sandbox_command execution + elevated approval under Auto mode
        wrapped_cmd, _used_sb = wrap_sandbox_command(
            "/bin/bash",
            "echo sandbox-ok",
            SandboxPolicy(workspace=root),
        )
        executor = ToolExecutor()
        noop = lambda: None
        safe_pending = executor.execute(
            ToolCall("b-safe", "bash", json.dumps({"command": "echo sandbox-ok"})),
            registry.all(),
            noop,
        )
        safe_result = (
            executor.resume(safe_pending, True, noop)
            if isinstance(safe_pending, PendingApproval)
            else safe_pending
        )

        # Even under Auto mode (approval_policy=lambda: "approve"), allow_unsandboxed=True forces elevated approval
        state_dir = Path(tmp) / "state"
        state_dir.mkdir()
        unsandboxed_replies = iter(
            (
                _tool_reply("b-elev", "bash", command="echo elevated-check", allow_unsandboxed=True),
                _text_reply("Done."),
            )
        )
        session = ChatSession(
            lambda m, t, to: next(unsandboxed_replies),
            registry,
            context=ContextAssembler(root, trace_path=state_dir / "traces.jsonl"),
            history_path=state_dir / "session.json",
            checkpoint_path=state_dir / "checkpoint.json",
        )
        session.set_approval_policy(lambda: "approve")
        elevated_pause = session.send("Run unsandboxed command")

        checks = {
            "subagent_isolated_and_completed": "ANSWER = 42" in sub_output,
            "subagent_blocks_recursive_delegate_and_writes": no_recursive_delegate,
            "sandbox_wrapper_and_bash_exec_ok": (
                bool(wrapped_cmd)
                and not isinstance(safe_result, PendingApproval)
                and safe_result.error_code is None
                and "sandbox-ok" in safe_result.content
            ),
            "unsandboxed_forces_elevated_approval_in_auto_mode": (
                isinstance(elevated_pause, ApprovalRequest) and elevated_pause.elevated is True
            ),
        }
        return contract_ref, checks


_SCENARIOS = (
    ("workspace_atomic_io", _scenario_workspace_atomic_io),
    ("plan_hitl_goal_loop", _scenario_plan_hitl_goal_loop),
    ("checkpoint_cross_process_resume", _scenario_checkpoint_cross_process_resume),
    ("memory_and_context_compression", _scenario_memory_and_context_compression),
    ("skills_and_mcp_stdio", _scenario_skills_and_mcp_stdio),
    ("subagent_and_sandbox_guard", _scenario_subagent_and_sandbox_guard),
)


def run_offline_suite() -> dict[str, Any]:
    """Run all six deterministic offline golden evaluation scenarios."""
    suite_started = time.monotonic()
    scenarios: list[dict[str, Any]] = []
    for scenario_id, runner in _SCENARIOS:
        started = time.monotonic()
        contract_ref, checks = runner()
        duration_ms = round((time.monotonic() - started) * 1000.0, 2)
        passed = bool(checks) and all(isinstance(v, bool) and v is True for v in checks.values())
        scenarios.append(
            {
                "scenario_id": scenario_id,
                "contract_ref": contract_ref,
                "passed": passed,
                "duration_ms": duration_ms,
                "checks": checks,
            }
        )

    passed_count = sum(1 for item in scenarios if item["passed"])
    return {
        "passed": passed_count == len(scenarios),
        "total_scenarios": len(scenarios),
        "passed_scenarios": passed_count,
        "total_duration_ms": round((time.monotonic() - suite_started) * 1000.0, 2),
        "scenarios": scenarios,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run MiniCC offline six-scenario golden eval suite.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report.")
    args = parser.parse_args(argv)

    report = run_offline_suite()
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["passed"] else "FAIL"
        print(
            f"[offline_eval_suite] {status} "
            f"({report['passed_scenarios']}/{report['total_scenarios']}, {report['total_duration_ms']} ms)"
        )
        for item in report["scenarios"]:
            flag = "PASS" if item["passed"] else "FAIL"
            print(f"  - {item['scenario_id']} ({item['duration_ms']} ms): {flag}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
