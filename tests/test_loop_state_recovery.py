"""Wave 2 TDD contract tests for multi-worker concurrency, verified checkpoints, WAL replay, loop guards, and dynamic re-planning."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase

from src.harness.agent_loop.run_turn import (
    ApprovalRequest,
    ModelReply,
    ModelRequestError,
    RequestUsage,
    RetryRequest,
    TurnLimits,
    TurnRecord,
    run_turn,
)
from src.harness.context.assembler import ContextAssembler
from src.harness.memory.manager import MemoryManager
from src.harness.tools.base import BaseTool, ToolCall
from src.harness.tools.registry import ToolRegistry
from src.runtime.hitl.contracts import AskUserTool, UpdatePlanTool
from src.runtime.session.chat_session import ChatSession
from src.runtime.task.state import PlanStep, TaskStateStore


def _tool_reply(
    call_id: str,
    name: str,
    arguments: dict,
    *,
    usage: RequestUsage | None = None,
) -> ModelReply:
    return ModelReply(
        None,
        (ToolCall(call_id, name, json.dumps(arguments, ensure_ascii=False)),),
        usage=usage,
    )


class _CountingTool(BaseTool):
    """Configurable test tool tracking real execute() invocations."""

    parameters = {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        name: str,
        *,
        read_only: bool = False,
        idempotent: bool = False,
        on_execute=None,
    ) -> None:
        self.name = name
        self.description = f"Test tool {name}"
        self.read_only = read_only
        self.idempotent = idempotent
        self.on_execute = on_execute
        self.calls: list[dict] = []

    def execute(self, arguments: dict, checkpoint) -> str:
        checkpoint()
        self.calls.append(dict(arguments))
        if self.on_execute is not None:
            self.on_execute(arguments)
        return f"{self.name}:{arguments['value']}"


class ConcurrencyAndLeaseTests(TestCase):
    """QA 1: Multi-worker single-writer protection (CAS version lock + FileLease)."""

    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_dir = Path(self.temp.name) / "state"
        self.state_dir.mkdir()

    def test_cas_write_json_increments_version_and_rejects_stale_writer(self) -> None:
        from src.adapters.storage.json_file import (
            StateVersionConflictError,
            cas_write_json,
            read_json,
        )

        target = self.state_dir / "state.json"
        v1 = cas_write_json(target, {"step": "one"}, expected_version=0)
        self.assertEqual(v1["version"], 1)
        self.assertEqual(read_json(target, {})["version"], 1)

        v2 = cas_write_json(target, {"step": "two"}, expected_version=1)
        self.assertEqual(v2["version"], 2)
        self.assertEqual(read_json(target, {})["step"], "two")

        with self.assertRaises(StateVersionConflictError):
            cas_write_json(target, {"step": "stale-overwrite"}, expected_version=1)

        # Latest persisted payload must remain untouched after conflict.
        persisted = read_json(target, {})
        self.assertEqual(persisted["version"], 2)
        self.assertEqual(persisted["step"], "two")

    def test_task_state_store_detects_concurrent_version_conflict(self) -> None:
        from src.adapters.storage.json_file import StateVersionConflictError

        task_path = self.state_dir / "task.json"
        store_a = TaskStateStore(task_path)
        store_b = TaskStateStore(task_path)

        initial = store_a.update_plan(
            goal="Initial goal",
            steps=[{"title": "Step 1", "status": "pending"}],
        )
        self.assertEqual(initial.version, 1)

        snap_a = store_a.load()
        snap_b = store_b.load()
        self.assertEqual(snap_a.version, 1)
        self.assertEqual(snap_b.version, 1)

        snap_a.goal = "Worker A goal"
        saved_a = store_a.save(snap_a, expected_version=1)
        self.assertEqual(saved_a.version, 2)

        snap_b.goal = "Worker B stale goal"
        with self.assertRaises(StateVersionConflictError):
            store_b.save(snap_b, expected_version=1)

        latest = store_a.load()
        self.assertEqual(latest.version, 2)
        self.assertEqual(latest.goal, "Worker A goal")

    def test_file_lease_enforces_single_writer_and_allows_expired_or_released_takeover(self) -> None:
        from src.adapters.storage.json_file import FileLease, LeaseBusyError

        lease_path = self.state_dir / "run.lease.json"
        lease_1 = FileLease(lease_path, owner_id="worker-1", ttl_seconds=0.12)
        lease_2 = FileLease(lease_path, owner_id="worker-2", ttl_seconds=0.12)

        lease_1.acquire()
        with self.assertRaises(LeaseBusyError):
            lease_2.acquire()

        # After TTL expires, worker-2 can preempt and take over the lease.
        time.sleep(0.16)
        lease_2.acquire()
        with self.assertRaises(LeaseBusyError):
            lease_1.acquire()

        # After normal release, worker-1 can acquire immediately.
        lease_2.release()
        lease_1.acquire()
        lease_1.release()


class VerifiedSnapshotAndRecoveryTests(TestCase):
    """QA 2: Verified dual-slot snapshot (.bak fallback) and crash recovery from running checkpoint."""

    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_dir = Path(self.temp.name) / "state"
        self.state_dir.mkdir()

    def test_verified_snapshot_falls_back_to_bak_on_checksum_tamper_or_corrupt_json(self) -> None:
        from src.adapters.storage.json_file import (
            read_verified_snapshot,
            write_verified_snapshot,
        )

        snap_path = self.state_dir / "checkpoint.json"
        write_verified_snapshot(snap_path, {"step": 1, "note": "good-v1"})
        write_verified_snapshot(snap_path, {"step": 2, "note": "good-v2"})

        self.assertEqual(read_verified_snapshot(snap_path), {"step": 2, "note": "good-v2"})
        bak_path = snap_path.with_suffix(snap_path.suffix + ".bak")
        self.assertTrue(bak_path.exists())

        # Case 1: Tamper payload without updating sha256 -> must fall back to .bak (good-v1).
        raw = json.loads(snap_path.read_text(encoding="utf-8"))
        self.assertIn("sha256", raw)
        raw["payload"]["note"] = "tampered-v2"
        snap_path.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual(read_verified_snapshot(snap_path), {"step": 1, "note": "good-v1"})

        # Case 2: Corrupt primary file with invalid JSON -> must still fall back to .bak.
        snap_path.write_text("{corrupt-json", encoding="utf-8")
        self.assertEqual(read_verified_snapshot(snap_path), {"step": 1, "note": "good-v1"})

    def test_chat_session_persists_step_checkpoint_and_recovers_after_crash_when_lease_expired(self) -> None:
        from src.adapters.storage.json_file import read_verified_snapshot

        history_path = self.state_dir / "session.json"
        checkpoint_path = self.state_dir / "checkpoint.json"
        lease_path = self.state_dir / "run.lease.json"

        tool = _CountingTool("inspect", read_only=True, idempotent=True)
        observed_checkpoint: dict = {}
        call_index = 0

        def crashing_complete(messages, offered, timeout):
            nonlocal call_index
            call_index += 1
            if call_index == 1:
                return _tool_reply(
                    "c1",
                    "inspect",
                    {"value": "alpha"},
                    usage=RequestUsage("test-model", 20, 10, 0, 50, cost_usd=0.002),
                )
            # Capture the step checkpoint written during running turn, then simulate abrupt crash.
            observed_checkpoint.update(read_verified_snapshot(checkpoint_path) or {})
            raise SystemExit("simulated worker crash")

        session_1 = ChatSession(
            crashing_complete,
            ToolRegistry((tool,)),
            history_path=history_path,
            checkpoint_path=checkpoint_path,
        )
        with self.assertRaises(SystemExit):
            session_1.send("Inspect alpha and summarize")

        # Per-step checkpoint must have been persisted atomically with full running state.
        self.assertEqual(observed_checkpoint.get("state"), "running")
        self.assertGreaterEqual(observed_checkpoint.get("current_step", 0), 1)
        self.assertIn("usage", observed_checkpoint)
        self.assertIn("tool_ledger", observed_checkpoint)
        self.assertIn("messages", observed_checkpoint)
        self.assertEqual(observed_checkpoint["tool_ledger"]["c1"]["status"], "completed")

        # Expire the crashed worker's lease to allow a new worker to take over.
        if lease_path.exists():
            lease_data = json.loads(lease_path.read_text(encoding="utf-8"))
            lease_data["expires_at"] = time.time() - 10.0
            lease_path.write_text(json.dumps(lease_data), encoding="utf-8")

        # Restarted session detects pending running checkpoint and resumes from current_step.
        seen_messages_on_resume: list[dict] = []

        def resumed_complete(messages, offered, timeout):
            seen_messages_on_resume.extend(messages)
            return ModelReply("Recovered summary for alpha")

        session_2 = ChatSession(
            resumed_complete,
            ToolRegistry((tool,)),
            history_path=history_path,
            checkpoint_path=checkpoint_path,
        )
        self.assertTrue(session_2.has_pending_checkpoint)

        final_reply = session_2.resume()
        self.assertEqual(final_reply, "Recovered summary for alpha")
        self.assertFalse(session_2.has_pending_checkpoint)
        # Step 1 result was preserved and tool was NOT executed a second time.
        self.assertEqual(len(tool.calls), 1)
        self.assertTrue(
            any(m.get("role") == "tool" and "inspect:alpha" in (m.get("content") or "") for m in seen_messages_on_resume)
        )


class WalToolLedgerReplayTests(TestCase):
    """QA 3: WAL tool_ledger lifecycle and idempotent/safe resume behavior."""

    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_dir = Path(self.temp.name) / "state"
        self.state_dir.mkdir()

    def test_tool_ledger_writes_started_before_execute_and_completed_after(self) -> None:
        statuses_during_exec: list[str] = []
        turn = TurnRecord(messages=[{"role": "user", "content": "Run tool"}])

        def inspect_ledger(_args):
            entry = turn.tool_ledger.get("c1", {})
            statuses_during_exec.append(str(entry.get("status")))

        tool = _CountingTool("probe", read_only=True, on_execute=inspect_ledger)
        replies = iter((
            _tool_reply("c1", "probe", {"value": "ok"}),
            ModelReply("All done"),
        ))
        driver = run_turn(
            [],
            turn,
            lambda m, t, to: next(replies),
            ToolRegistry((tool,)),
            TurnLimits(),
        )
        with self.assertRaises(StopIteration) as done:
            next(driver)

        self.assertEqual(done.exception.value, "All done")
        self.assertEqual(statuses_during_exec, ["started"])
        self.assertEqual(turn.tool_ledger["c1"]["status"], "completed")
        self.assertIn("probe:ok", str(turn.tool_ledger["c1"].get("result", "")))

    def test_resume_reuses_completed_tool_ledger_without_reexecuting_side_effect(self) -> None:
        from src.adapters.storage.json_file import write_verified_snapshot

        history_path = self.state_dir / "session.json"
        checkpoint_path = self.state_dir / "checkpoint.json"
        side_effect_tool = _CountingTool("deploy", read_only=False, idempotent=False)

        # Simulate crash right after tool finished and wrote status="completed" to WAL,
        # before the assistant turn could continue to the next model request.
        write_verified_snapshot(
            checkpoint_path,
            {
                "session_id": "s-wal-completed",
                "mode": "normal",
                "turn_id": "t-wal-1",
                "state": "running",
                "current_step": 1,
                "retry_count": 0,
                "model_requests": 1,
                "goal_remaining_rounds": 0,
                "usage": [],
                "tool_ledger": {
                    "call-deploy-1": {
                        "call_id": "call-deploy-1",
                        "name": "deploy",
                        "idempotency_key": "deploy:v1",
                        "status": "completed",
                        "result": "deploy:cached-output",
                    }
                },
                "messages": [
                    {"role": "user", "content": "Deploy v1"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"call_id": "call-deploy-1", "name": "deploy", "arguments": '{"value": "v1"}'}
                        ],
                    },
                ],
                "pause": None,
            },
        )

        seen_tool_contents: list[str] = []

        def complete(messages, offered, timeout):
            seen_tool_contents.extend(m["content"] for m in messages if m["role"] == "tool" and m.get("content"))
            return ModelReply("Deployment confirmed from cached ledger")

        session = ChatSession(
            complete,
            ToolRegistry((side_effect_tool,)),
            history_path=history_path,
            checkpoint_path=checkpoint_path,
        )
        self.assertTrue(session.has_pending_checkpoint)
        reply = session.resume()
        self.assertEqual(reply, "Deployment confirmed from cached ledger")
        self.assertEqual(len(side_effect_tool.calls), 0)
        self.assertTrue(any("deploy:cached-output" in text for text in seen_tool_contents))

    def test_resume_replays_started_idempotent_or_readonly_tool_automatically(self) -> None:
        from src.adapters.storage.json_file import write_verified_snapshot

        history_path = self.state_dir / "session.json"
        checkpoint_path = self.state_dir / "checkpoint.json"
        safe_tool = _CountingTool("fetch", read_only=True, idempotent=True)

        write_verified_snapshot(
            checkpoint_path,
            {
                "session_id": "s-wal-safe",
                "mode": "normal",
                "turn_id": "t-wal-2",
                "state": "running",
                "current_step": 1,
                "retry_count": 0,
                "model_requests": 1,
                "goal_remaining_rounds": 0,
                "usage": [],
                "tool_ledger": {
                    "call-fetch-1": {
                        "call_id": "call-fetch-1",
                        "name": "fetch",
                        "idempotency_key": "fetch:doc",
                        "status": "started",
                        "result": None,
                    }
                },
                "messages": [
                    {"role": "user", "content": "Fetch doc"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"call_id": "call-fetch-1", "name": "fetch", "arguments": '{"value": "doc"}'}
                        ],
                    },
                ],
                "pause": None,
            },
        )

        session = ChatSession(
            lambda m, t, to: ModelReply("Fetched successfully after safe replay"),
            ToolRegistry((safe_tool,)),
            history_path=history_path,
            checkpoint_path=checkpoint_path,
        )
        self.assertTrue(session.has_pending_checkpoint)
        reply = session.resume()
        self.assertEqual(reply, "Fetched successfully after safe replay")
        self.assertEqual(len(safe_tool.calls), 1)

    def test_resume_requires_approval_for_started_non_idempotent_side_effect_tool(self) -> None:
        from src.adapters.storage.json_file import write_verified_snapshot

        history_path = self.state_dir / "session.json"
        checkpoint_path = self.state_dir / "checkpoint.json"
        risky_tool = _CountingTool("charge_card", read_only=False, idempotent=False)

        write_verified_snapshot(
            checkpoint_path,
            {
                "session_id": "s-wal-risky",
                "mode": "normal",
                "turn_id": "t-wal-3",
                "state": "running",
                "current_step": 1,
                "retry_count": 0,
                "model_requests": 1,
                "goal_remaining_rounds": 0,
                "usage": [],
                "tool_ledger": {
                    "call-charge-1": {
                        "call_id": "call-charge-1",
                        "name": "charge_card",
                        "idempotency_key": "charge_card:100",
                        "status": "started",
                        "result": None,
                    }
                },
                "messages": [
                    {"role": "user", "content": "Charge 100"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"call_id": "call-charge-1", "name": "charge_card", "arguments": '{"value": "100"}'}
                        ],
                    },
                ],
                "pause": None,
            },
        )

        session = ChatSession(
            lambda m, t, to: ModelReply("Handled after human confirmation"),
            ToolRegistry((risky_tool,)),
            history_path=history_path,
            checkpoint_path=checkpoint_path,
        )
        # Even in auto-approve policy, an interrupted non-idempotent side-effect must NOT silently replay.
        session.set_approval_policy(lambda: "approve")
        self.assertTrue(session.has_pending_checkpoint)

        pause = session.resume()
        self.assertIsInstance(pause, ApprovalRequest)
        self.assertEqual(pause.call.call_id, "call-charge-1")
        self.assertEqual(len(risky_tool.calls), 0)

        # User denies duplicate execution -> tool still never executed.
        final_reply = session.answer_approval(False)
        self.assertEqual(final_reply, "Handled after human confirmation")
        self.assertEqual(len(risky_tool.calls), 0)


class LoopGuardAndBudgetTests(TestCase):
    """QA 4: Token/Cost budget circuit breaker and multi-step oscillation loop detection."""

    def test_max_total_tokens_triggers_budget_breaker_into_final_only(self) -> None:
        tool = _CountingTool("ping", read_only=True)
        offered_counts: list[int] = []
        replies = iter((
            _tool_reply(
                "c1",
                "ping",
                {"value": "1"},
                usage=RequestUsage("m", 70, 50, 0, 100, cost_usd=0.005),
            ),
            ModelReply("Budget reached, summarizing progress."),
        ))

        def complete(messages, offered, timeout):
            offered_counts.append(len(offered))
            return next(replies)

        turn = TurnRecord(messages=[{"role": "user", "content": "Keep pinging"}])
        driver = run_turn(
            [],
            turn,
            complete,
            ToolRegistry((tool,)),
            TurnLimits(requests=10, tool_attempts=10, max_total_tokens=100),
        )
        with self.assertRaises(StopIteration) as done:
            next(driver)

        self.assertEqual(done.exception.value, "Budget reached, summarizing progress.")
        # First request had tools; second request exceeded 100 tokens so it must enter final_only (0 tools).
        self.assertEqual(offered_counts, [1, 0])

    def test_max_cost_usd_triggers_budget_breaker_into_final_only(self) -> None:
        tool = _CountingTool("ping", read_only=True)
        offered_counts: list[int] = []
        replies = iter((
            _tool_reply(
                "c1",
                "ping",
                {"value": "1"},
                usage=RequestUsage("m", 10, 10, 0, 100, cost_usd=0.06),
            ),
            ModelReply("Cost budget reached, stopping tools."),
        ))

        def complete(messages, offered, timeout):
            offered_counts.append(len(offered))
            return next(replies)

        turn = TurnRecord(messages=[{"role": "user", "content": "Run costly step"}])
        driver = run_turn(
            [],
            turn,
            complete,
            ToolRegistry((tool,)),
            TurnLimits(requests=10, tool_attempts=10, max_cost_usd=0.05),
        )
        with self.assertRaises(StopIteration) as done:
            next(driver)

        self.assertEqual(done.exception.value, "Cost budget reached, stopping tools.")
        self.assertEqual(offered_counts, [1, 0])

    def test_multi_step_oscillation_loop_is_detected_and_blocked(self) -> None:
        tool_a = _CountingTool("read_a", read_only=True)
        tool_b = _CountingTool("read_b", read_only=True)
        tool_messages: list[str] = []
        step = 0

        def complete(messages, offered, timeout):
            nonlocal step
            for msg in messages:
                if msg["role"] == "tool" and msg.get("content") and "[OSCILLATION_LOOP]" in msg["content"]:
                    tool_messages.append(msg["content"])
                    return ModelReply("Detected oscillation loop and stopped.")
            step += 1
            if step > 12:
                return ModelReply("Fallback stop without oscillation detection")
            if step % 2 == 1:
                return _tool_reply(f"call-{step}", "read_a", {"value": "same-a"})
            return _tool_reply(f"call-{step}", "read_b", {"value": "same-b"})

        turn = TurnRecord(messages=[{"role": "user", "content": "Explore A and B"}])
        driver = run_turn(
            [],
            turn,
            complete,
            ToolRegistry((tool_a, tool_b)),
            TurnLimits(requests=40, tool_attempts=80),
        )
        with self.assertRaises(StopIteration) as done:
            next(driver)

        self.assertEqual(done.exception.value, "Detected oscillation loop and stopped.")
        self.assertTrue(any("[OSCILLATION_LOOP]" in msg for msg in tool_messages))
        self.assertLessEqual(turn.model_requests, 10)


class AgentStateFieldsTests(TestCase):
    """QA 5: TurnRecord explicit state machine fields (state, current_step, retry_count, tool_ledger, usage.cost_usd)."""

    def test_turn_record_tracks_done_paused_retry_and_failed_states(self) -> None:
        # 1. Normal completion -> done
        done_turn = TurnRecord(messages=[{"role": "user", "content": "Hello"}])
        driver = run_turn(
            [],
            done_turn,
            lambda m, t, to: ModelReply("Hi", usage=RequestUsage("m", 5, 3, 0, 0, cost_usd=0.001)),
            None,
            TurnLimits(),
        )
        with self.assertRaises(StopIteration):
            next(driver)

        self.assertEqual(done_turn.state, "done")
        self.assertGreaterEqual(done_turn.current_step, 1)
        self.assertEqual(done_turn.retry_count, 0)
        self.assertIsInstance(done_turn.tool_ledger, dict)
        self.assertAlmostEqual(done_turn.usage[0].cost_usd, 0.001)

        # 2. Pause on ModelRequestError -> paused & retry_count incremented, then done on retry
        attempts = 0

        def flaky_complete(messages, offered, timeout):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ModelRequestError("transient 503")
            return ModelReply("Recovered after retry")

        retry_turn = TurnRecord(messages=[{"role": "user", "content": "Retry me"}])
        retry_driver = run_turn([], retry_turn, flaky_complete, None, TurnLimits(requests=4))
        pause = next(retry_driver)
        self.assertIsInstance(pause, RetryRequest)
        self.assertEqual(retry_turn.state, "paused")
        self.assertEqual(retry_turn.retry_count, 1)

        with self.assertRaises(StopIteration) as recovered:
            retry_driver.send(None)
        self.assertEqual(recovered.exception.value, "Recovered after retry")
        self.assertEqual(retry_turn.state, "done")

        # 3. Unrecovered ModelRequestError in final_only -> failed
        failed_turn = TurnRecord(messages=[{"role": "user", "content": "Always fail"}])
        fail_driver = run_turn(
            [],
            failed_turn,
            lambda m, t, to: (_ for _ in ()).throw(ModelRequestError("hard 500")),
            None,
            TurnLimits(requests=1),
        )
        with self.assertRaises(StopIteration):
            next(fail_driver)
        self.assertEqual(failed_turn.state, "failed")


class DynamicReplanTests(TestCase):
    """QA 6: Dynamic Re-plan preserving completed steps and Goal mode max_replans fallback."""

    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "workspace"
        self.root.mkdir()
        self.state_dir = Path(self.temp.name) / "state"
        self.state_dir.mkdir()

    def test_update_plan_supports_failed_blocked_note_and_preserves_completed_on_replan(self) -> None:
        store = TaskStateStore(self.state_dir / "task.json")
        step_failed = PlanStep(title="Run tests", status="failed", note="pytest failed on test_auth")
        step_blocked = PlanStep(title="Deploy", status="blocked", note="waiting on auth fix")
        self.assertEqual(step_failed.note, "pytest failed on test_auth")
        self.assertEqual(step_blocked.status, "blocked")

        store.update_plan(
            goal="Ship auth fix",
            steps=[
                {"title": "Analyze bug", "status": "completed", "note": "root cause found"},
                {"title": "Patch auth", "status": "failed", "note": "tests failed"},
                {"title": "Verify", "status": "pending"},
            ],
        )

        # Re-plan omits/attempts to reset the already completed step -> must be preserved!
        replanned = store.update_plan(
            steps=[
                {"title": "Analyze bug", "status": "pending"},
                {"title": "Patch auth differently", "status": "pending"},
                {"title": "Verify", "status": "pending"},
            ],
            replan_reason="tests failed",
            preserve_completed=True,
        )
        completed_titles = [s.title for s in replanned.plan_steps if s.status == "completed"]
        self.assertIn("Analyze bug", completed_titles)
        self.assertEqual(replanned.replan_count, 1)
        self.assertTrue(any("tests failed" in item for item in replanned.replan_history))

    def test_goal_mode_replans_on_failed_step_and_stops_at_max_replans(self) -> None:
        store = TaskStateStore(self.state_dir / "task.json")
        registry = ToolRegistry((AskUserTool(), UpdatePlanTool(store)))
        memory = MemoryManager(self.state_dir, "proj-replan")
        context = ContextAssembler(
            self.root,
            memory=memory,
            task_store=store,
            trace_path=self.state_dir / "trace.jsonl",
        )

        # Part A: Round 1 marks step 2 as failed -> Goal mode feeds back failure reason and triggers re-plan.
        prompts_seen: list[str] = []
        round_idx = 0

        def complete_replan_then_succeed(messages, offered, timeout):
            nonlocal round_idx
            round_idx += 1
            user_msgs = [m["content"] for m in messages if m["role"] == "user" and m.get("content")]
            prompts_seen.append(user_msgs[-1])
            if round_idx == 1:
                return _tool_reply(
                    "p1",
                    "update_plan",
                    {
                        "goal": "Fix build",
                        "steps": [
                            {"title": "Inspect logs", "status": "completed"},
                            {"title": "Fix compiler error", "status": "failed", "note": "missing header"},
                        ],
                    },
                )
            if round_idx == 2:
                return ModelReply("Step 2 failed due to missing header.")
            if round_idx == 3:
                return _tool_reply(
                    "p2",
                    "update_plan",
                    {
                        "goal": "Fix build",
                        "steps": [
                            {"title": "Inspect logs", "status": "completed"},
                            {"title": "Install header and rebuild", "status": "completed"},
                        ],
                        "replan_reason": "missing header",
                    },
                )
            return ModelReply("Re-planned and fixed build.")

        session_a = ChatSession(
            complete_replan_then_succeed,
            registry,
            context=context,
            mode="goal",
            max_goal_rounds=6,
        )
        out_a = session_a.send("Fix the build")
        self.assertIn("Re-planned and fixed build.", out_a)
        # Round 2 auto-prompt must mention the failure reason and preserving completed steps.
        self.assertTrue(any("missing header" in p for p in prompts_seen))

        # Part B: When replan_count >= max_replans, Goal mode stops instead of exhausting max_goal_rounds.
        store_b = TaskStateStore(self.state_dir / "task_b.json")
        store_b.update_plan(
            goal="Unblock CI",
            steps=[
                {"title": "Collect logs", "status": "completed"},
                {"title": "Run integration suite", "status": "failed", "note": "db connection refused"},
            ],
        )
        # Exhaust replan budget to max_replans (default 3 or explicit).
        state_b = store_b.load()
        state_b.replan_count = state_b.max_replans
        store_b.save(state_b, expected_version=state_b.version)

        registry_b = ToolRegistry((AskUserTool(), UpdatePlanTool(store_b)))
        context_b = ContextAssembler(
            self.root,
            memory=MemoryManager(self.state_dir, "proj-replan-b"),
            task_store=store_b,
            trace_path=self.state_dir / "trace_b.jsonl",
        )
        model_calls_b = 0

        def complete_exhausted(messages, offered, timeout):
            nonlocal model_calls_b
            model_calls_b += 1
            return ModelReply("Still blocked on db connection refused.")

        session_b = ChatSession(
            complete_exhausted,
            registry_b,
            context=context_b,
            mode="goal",
            max_goal_rounds=8,
        )
        out_b = session_b.send("Continue unblocking CI")
        # Must stop after 1 round instead of spinning all 8 max_goal_rounds.
        self.assertEqual(model_calls_b, 1)
        self.assertIn("Collect logs", out_b)
        self.assertIn("db connection refused", out_b)
