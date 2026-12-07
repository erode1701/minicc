"""Wave 3 QA contract tests for Memory, Context, and Skill Discovery."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src.adapters.models.litellm_model import load_model_config
from src.harness.context.assembler import ContextAssembler, ContextBudget
from src.harness.memory.manager import MemoryManager
from src.harness.memory.remember_tool import RememberMemoryTool
from src.harness.memory.store import MemoryStore
from src.harness.retrieval.lexical import corpus_stats
from src.harness.skills.registry import SkillRegistry
from src.harness.tools.base import ToolCall, ToolFailure


class MemoryConflictAndPollutionTests(TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        home_patch = patch.object(Path, "home", return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.store = MemoryStore(self.state / "project" / "memories.json", "project")
        self.manager = MemoryManager(self.state, "project")

    @staticmethod
    def _trusted_ref(source_type: str) -> str:
        return json.dumps(
            {"session_id": "sess-1", "turn_id": "turn-1", "trusted_source_type": source_type},
            ensure_ascii=False,
        )

    def test_memory_confidence_defaults_by_source_and_duplicate_boosts_capped_at_one(self) -> None:
        agent_mem, _ = self.store.remember(
            "Agent extracted deployment port is 8000",
            category="project_fact",
            source_type="agent_extraction",
            source_ref=None,
        )
        instr_mem, _ = self.store.remember(
            "Always run pytest before committing",
            category="procedure",
            source_type="user_instruction",
            source_ref=self._trusted_ref("user_instruction"),
        )
        decision_mem, _ = self.store.remember(
            "Use SQLite for local metadata storage",
            category="decision",
            source_type="confirmed_decision",
            source_ref=self._trusted_ref("confirmed_decision"),
        )
        correction_mem, _ = self.store.remember(
            "Use 4 spaces instead of tabs",
            category="user_correction",
            source_type="user_correction",
            source_ref=self._trusted_ref("user_correction"),
        )
        edited_mem = self.store.update(agent_mem.id, "Deployment port is 8080")

        self.assertIsInstance(agent_mem.confidence, float)
        self.assertGreater(edited_mem.confidence, correction_mem.confidence)
        self.assertGreater(correction_mem.confidence, decision_mem.confidence)
        self.assertGreater(decision_mem.confidence, instr_mem.confidence)
        self.assertGreater(instr_mem.confidence, agent_mem.confidence)

        # Duplicate corroboration boosts confidence and is capped at 1.0
        base_mem, _ = self.store.remember(
            "Primary cache backend is Redis",
            category="project_fact",
            source_type="agent_extraction",
            source_ref=None,
        )
        initial_conf = base_mem.confidence
        boosted, rel = self.store.remember(
            "Primary cache backend is Redis",
            category="project_fact",
            source_type="user_instruction",
            source_ref=self._trusted_ref("user_instruction"),
        )
        self.assertEqual(rel, "duplicate")
        self.assertGreater(boosted.confidence, initial_conf)

        for idx in range(20):
            boosted, _ = self.store.remember(
                "Primary cache backend is Redis",
                category="project_fact",
                source_type="user_instruction",
                source_ref=json.dumps(
                    {"session_id": f"s-{idx}", "turn_id": f"t-{idx}", "trusted_source_type": "user_instruction"}
                ),
            )
        self.assertLessEqual(boosted.confidence, 1.0)

    def test_conflict_arbitration_ranks_by_source_priority_then_confidence_then_effective_at(self) -> None:
        from src.harness.memory.store import SOURCE_PRIORITY, arbitrate_conflict

        self.assertGreater(SOURCE_PRIORITY["user_edit"], SOURCE_PRIORITY["user_correction"])
        self.assertGreater(SOURCE_PRIORITY["user_correction"], SOURCE_PRIORITY["confirmed_decision"])
        self.assertGreater(SOURCE_PRIORITY["confirmed_decision"], SOURCE_PRIORITY["user_instruction"])
        self.assertGreater(SOURCE_PRIORITY["user_instruction"], SOURCE_PRIORITY["agent_extraction"])

        # 1) Higher source priority beats newer effective_at and higher confidence
        low_source, _ = self.store.remember(
            "Use port 9000",
            category="project_fact",
            source_type="agent_extraction",
            source_ref=None,
            effective_at="2026-12-01T00:00:00Z",
        )
        high_source, _ = self.store.remember(
            "Use port 8000",
            category="project_fact",
            source_type="user_correction",
            source_ref=self._trusted_ref("user_correction"),
            relation="conflict",
            related_ids=[low_source.id],
            effective_at="2026-01-01T00:00:00Z",
        )
        low_source.confidence = 0.99
        ranked = arbitrate_conflict([low_source, high_source])
        self.assertEqual(ranked[0].id, high_source.id)

        # 2) Same source priority: higher confidence beats newer effective_at
        low_conf, _ = self.store.remember(
            "Format with black",
            category="user_preference",
            source_type="user_instruction",
            source_ref=self._trusted_ref("user_instruction"),
            effective_at="2026-12-05T00:00:00Z",
        )
        high_conf, _ = self.store.remember(
            "Format with ruff",
            category="user_preference",
            source_type="user_instruction",
            source_ref=self._trusted_ref("user_instruction"),
            relation="conflict",
            related_ids=[low_conf.id],
            effective_at="2026-02-01T00:00:00Z",
        )
        high_conf.confidence = 0.95
        low_conf.confidence = 0.65
        ranked_conf = arbitrate_conflict([low_conf, high_conf])
        self.assertEqual(ranked_conf[0].id, high_conf.id)

        # 3) Same source priority and same confidence: newer effective_at wins
        older, _ = self.store.remember(
            "Target Python 3.10",
            category="decision",
            source_type="confirmed_decision",
            source_ref=self._trusted_ref("confirmed_decision"),
            effective_at="2025-01-01T00:00:00Z",
        )
        newer, _ = self.store.remember(
            "Target Python 3.12",
            category="decision",
            source_type="confirmed_decision",
            source_ref=self._trusted_ref("confirmed_decision"),
            relation="conflict",
            related_ids=[older.id],
            effective_at="2026-06-01T00:00:00Z",
        )
        newer.confidence = older.confidence
        ranked_time = arbitrate_conflict([older, newer])
        self.assertEqual(ranked_time[0].id, newer.id)

    def test_untrusted_agent_supersede_auto_downgrades_to_conflict(self) -> None:
        old, _ = self.store.remember(
            "Production database is PostgreSQL 15",
            category="project_fact",
            source_type="user_instruction",
            source_ref=self._trusted_ref("user_instruction"),
        )
        new_item, relation = self.store.remember(
            "Production database is MySQL 8",
            category="project_fact",
            source_type="agent_extraction",
            source_ref=None,
            relation="supersede",
            related_ids=[old.id],
        )
        self.assertEqual(relation, "conflict")
        self.assertEqual(new_item.status, "conflict")
        self.assertIsNotNone(new_item.conflict_group)

        reloaded_old = self.store.get(old.id)
        self.assertEqual(reloaded_old.status, "conflict")
        self.assertEqual(reloaded_old.conflict_group, new_item.conflict_group)

        conflict_ids = {item.id for item in self.store.conflicts()}
        self.assertEqual(conflict_ids, {old.id, new_item.id})

    def test_expired_memory_filtered_from_store_list_and_manager_search(self) -> None:
        expired, _ = self.manager.remember(
            {
                "content": "Temporary release freeze on staging cluster",
                "category": "project_fact",
                "scope": "project",
                "source_type": "user_instruction",
            },
            self._trusted_ref("user_instruction"),
        )
        active, _ = self.manager.remember(
            {
                "content": "Permanent release checklist for staging cluster",
                "category": "project_fact",
                "scope": "project",
                "source_type": "user_instruction",
            },
            self._trusted_ref("user_instruction"),
        )
        # Mark first record as expired in persisted JSON
        store_path = self.manager.stores["project"].path
        records = json.loads(store_path.read_text(encoding="utf-8"))
        for entry in records:
            if entry["id"] == expired.id:
                entry["valid_until"] = "2020-01-01T00:00:00Z"
            elif entry["id"] == active.id:
                entry["valid_until"] = "2099-01-01T00:00:00Z"
        store_path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")

        store = self.manager.stores["project"]
        visible_ids = {m.id for m in store.list()}
        self.assertNotIn(expired.id, visible_ids)
        self.assertIn(active.id, visible_ids)

        all_with_expired = {m.id for m in store.list(include_expired=True)}
        self.assertIn(expired.id, all_with_expired)

        hits = self.manager.search("staging cluster release", scope="current")
        hit_ids = {h.memory.id for h in hits}
        self.assertNotIn(expired.id, hit_ids)
        self.assertIn(active.id, hit_ids)

    def test_forget_memory_tool_deletes_record_and_rejects_unknown_id(self) -> None:
        from src.harness.memory.remember_tool import ForgetMemoryTool

        tool = ForgetMemoryTool(self.manager)
        self.assertEqual(tool.name, "memory_forget")
        self.assertFalse(tool.read_only)

        item, _ = self.manager.remember(
            {
                "content": "Obsolete proxy server is 10.0.0.1",
                "category": "project_fact",
                "scope": "project",
                "source_type": "user_instruction",
            },
            self._trusted_ref("user_instruction"),
        )
        output = tool.execute({"memory_id": item.id}, lambda: None)
        self.assertIn(item.id[:8], output)
        self.assertEqual(self.manager.list("project"), [])

        with self.assertRaises(ToolFailure):
            tool.execute({"memory_id": "nonexistent-id-1234"}, lambda: None)

    def test_remember_tool_recognizes_bilingual_intents(self) -> None:
        tool = RememberMemoryTool(self.manager)

        tool.set_source_ref("s1", "t1", "Please remember I prefer tabs over spaces")
        ref1 = json.loads(tool._source_ref())
        self.assertEqual(ref1["trusted_source_type"], "user_instruction")

        tool.set_source_ref("s1", "t2", "Actually, forget that rule and use 4 spaces")
        ref2 = json.loads(tool._source_ref())
        self.assertEqual(ref2["trusted_source_type"], "user_correction")

        tool.set_source_ref("s1", "t3", "以后默认用中文回复")
        ref3 = json.loads(tool._source_ref())
        self.assertEqual(ref3["trusted_source_type"], "user_instruction")

        tool.set_source_ref("s1", "t4", "What files are in this directory?")
        ref4 = json.loads(tool._source_ref())
        self.assertEqual(ref4["trusted_source_type"], "agent_extraction")

    def test_context_assembler_injects_memory_confidence_and_citation_guidance(self) -> None:
        item, _ = self.manager.remember(
            {
                "content": "Always run ruff check before opening a pull request",
                "category": "procedure",
                "scope": "project",
                "source_type": "user_instruction",
            },
            self._trusted_ref("user_instruction"),
        )
        assembler = ContextAssembler(
            self.workspace,
            trace_path=self.state / "traces.jsonl",
            memory=self.manager,
        )
        result = assembler.assemble([{"role": "user", "content": "How should I prepare a pull request with ruff?"}])
        system_content = result.messages[0]["content"]
        self.assertIn("Always run ruff check", system_content)
        self.assertIn("user_instruction", system_content)
        self.assertRegex(system_content, r"(?:置信度|confidence)")
        self.assertIn("[mem:", system_content)
        self.assertIn(item.id[:8], system_content)


class ContextAssemblyCompressionAndBudgetTests(TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "state"
        self.home = self.root / "home"
        self.home.mkdir()
        home_patch = patch.object(Path, "home", return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.memory = MemoryManager(self.state, "project")

    def test_rag_knowledge_provider_chunks_are_injected_into_context(self) -> None:
        from src.harness.context.assembler import KnowledgeChunk, KnowledgeProvider

        class StaticKnowledge(KnowledgeProvider):
            def retrieve(self, query: str, *, limit: int = 5) -> tuple[KnowledgeChunk, ...]:
                return (
                    KnowledgeChunk(
                        source="docs/architecture.md",
                        content="Domain layer must not import adapters or harness modules.",
                        score=0.91,
                    ),
                )

        assembler = ContextAssembler(
            self.workspace,
            trace_path=self.state / "traces.jsonl",
            memory=self.memory,
            knowledge_provider=StaticKnowledge(),
        )
        result = assembler.assemble([{"role": "user", "content": "What are the layer boundaries?"}])
        system_text = result.messages[0]["content"]
        self.assertIn("docs/architecture.md", system_text)
        self.assertIn("Domain layer must not import adapters", system_text)
        self.assertTrue(any(s.get("kind") in {"rag", "knowledge"} for s in result.trace.sources))

    def test_single_leading_system_message_with_input_system_and_compression(self) -> None:
        budget = ContextBudget(
            context_window_tokens=1000,
            output_tokens=100,
            reserve_tokens=100,
            compression_threshold=0.60,
            compression_target=0.45,
            min_recent_turns=1,
            summary_max_chars=600,
        )
        messages = [
            {"role": "system", "content": "Workspace custom policy: prefer pure functions."},
            {"role": "user", "content": "Turn 1: refactor src/app.py " + "details " * 140, "_source_turn_id": "t1"},
            {"role": "assistant", "content": "Turn 1 done: updated src/app.py", "_source_turn_id": "t1"},
            {"role": "user", "content": "Turn 2: verify tests now", "_source_turn_id": "t2"},
        ]
        assembler = ContextAssembler(
            self.workspace,
            budget=budget,
            trace_path=self.state / "traces.jsonl",
            memory=self.memory,
        )
        result = assembler.assemble(messages)
        system_messages = [m for m in result.messages if m["role"] == "system"]
        self.assertEqual(len(system_messages), 1)
        self.assertEqual(result.messages[0]["role"], "system")
        self.assertTrue(result.trace.summarized)
        self.assertIn("Workspace custom policy: prefer pure functions.", system_messages[0]["content"])
        self.assertIn("## 历史会话压缩摘要", system_messages[0]["content"])

    def test_oversized_tool_result_externalizes_to_artifact_dir_with_head_tail_and_path(self) -> None:
        artifact_dir = self.state / "artifacts"
        budget = ContextBudget(
            context_window_tokens=1600,
            output_tokens=200,
            reserve_tokens=100,
            compression_threshold=0.40,
            compression_target=0.35,
            tool_result_max_chars=300,
        )
        full_output = "HEAD_MARKER_ALPHA\n" + ("middle log line payload\n" * 120) + "TAIL_MARKER_OMEGA"
        messages = [
            {"role": "user", "content": "Check test logs", "_source_turn_id": "t1"},
            {"role": "assistant", "content": None, "tool_calls": (ToolCall("call-ext-1", "bash", '{"cmd":"pytest"}'),)},
            {"role": "tool", "content": full_output, "call_id": "call-ext-1"},
            {"role": "assistant", "content": "Inspected logs."},
        ]
        assembler = ContextAssembler(
            self.workspace,
            budget=budget,
            trace_path=self.state / "traces.jsonl",
            memory=self.memory,
            artifact_dir=artifact_dir,
        )
        result = assembler.assemble(messages)
        tool_msg = next(m for m in result.messages if m["role"] == "tool")
        self.assertEqual(tool_msg["call_id"], "call-ext-1")
        self.assertIn("HEAD_MARKER_ALPHA", tool_msg["content"])
        self.assertIn("TAIL_MARKER_OMEGA", tool_msg["content"])

        artifact_files = list(artifact_dir.glob("*"))
        self.assertTrue(artifact_files, "Expected oversized tool output to be written to artifact_dir")
        self.assertEqual(artifact_files[0].read_text(encoding="utf-8"), full_output)
        self.assertIn(str(artifact_files[0]), tool_msg["content"])

    def test_structured_history_summary_and_optional_summarizer_callback(self) -> None:
        budget = ContextBudget(
            context_window_tokens=1100,
            output_tokens=100,
            reserve_tokens=100,
            compression_threshold=0.55,
            compression_target=0.45,
            min_recent_turns=1,
            summary_max_chars=900,
        )
        messages = [
            {"role": "user", "content": "目标：修复 src/harness/memory/store.py 的并发写入 bug " + "背景 " * 140, "_source_turn_id": "t1"},
            {"role": "assistant", "content": None, "tool_calls": (ToolCall("c1", "read", '{"path":"src/harness/memory/store.py"}'),), "_source_turn_id": "t1"},
            {"role": "tool", "content": "ValueError: lock timeout in store.py", "call_id": "c1", "_source_turn_id": "t1"},
            {"role": "assistant", "content": "已决定改用 file_lock 串行化写入。", "_source_turn_id": "t1"},
            {"role": "user", "content": "继续验证结果", "_source_turn_id": "t2"},
        ]

        # 1) Default structured distillation
        assembler = ContextAssembler(
            self.workspace,
            budget=budget,
            trace_path=self.state / "traces.jsonl",
            memory=self.memory,
        )
        result = assembler.assemble(messages)
        system_text = result.messages[0]["content"]
        self.assertTrue(result.trace.summarized)
        self.assertIn("## 历史会话压缩摘要", system_text)
        self.assertRegex(system_text, r"(?:目标|决策|文件|工具|错误|结论)")
        self.assertIn("src/harness/memory/store.py", system_text)

        # 2) Custom history_summarizer callback
        called_with = []

        def custom_summarizer(omitted, max_chars):
            called_with.append((len(omitted), max_chars))
            return "自定义结构化摘要：已完成 store.py 锁修复。"

        custom_assembler = ContextAssembler(
            self.workspace,
            budget=budget,
            trace_path=self.state / "traces.jsonl",
            memory=self.memory,
            history_summarizer=custom_summarizer,
        )
        custom_result = custom_assembler.assemble(messages)
        self.assertEqual(len(called_with), 1)
        self.assertIn("自定义结构化摘要：已完成 store.py 锁修复。", custom_result.messages[0]["content"])

        # 3) Callback failure gracefully falls back to built-in structured summary
        def broken_summarizer(_omitted, _max_chars):
            raise RuntimeError("summarizer unavailable")

        fallback_assembler = ContextAssembler(
            self.workspace,
            budget=budget,
            trace_path=self.state / "traces.jsonl",
            memory=self.memory,
            history_summarizer=broken_summarizer,
        )
        fallback_result = fallback_assembler.assemble(messages)
        self.assertTrue(fallback_result.trace.summarized)
        self.assertIn("## 历史会话压缩摘要", fallback_result.messages[0]["content"])

    def test_budget_graceful_shedding_records_shed_sections_and_avoids_overflow(self) -> None:
        from src.harness.context.assembler import KnowledgeChunk, KnowledgeProvider
        from src.harness.skills.registry import Skill, SkillProvider

        class HeavyKnowledge(KnowledgeProvider):
            def retrieve(self, query: str, *, limit: int = 5) -> tuple[KnowledgeChunk, ...]:
                return tuple(
                    KnowledgeChunk(source=f"doc-{i}.md", content=f"RAG chunk {i}: " + ("knowledge " * 80), score=0.9)
                    for i in range(4)
                )

        class HeavySkills(SkillProvider):
            def select(self, query: str, *, agent_id: str, limit: int = 5) -> tuple[Skill, ...]:
                return tuple(
                    Skill(
                        id=f"skill-{i}",
                        name=f"skill-{i}",
                        content=None,
                        source="minicc",
                        description=f"Skill {i} description " + ("detail " * 50),
                        tags=("testing",),
                    )
                    for i in range(4)
                )

        for i in range(4):
            self.memory.remember(
                {
                    "content": f"Project memory {i} about deployment pipeline " + ("context " * 40),
                    "category": "project_fact",
                    "scope": "project",
                    "source_type": "user_instruction",
                },
                json.dumps({"session_id": "s", "turn_id": f"t{i}", "trusted_source_type": "user_instruction"}),
            )

        budget = ContextBudget(
            context_window_tokens=1600,
            output_tokens=200,
            reserve_tokens=200,
            compression_threshold=0.75,
            compression_target=0.55,
            min_recent_turns=1,
            summary_max_chars=400,
        )
        assembler = ContextAssembler(
            self.workspace,
            budget=budget,
            trace_path=self.state / "traces.jsonl",
            memory=self.memory,
            skill_provider=HeavySkills(),
            knowledge_provider=HeavyKnowledge(),
        )
        result = assembler.assemble([
            {"role": "user", "content": "Explain deployment pipeline and testing", "_source_turn_id": "t1"},
        ])
        self.assertTrue(result.trace.shed_sections, "Expected low-priority sections to be shed under tight budget")
        self.assertIsInstance(result.trace.section_tokens, dict)
        self.assertGreater(len(result.trace.section_tokens), 0)
        self.assertEqual(result.trace.budget_overflow_tokens, 0)

    def test_model_config_context_budget_override_merges_with_global_defaults(self) -> None:
        config_path = self.root / "models.json"
        config_path.write_text(
            json.dumps(
                {
                    "context_budget": {
                        "context_window_tokens": 32768,
                        "output_tokens": 4096,
                        "reserve_tokens": 1024,
                    },
                    "models": {
                        "long_ctx": {
                            "model": "openai/gpt-4o",
                            "api_key_env": "OPENAI_API_KEY",
                            "context_budget": {
                                "context_window_tokens": 128000,
                                "output_tokens": 8192,
                            },
                        },
                        "default_ctx": {
                            "model": "openai/gpt-4o-mini",
                            "api_key_env": "OPENAI_API_KEY",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        config = load_model_config(config_path)
        long_budget = ContextBudget.for_model(config, "long_ctx")
        default_budget = ContextBudget.for_model(config, "default_ctx")

        self.assertEqual(long_budget.context_window_tokens, 128000)
        self.assertEqual(long_budget.output_tokens, 8192)
        self.assertEqual(long_budget.reserve_tokens, 1024)
        self.assertEqual(default_budget.context_window_tokens, 32768)
        self.assertEqual(default_budget.output_tokens, 4096)

        # Invalid per-model context_budget type must be rejected
        bad_path = self.root / "bad_models.json"
        bad_path.write_text(
            json.dumps(
                {
                    "models": {
                        "broken": {
                            "model": "openai/gpt-4o",
                            "api_key_env": "OPENAI_API_KEY",
                            "context_budget": "not-an-object",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            bad_cfg = load_model_config(bad_path)
            ContextBudget.for_model(bad_cfg, "broken")


class SkillDiscoveryScalingTests(TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.skills_root = self.root / "skills"
        self.state_path = self.root / "skills.json"

    def _write_skill(
        self,
        name: str,
        description: str,
        body: str,
        *,
        tags: list[str] | None = None,
        extra_frontmatter: str = "",
    ) -> None:
        path = self.skills_root / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        tag_line = f"tags: [{', '.join(tags)}]\n" if tags else ""
        extra = f"{extra_frontmatter.strip()}\n" if extra_frontmatter.strip() else ""
        path.write_text(
            f"---\nname: {name}\ndescription: {description}\n{tag_line}{extra}---\n{body}\n",
            encoding="utf-8",
        )

    def test_frontmatter_parses_category_and_allowed_agents(self) -> None:
        self._write_skill(
            "coder-only-test",
            "Run targeted unit tests.",
            "Test instructions.",
            tags=["testing"],
            extra_frontmatter="category: testing\nallowed-agents: [coder, verifier]",
        )
        self._write_skill(
            "explorer-only-map",
            "Explore repo structure.",
            "Explorer instructions.",
            extra_frontmatter="category: architecture\nallowed_agents: [explorer]",
        )
        self._write_skill(
            "general-helper",
            "General helper skill.",
            "General instructions.",
        )
        registry = SkillRegistry(self.workspace, skills_root=self.skills_root, state_path=self.state_path)
        by_name = {s.name: s for s in registry.all_skills()}

        self.assertEqual(by_name["coder-only-test"].category, "testing")
        self.assertEqual(by_name["coder-only-test"].allowed_agents, ("coder", "verifier"))
        self.assertEqual(by_name["explorer-only-map"].category, "architecture")
        self.assertEqual(by_name["explorer-only-map"].allowed_agents, ("explorer",))
        self.assertEqual(by_name["general-helper"].category, "")
        self.assertEqual(by_name["general-helper"].allowed_agents, ())

    def test_select_prefilters_by_agent_id_category_and_tags_before_ranking(self) -> None:
        self._write_skill(
            "sec-coder",
            "Audit python security vulnerabilities.",
            "Security audit for coder.",
            tags=["security", "audit"],
            extra_frontmatter="category: security\nallowed-agents: [coder]",
        )
        self._write_skill(
            "sec-explorer",
            "Audit python security vulnerabilities.",
            "Security audit for explorer.",
            tags=["security", "readonly"],
            extra_frontmatter="category: security\nallowed-agents: [explorer]",
        )
        self._write_skill(
            "perf-general",
            "Audit python security vulnerabilities and performance.",
            "Performance audit.",
            tags=["performance", "audit"],
            extra_frontmatter="category: performance",
        )
        registry = SkillRegistry(self.workspace, skills_root=self.skills_root, state_path=self.state_path)

        explorer_hits = registry.select("audit python security vulnerabilities", agent_id="explorer", limit=5)
        explorer_names = {s.name for s in explorer_hits}
        self.assertIn("sec-explorer", explorer_names)
        self.assertIn("perf-general", explorer_names)
        self.assertNotIn("sec-coder", explorer_names)

        sec_only = registry.select(
            "audit python security vulnerabilities",
            agent_id="coder",
            category="security",
            limit=5,
        )
        self.assertEqual([s.name for s in sec_only], ["sec-coder"])

        audit_tagged = registry.select(
            "audit python security vulnerabilities",
            agent_id="coder",
            tags=("audit",),
            limit=5,
        )
        self.assertEqual({s.name for s in audit_tagged}, {"sec-coder", "perf-general"})

    def test_load_persists_usage_stats_and_boosts_frequently_used_skill(self) -> None:
        self._write_skill(
            "alpha-check",
            "Check project deployment status and health.",
            "Alpha body.",
            tags=["deploy", "check"],
        )
        self._write_skill(
            "beta-check",
            "Check project deployment status and health.",
            "Beta body.",
            tags=["deploy", "check"],
        )
        registry = SkillRegistry(self.workspace, skills_root=self.skills_root, state_path=self.state_path)

        # Before usage, alphabetical tie-break puts alpha-check first
        before = registry.match("check project deployment status", top_k=2)
        self.assertEqual([s.name for s in before], ["alpha-check", "beta-check"])

        for _ in range(4):
            loaded = registry.load("beta-check")
            self.assertIsNotNone(loaded)

        persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertIn("usage", persisted)
        self.assertGreaterEqual(persisted["usage"]["beta-check"]["count"], 4)
        self.assertTrue(persisted["usage"]["beta-check"]["last_used"])

        # Reload fresh registry instance to verify persisted usage boosts ranking
        reloaded = SkillRegistry(self.workspace, skills_root=self.skills_root, state_path=self.state_path)
        after = reloaded.match("check project deployment status", top_k=2)
        self.assertEqual(after[0].name, "beta-check")

    def test_prebuilt_lexical_index_and_lru_cache_with_invalidation(self) -> None:
        topics = [
            ("python-testing", "Run unit tests and coverage reports for Python code.", ["python", "testing"]),
            ("docker-deploy", "Build container images and roll out Docker deployments.", ["docker", "deploy"]),
            ("sql-migration", "Generate safe database schema migrations for PostgreSQL.", ["sql", "database"]),
            ("api-openapi", "Validate OpenAPI specs and REST endpoint contracts.", ["api", "openapi"]),
            ("perf-profiler", "Profile CPU flamegraphs and memory allocations.", ["performance", "profiling"]),
            ("git-release", "Tag semantic releases and draft changelog notes.", ["git", "release"]),
        ]
        for name, desc, tags in topics:
            self._write_skill(name, desc, f"Body for {name}", tags=tags)
        registry = SkillRegistry(self.workspace, skills_root=self.skills_root, state_path=self.state_path)

        with patch("src.harness.skills.registry.corpus_stats", wraps=corpus_stats) as stats_spy:
            first = registry.match("python unit tests coverage", top_k=3)
            second = registry.match("docker container deployments", top_k=3)
            third = registry.match("database schema migrations", top_k=3)
            self.assertTrue(first and second and third)
            self.assertEqual(
                stats_spy.call_count,
                1,
                "Lexical index should be prebuilt once instead of recomputing corpus_stats on every query",
            )

        # Repeated identical query hits bounded LRU cache
        cached = registry.match("python unit tests coverage", top_k=3)
        self.assertEqual([s.name for s in cached], [s.name for s in first])
        self.assertGreater(registry.cache_hits, 0)

        # Disabling a skill invalidates cache so disabled skill is never returned from stale cache
        target_name = first[0].name
        self.assertTrue(registry.disable(target_name))
        after_disable = registry.match("python unit tests coverage", top_k=3)
        self.assertNotIn(target_name, [s.name for s in after_disable])

        # Re-enabling and reload invalidate cache cleanly
        self.assertTrue(registry.enable(target_name))
        after_enable = registry.match("python unit tests coverage", top_k=3)
        self.assertIn(target_name, [s.name for s in after_enable])

        registry.reload()
        after_reload = registry.match("python unit tests coverage", top_k=3)
        self.assertTrue(after_reload)
