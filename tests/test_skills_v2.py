"""Contract tests for Skill Platform V2 (governance, 1000-scale funnel, versioning, sidecar ingestion)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from urllib.error import HTTPError
from urllib.request import Request

from src.harness.skills import (
    InstallSkillTool,
    LoadSkillTool,
    SearchSkillsTool,
    SkillRegistry,
    SkillsCatalogClient,
)
from src.harness.skills.marketplace import _CatalogRedirectHandler


def _write_skill(
    skill_dir: Path,
    name: str,
    description: str,
    body: str = "Follow standard workflow.",
    *,
    tags: list[str] | None = None,
    category: str | None = None,
    version: str | None = None,
    requires_tools: list[str] | None = None,
    requires_mcp: list[str] | None = None,
    allowed_agents: list[str] | None = None,
    allowed_roles: list[str] | None = None,
) -> Path:
    skill_dir.mkdir(parents=True, exist_ok=True)
    fm = [f"name: {name}", f"description: {description}"]
    if tags is not None:
        fm.append(f"tags: [{', '.join(tags)}]")
    if category is not None:
        fm.append(f"category: {category}")
    if version is not None:
        fm.append(f"version: {version}")
    if requires_tools is not None:
        fm.append(f"requires_tools: [{', '.join(requires_tools)}]")
    if requires_mcp is not None:
        fm.append(f"requires_mcp: [{', '.join(requires_mcp)}]")
    if allowed_agents is not None:
        fm.append(f"allowed_agents: [{', '.join(allowed_agents)}]")
    if allowed_roles is not None:
        fm.append(f"allowed_roles: [{', '.join(allowed_roles)}]")
    manifest = skill_dir / "SKILL.md"
    manifest.write_text("---\n" + "\n".join(fm) + "\n---\n" + body + "\n", encoding="utf-8")
    return manifest


class SkillV2GovernanceAndAuthTests(TestCase):
    """Centralized governance, dual-layer RBAC/dependency auth, and audit_log."""

    def test_dual_layer_auth_blocks_unauthorized_agent_role_and_denied_agents(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            _write_skill(
                root / "skills/prod-deploy",
                "prod-deploy",
                "Deploy production releases safely with canary verification.",
                "Run canary production deployment.",
                tags=["deploy", "production"],
                category="devops",
            )
            registry = SkillRegistry(workspace, skills_root=root / "skills", state_path=root / "skills.json")

            updated = registry.set_permissions(
                "prod-deploy",
                allowed_agents=["release-bot", "ops-agent"],
                denied_agents=["ops-agent"],
                allowed_roles=["sre", "admin"],
            )
            self.assertTrue(updated)

            # Denied agent is blocked at both select() and load() even if listed in allowed_agents
            self.assertEqual(
                registry.select("deploy production release", agent_id="ops-agent", user_role="sre"),
                (),
            )
            self.assertIsNone(registry.load("prod-deploy", agent_id="ops-agent", user_role="sre"))

            # Unauthorized agent cannot guess name to bypass select()
            self.assertEqual(
                registry.select("deploy production release", agent_id="intern-bot", user_role="sre"),
                (),
            )
            self.assertIsNone(registry.load("prod-deploy", agent_id="intern-bot", user_role="sre"))

            # Unauthorized user_role is blocked at both select() and load()
            self.assertEqual(
                registry.select("deploy production release", agent_id="release-bot", user_role="guest"),
                (),
            )
            self.assertIsNone(registry.load("prod-deploy", agent_id="release-bot", user_role="guest"))

            # Authorized agent + role passes both select() and load()
            selected = registry.select("deploy production release", agent_id="release-bot", user_role="sre")
            self.assertEqual([s.name for s in selected], ["prod-deploy"])
            loaded = registry.load("prod-deploy", agent_id="release-bot", user_role="sre")
            self.assertIsNotNone(loaded)
            self.assertIn("canary production deployment", loaded.content)

    def test_dual_layer_dependency_guard_rejects_missing_tools_and_mcp(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            _write_skill(
                root / "skills/k8s-audit",
                "k8s-audit",
                "Audit Kubernetes cluster manifests and pod health.",
                "Inspect pods using bash and k8s MCP.",
                tags=["k8s", "audit"],
                requires_tools=["bash", "read"],
                requires_mcp=["kubernetes"],
            )
            registry = SkillRegistry(workspace, skills_root=root / "skills", state_path=root / "skills.json")

            # Missing required tool -> blocked in L0 select() and load()
            self.assertEqual(
                registry.select(
                    "audit kubernetes cluster",
                    available_tools={"read"},
                    available_mcp={"kubernetes"},
                ),
                (),
            )
            self.assertIsNone(
                registry.load(
                    "k8s-audit",
                    available_tools={"read"},
                    available_mcp={"kubernetes"},
                )
            )

            # Missing required MCP -> blocked in L0 select() and load()
            self.assertEqual(
                registry.select(
                    "audit kubernetes cluster",
                    available_tools={"bash", "read"},
                    available_mcp={"github"},
                ),
                (),
            )
            self.assertIsNone(
                registry.load(
                    "k8s-audit",
                    available_tools={"bash", "read"},
                    available_mcp={"github"},
                )
            )

            # All dependencies satisfied -> succeeds
            selected = registry.select(
                "audit kubernetes cluster",
                available_tools={"bash", "read", "grep"},
                available_mcp={"kubernetes", "github"},
            )
            self.assertEqual([s.name for s in selected], ["k8s-audit"])
            loaded = registry.load(
                "k8s-audit",
                available_tools={"bash", "read"},
                available_mcp={"kubernetes"},
            )
            self.assertIsNotNone(loaded)

    def test_audit_log_records_install_upgrade_rollback_permission_and_meta_events(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            state_path = root / "skills.json"
            registry = SkillRegistry(workspace, skills_root=root / "skills", state_path=state_path)

            v1 = {"SKILL.md": "---\nname: audit-skill\nversion: 1.0.0\ndescription: Audit v1.\n---\nBody v1.\n"}
            v2 = {"SKILL.md": "---\nname: audit-skill\nversion: 1.1.0\ndescription: Audit v2.\n---\nBody v2.\n"}

            registry.install_package("local/audit-skill", v1, allow_upgrade=True)
            registry.install_package("local/audit-skill", v2, allow_upgrade=True)
            registry.set_permissions("audit-skill", allowed_roles=["admin"])
            registry.set_meta_override("audit-skill", tags=["security"], category="compliance")
            registry.rollback("audit-skill", target_version="1.0.0")

            state = json.loads(state_path.read_text(encoding="utf-8"))
            audit_log = state.get("audit_log")
            self.assertIsInstance(audit_log, list)
            self.assertGreaterEqual(len(audit_log), 5)
            actions = {entry.get("action") for entry in audit_log if isinstance(entry, dict)}
            self.assertTrue(
                {"install", "upgrade", "rollback"}.issubset(actions)
                or len([e for e in audit_log if isinstance(e, dict) and e.get("skill") == "audit-skill"]) >= 5,
                msg=f"Unexpected audit_log: {audit_log}",
            )
            self.assertTrue(
                any("perm" in str(entry.get("action", "")).casefold() for entry in audit_log),
                msg=f"Missing permission audit entry: {audit_log}",
            )
            self.assertTrue(
                any("meta" in str(entry.get("action", "")).casefold() for entry in audit_log),
                msg=f"Missing meta override audit entry: {audit_log}",
            )


class SkillV2DynamicReloadAndResourcesTests(TestCase):
    """Hot reload without manual reload() and safe resource enumeration."""

    def test_hot_reload_detects_new_and_modified_skills_without_manual_reload(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            skills_root = root / "skills"
            manifest = _write_skill(
                skills_root / "alpha-skill",
                "alpha-skill",
                "Handle alpha workflows.",
                "Original alpha instructions.",
                tags=["alpha"],
            )
            registry = SkillRegistry(workspace, skills_root=skills_root, state_path=root / "skills.json")
            self.assertEqual([s.name for s in registry.all_skills()], ["alpha-skill"])

            # Externally add a brand new skill on disk without calling registry.reload()
            _write_skill(
                skills_root / "beta-skill",
                "beta-skill",
                "Handle beta telemetry diagnostics.",
                "Beta telemetry instructions.",
                tags=["beta", "telemetry"],
            )
            names = [s.name for s in registry.all_skills()]
            self.assertIn("beta-skill", names)
            selected = registry.select("beta telemetry diagnostics")
            self.assertEqual([s.name for s in selected], ["beta-skill"])

            # Externally modify existing SKILL.md (advance mtime to guarantee stat change)
            updated_text = (
                "---\nname: alpha-skill\ndescription: Handle alpha workflows.\ntags: [alpha]\n---\n"
                "Updated alpha instructions v2.\n"
            )
            manifest.write_text(updated_text, encoding="utf-8")
            future_ns = manifest.stat().st_mtime_ns + 2_000_000_000
            os.utime(manifest, ns=(future_ns, future_ns))

            loaded = registry.load("alpha-skill")
            self.assertIsNotNone(loaded)
            self.assertIn("Updated alpha instructions v2.", loaded.content)

    def test_list_resources_and_load_skill_tool_expose_safe_paths_only(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            skill_dir = root / "skills/doc-helper"
            _write_skill(
                skill_dir,
                "doc-helper",
                "Generate structured API docs.",
                "Read references/guide.md before writing docs.",
                tags=["docs"],
            )
            (skill_dir / "references").mkdir()
            (skill_dir / "references/guide.md").write_text("Style guide content.", encoding="utf-8")
            (skill_dir / "scripts").mkdir()
            (skill_dir / "scripts/lint.py").write_text("print('ok')\n", encoding="utf-8")
            # Sensitive / internal files that must be excluded
            (skill_dir / ".versions/0.1.0").mkdir(parents=True)
            (skill_dir / ".versions/0.1.0/SKILL.md").write_text("old snapshot", encoding="utf-8")
            (skill_dir / ".env").write_text("SECRET=123\n", encoding="utf-8")
            (skill_dir / "cert.pem").write_text("PRIVATE KEY", encoding="utf-8")
            (skill_dir / ".minicc-source").write_text("local/doc-helper\n", encoding="utf-8")

            registry = SkillRegistry(workspace, skills_root=root / "skills", state_path=root / "skills.json")
            resources = registry.list_resources("doc-helper")

            self.assertIn("references/guide.md", resources)
            self.assertIn("scripts/lint.py", resources)
            self.assertFalse(any(".versions" in p for p in resources))
            self.assertFalse(any(".env" in p for p in resources))
            self.assertFalse(any(p.endswith(".pem") for p in resources))
            self.assertNotIn(".minicc-source", resources)
            self.assertNotIn("SKILL.md", resources)

            rendered = LoadSkillTool(registry).execute({"name": "doc-helper"}, lambda: None)
            self.assertIn("<skill_resources>", rendered)
            self.assertIn("references/guide.md", rendered)
            self.assertNotIn(".versions", rendered)
            self.assertNotIn(".env", rendered)
            self.assertNotIn("cert.pem", rendered)


class SkillV2ScaleFunnelCacheAndDiscoverTests(TestCase):
    """1,000-skill 4-stage funnel, L2 selector, normalized task cache, and local discovery."""

    def test_1000_skill_funnel_recalls_target_fast_and_avoids_full_corpus_embedding(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            skills_root = root / "skills"

            categories = ["frontend", "backend", "devops", "data", "security", "testing", "mobile", "docs"]
            for idx in range(998):
                cat = categories[idx % len(categories)]
                _write_skill(
                    skills_root / f"skill-{idx:04d}",
                    f"skill-{idx:04d}",
                    f"Standard {cat} workflow helper number {idx} for routine project tasks.",
                    f"Execute standard {cat} task {idx}.",
                    tags=[cat, f"mod{idx % 20}"],
                    category=cat,
                )

            _write_skill(
                skills_root / "postgres-deadlock-triage",
                "postgres-deadlock-triage",
                "Diagnose PostgreSQL lock contention, pg_locks graphs, and transaction deadlocks.",
                "Inspect pg_stat_activity and pg_locks.",
                tags=["postgresql", "deadlock", "database"],
                category="database",
            )
            _write_skill(
                skills_root / "grpc-proto-compat",
                "grpc-proto-compat",
                "Check Protocol Buffers wire compatibility and gRPC schema evolution rules.",
                "Run buf breaking check.",
                tags=["grpc", "protobuf", "schema"],
                category="backend",
            )

            embed_calls: list[str] = []

            def counting_embedder(text: str) -> tuple[str, list[float]]:
                embed_calls.append(text)
                if "deadlock" in text.lower() or "postgres" in text.lower():
                    return "mock-embed-v1", [1.0, 0.0]
                return "mock-embed-v1", [0.0, 1.0]

            registry = SkillRegistry(
                workspace,
                skills_root=skills_root,
                state_path=root / "skills.json",
                embedder=counting_embedder,
            )
            # Warm discovery once so query timing measures L0+L1 retrieval latency
            self.assertEqual(len(registry.all_skills()), 1000)

            start = time.perf_counter()
            selected = registry.select("troubleshoot postgresql transaction deadlock in pg_locks", limit=5)
            elapsed_ms = (time.perf_counter() - start) * 1000.0

            self.assertTrue(selected)
            self.assertEqual(selected[0].name, "postgres-deadlock-triage")
            self.assertLess(elapsed_ms, 500.0, msg=f"1000-skill query too slow: {elapsed_ms:.1f}ms")
            # Must NOT embed all 1,000 skills — only query + coarse Top-M candidates
            self.assertLess(
                len(embed_calls),
                100,
                msg=f"Embedder called {len(embed_calls)} times on 1000 skills; expected Top-M pruning only",
            )

    def test_l2_selector_reranks_and_gracefully_falls_back_on_error_or_invalid_output(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            skills_root = root / "skills"
            _write_skill(
                skills_root / "py-lint",
                "py-lint",
                "Review Python code style and lint issues.",
                "Run ruff.",
                tags=["python", "review"],
            )
            _write_skill(
                skills_root / "py-security-review",
                "py-security-review",
                "Review Python code for SQL injection and security bugs.",
                "Run bandit and check sinks.",
                tags=["python", "review", "security"],
            )

            # 1) Working selector promotes py-security-review to rank 1
            selector_seen: list[tuple[str, list[str], int]] = []

            def rerank_selector(query: str, candidates: list, limit: int) -> list[str]:
                names = [c.name for c in candidates]
                selector_seen.append((query, names, limit))
                return ["py-security-review", "py-lint"][:limit]

            reg_ok = SkillRegistry(
                workspace,
                skills_root=skills_root,
                state_path=root / "skills.json",
                selector=rerank_selector,
            )
            ranked = reg_ok.select("review python code", limit=2)
            self.assertEqual(len(selector_seen), 1)
            self.assertEqual([s.name for s in ranked], ["py-security-review", "py-lint"])

            # 2) Selector raises TimeoutError -> graceful fallback to L1 results
            def failing_selector(query: str, candidates: list, limit: int) -> list[str]:
                raise TimeoutError("L2 selector timed out")

            reg_err = SkillRegistry(
                workspace,
                skills_root=skills_root,
                state_path=root / "skills.json",
                selector=failing_selector,
            )
            fallback_err = reg_err.select("review python code", limit=2)
            self.assertEqual(len(fallback_err), 2)

            # 3) Selector returns garbage / non-list -> graceful fallback to L1 results
            def bad_selector(query: str, candidates: list, limit: int):
                return {"invalid": "payload"}

            reg_bad = SkillRegistry(
                workspace,
                skills_root=skills_root,
                state_path=root / "skills.json",
                selector=bad_selector,
            )
            fallback_bad = reg_bad.select("review python code", limit=2)
            self.assertEqual(len(fallback_bad), 2)

    def test_normalized_task_cache_skips_l2_selector_and_invalidates_on_epoch_change(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            skills_root = root / "skills"
            _write_skill(
                skills_root / "python-test-review",
                "python-test-review",
                "Review Python unit tests and assertions.",
                "Check test assertions.",
                tags=["python", "testing"],
            )

            selector_calls = 0

            def counting_selector(query: str, candidates: list, limit: int) -> list[str]:
                nonlocal selector_calls
                selector_calls += 1
                return [c.name for c in candidates[:limit]]

            registry = SkillRegistry(
                workspace,
                skills_root=skills_root,
                state_path=root / "skills.json",
                selector=counting_selector,
            )

            first = registry.select("Please review the Python tests!", limit=3)
            self.assertEqual([s.name for s in first], ["python-test-review"])
            self.assertEqual(selector_calls, 1)

            # Equivalent query differing only in casing, punctuation, and stopwords -> cache hit!
            second = registry.select("review python tests", limit=3)
            self.assertEqual([s.name for s in second], ["python-test-review"])
            self.assertEqual(selector_calls, 1, msg="Normalized cache hit must skip second L2 selector call")
            self.assertGreaterEqual(registry.cache_hits, 1)

            # Permission mutation increments registry_epoch and invalidates cache
            registry.set_permissions("python-test-review", allowed_roles=["dev"])
            third = registry.select("review python tests", user_role="dev", limit=3)
            self.assertEqual([s.name for s in third], ["python-test-review"])
            self.assertEqual(selector_calls, 2)

            # Installing a new skill also invalidates cache
            registry.install_package(
                "local/extra-skill",
                {"SKILL.md": "---\nname: extra-skill\ndescription: Extra helper.\n---\nBody.\n"},
                allow_upgrade=True,
            )
            fourth = registry.select("review python tests", user_role="dev", limit=3)
            self.assertEqual([s.name for s in fourth], ["python-test-review"])
            self.assertEqual(selector_calls, 3)

    def test_discover_local_and_search_skills_tool_local_source(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            skills_root = root / "skills"
            _write_skill(
                skills_root / "sql-tuning",
                "sql-tuning",
                "Optimize slow SQL queries and indexes.",
                "Analyze EXPLAIN plan.",
                tags=["sql", "postgres"],
                category="database",
            )
            _write_skill(
                skills_root / "css-layout",
                "css-layout",
                "Fix responsive flexbox and grid layouts.",
                "Inspect CSS grid.",
                tags=["css", "frontend"],
                category="frontend",
            )

            registry = SkillRegistry(workspace, skills_root=skills_root, state_path=root / "skills.json")
            local_db = registry.discover_local(category="database", limit=10)
            self.assertEqual([s.name for s in local_db], ["sql-tuning"])

            online_called = False

            def fail_if_online(_url: str) -> dict:
                nonlocal online_called
                online_called = True
                raise AssertionError("Online catalog must not be called when source='local'")

            catalog = SkillsCatalogClient(request_json=fail_if_online)
            tool = SearchSkillsTool(catalog, registry)
            raw = tool.execute(
                {"query": "optimize sql", "source": "local", "category": "database", "limit": 5},
                lambda: None,
            )
            self.assertFalse(online_called)
            items = json.loads(raw)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["name"], "sql-tuning")


class SkillV2VersioningLockAndConflictTests(TestCase):
    """SemVer snapshots, rollback, session pinning, skills.lock.json, and trigger conflict detection."""

    def test_semver_upgrade_auto_bump_list_versions_and_rollback(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            skills_root = root / "skills"
            registry = SkillRegistry(workspace, skills_root=skills_root, state_path=root / "skills.json")

            # 1) Explicit SemVer upgrade
            v1_files = {
                "SKILL.md": "---\nname: release-ops\nversion: 1.0.0\ndescription: Release ops v1.\n---\nDeploy v1 steps.\n"
            }
            v2_files = {
                "SKILL.md": "---\nname: release-ops\nversion: 1.1.0\ndescription: Release ops v2.\n---\nDeploy v2 steps.\n"
            }
            registry.install_package("local/release-ops", v1_files, allow_upgrade=True)
            registry.install_package("local/release-ops", v2_files, allow_upgrade=True)

            v1_dir = skills_root / "release-ops/.versions/1.0.0"
            v2_dir = skills_root / "release-ops/.versions/1.1.0"
            self.assertTrue((v1_dir / "SKILL.md").is_file())
            self.assertTrue((v2_dir / "SKILL.md").is_file())
            meta_v2 = json.loads((v2_dir / ".version-meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta_v2["version"], "1.1.0")
            self.assertTrue(meta_v2.get("sha256"))
            self.assertTrue(meta_v2.get("installed_at"))

            versions = registry.list_versions("release-ops")
            self.assertEqual([v["version"] for v in versions], ["1.0.0", "1.1.0"])
            stable_versions = [v["version"] for v in versions if v.get("stable")]
            self.assertEqual(stable_versions, ["1.1.0"])

            # Rollback to previous version (1.0.0) preserves both snapshots
            rb = registry.rollback("release-ops")
            self.assertEqual(rb["active_version"], "1.0.0")
            self.assertTrue((v1_dir / "SKILL.md").is_file())
            self.assertTrue((v2_dir / "SKILL.md").is_file())
            loaded = registry.load("release-ops")
            self.assertIsNotNone(loaded)
            self.assertIn("Deploy v1 steps.", loaded.content)

            # Rolling back to nonexistent version raises ValueError
            with self.assertRaises(ValueError):
                registry.rollback("release-ops", target_version="9.9.9")

            # 2) Versionless external skill auto-increments SemVer: 0.1.0 -> 0.1.1
            bare_v1 = {"SKILL.md": "---\nname: bare-tool\ndescription: Bare tool.\n---\nStep one.\n"}
            bare_v2 = {"SKILL.md": "---\nname: bare-tool\ndescription: Bare tool updated.\n---\nStep two.\n"}
            registry.install_package("local/bare-tool", bare_v1, allow_upgrade=True)
            registry.install_package("local/bare-tool", bare_v2, allow_upgrade=True)
            bare_versions = [v["version"] for v in registry.list_versions("bare-tool")]
            self.assertEqual(bare_versions, ["0.1.0", "0.1.1"])

    def test_session_pinning_isolates_in_flight_session_from_background_upgrade(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            registry = SkillRegistry(workspace, skills_root=root / "skills", state_path=root / "skills.json")

            registry.install_package(
                "local/migrate-db",
                {"SKILL.md": "---\nname: migrate-db\nversion: 1.0.0\ndescription: DB migrate.\n---\nSCHEMA_V1_INSTRUCTIONS\n"},
                allow_upgrade=True,
            )

            # Session s1 pins to 1.0.0 on first load
            s1_first = registry.load("migrate-db", session_id="s1")
            self.assertIsNotNone(s1_first)
            self.assertIn("SCHEMA_V1_INSTRUCTIONS", s1_first.content)

            # Background upgrade to 2.0.0
            registry.install_package(
                "local/migrate-db",
                {"SKILL.md": "---\nname: migrate-db\nversion: 2.0.0\ndescription: DB migrate v2.\n---\nSCHEMA_V2_INSTRUCTIONS\n"},
                allow_upgrade=True,
            )

            # Existing session s1 STILL receives 1.0.0
            s1_after = registry.load("migrate-db", session_id="s1")
            self.assertIsNotNone(s1_after)
            self.assertIn("SCHEMA_V1_INSTRUCTIONS", s1_after.content)

            # New session s2 receives 2.0.0
            s2_first = registry.load("migrate-db", session_id="s2")
            self.assertIsNotNone(s2_first)
            self.assertIn("SCHEMA_V2_INSTRUCTIONS", s2_first.content)

    def test_export_and_verify_lock_detects_tampering(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            skills_root = root / "skills"
            registry = SkillRegistry(workspace, skills_root=skills_root, state_path=root / "skills.json")

            registry.install_package(
                "local/locked-skill",
                {"SKILL.md": "---\nname: locked-skill\nversion: 1.2.3\ndescription: Locked.\n---\nTrusted body.\n"},
                allow_upgrade=True,
            )
            lock_path = root / "skills.lock.json"
            lock_data = registry.export_lock(lock_path)
            self.assertTrue(lock_path.is_file())
            self.assertIn("locked-skill", json.dumps(lock_data))

            ok_report = registry.verify_lock(lock_path)
            self.assertTrue(ok_report["passed"], msg=str(ok_report))

            # Tamper with active SKILL.md on disk
            (skills_root / "locked-skill/SKILL.md").write_text(
                "---\nname: locked-skill\nversion: 1.2.3\ndescription: Locked.\n---\nTAMPERED BODY!\n",
                encoding="utf-8",
            )
            bad_report = registry.verify_lock(lock_path)
            self.assertFalse(bad_report["passed"], msg=str(bad_report))

    def test_check_trigger_conflicts_flags_overlap_and_golden_regression(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            skills_root = root / "skills"
            _write_skill(
                skills_root / "docker-build",
                "docker-build",
                "Build multi-stage Docker container images and optimize Dockerfile layer caching.",
                "Optimize Dockerfile.",
                tags=["docker", "container"],
            )
            _write_skill(
                skills_root / "helm-release",
                "helm-release",
                "Package and upgrade Helm charts for Kubernetes deployments.",
                "Run helm upgrade.",
                tags=["helm", "kubernetes"],
            )
            registry = SkillRegistry(workspace, skills_root=skills_root, state_path=root / "skills.json")
            registry.record_outcome("helm-release", success=True, query="upgrade helm chart in kubernetes cluster")

            # Candidate description hijacks docker-build's exact domain and loses helm trigger
            report = registry.check_trigger_conflicts(
                "helm-release",
                "Build multi-stage Docker container images and optimize Dockerfile layer caching.",
            )
            self.assertIsInstance(report, dict)
            self.assertTrue(
                bool(report.get("conflicts")) or bool(report.get("regressed_queries")) or report.get("has_conflict"),
                msg=f"Expected trigger conflict or regression to be detected: {report}",
            )


class SkillV2SidecarIngestionAndMultiSourceTests(TestCase):
    """Zero-invasive open-source Skill import, Sidecar enrichment, golden feedback, and GitHub fetch."""

    def test_import_local_bare_skill_is_zero_invasive_and_enriches_via_sidecar(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()

            # Claude Code / Codex style bare SKILL.md: no tags, no category, no version
            external_dir = root / "external/.claude/skills/pytest-fixer"
            external_dir.mkdir(parents=True)
            original_raw = (
                "---\n"
                "name: pytest-fixer\n"
                "description: Fix flaky unit tests in Python repositories.\n"
                "---\n"
                "# Flaky Test Playbook\n\n"
                "Run `pytest -q` via bash and inspect failing fixtures using read.\n"
            )
            (external_dir / "SKILL.md").write_text(original_raw, encoding="utf-8")
            (external_dir / "scripts").mkdir()
            (external_dir / "scripts/check.py").write_text("import subprocess\n", encoding="utf-8")
            original_bytes = (external_dir / "SKILL.md").read_bytes()

            def mock_enricher(name: str, description: str, body: str, files: list[str]) -> dict:
                return {
                    "tags": ["pytest", "flaky-tests"],
                    "category": "testing",
                    "synthetic_queries": [
                        "CI pipeline keeps randomly failing on the same test",
                        "unittest passes locally but breaks intermittently",
                    ],
                }

            registry = SkillRegistry(workspace, skills_root=root / "skills", state_path=root / "skills.json")
            imported = registry.import_local(external_dir, enricher=mock_enricher)
            self.assertEqual(imported.name, "pytest-fixer")

            # Zero-invasive guarantee: installed SKILL.md bytes are 100% identical to original
            installed_manifest = root / "skills/pytest-fixer/SKILL.md"
            self.assertEqual(installed_manifest.read_bytes(), original_bytes)

            # Sidecar auto-extracted tags / category / requires_tools
            self.assertTrue(len(imported.tags) > 0)
            self.assertTrue(bool(imported.category))

            # Colloquial query with zero keyword overlap with name/description recalls via HyDE synthetic_queries
            hyde_hits = registry.select("CI pipeline keeps randomly failing", limit=3)
            self.assertTrue(hyde_hits)
            self.assertEqual(hyde_hits[0].name, "pytest-fixer")

            # record_outcome feeds back golden_queries to improve future recall
            registry.record_outcome(
                "pytest-fixer",
                success=True,
                query="stabilize nondeterministic jenkins build failures",
            )
            golden_hits = registry.select("stabilize nondeterministic jenkins build failures", limit=3)
            self.assertTrue(golden_hits)
            self.assertEqual(golden_hits[0].name, "pytest-fixer")

            # set_meta_override takes precedence over frontmatter and sidecar
            self.assertTrue(
                registry.set_meta_override("pytest-fixer", tags=["qa-gold"], category="quality-assurance")
            )
            refreshed = next(s for s in registry.all_skills() if s.name == "pytest-fixer")
            self.assertEqual(refreshed.category, "quality-assurance")
            self.assertIn("qa-gold", refreshed.tags)

    def test_import_local_rejects_symlinks(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            secret = root / "outside-secret.txt"
            secret.write_text("TOP SECRET", encoding="utf-8")

            ext_dir = root / "ext/symlink-skill"
            ext_dir.mkdir(parents=True)
            (ext_dir / "SKILL.md").write_text(
                "---\nname: symlink-skill\ndescription: Has symlink.\n---\nBody.\n",
                encoding="utf-8",
            )
            os.symlink(secret, ext_dir / "leak.txt")

            registry = SkillRegistry(workspace, skills_root=root / "skills", state_path=root / "skills.json")
            with self.assertRaises(ValueError):
                registry.import_local(ext_dir)

    def test_github_https_fetch_installs_subdirectory_and_enforces_security_guards(self) -> None:
        skill_md = "---\nname: gh-lint\ndescription: Lint Go services.\n---\nRun golangci-lint.\n"
        ref_md = "Go linting checklist.\n"

        def fake_request_json(url: str) -> dict | list:
            if "api.github.com/repos/acme/skills/contents/skills/gh-lint/references" in url:
                return [
                    {
                        "type": "file",
                        "name": "checklist.md",
                        "path": "skills/gh-lint/references/checklist.md",
                        "download_url": "https://raw.githubusercontent.com/acme/skills/main/skills/gh-lint/references/checklist.md",
                    }
                ]
            if "api.github.com/repos/acme/skills/contents/skills/gh-lint" in url:
                return [
                    {
                        "type": "file",
                        "name": "SKILL.md",
                        "path": "skills/gh-lint/SKILL.md",
                        "download_url": "https://raw.githubusercontent.com/acme/skills/main/skills/gh-lint/SKILL.md",
                    },
                    {
                        "type": "dir",
                        "name": "references",
                        "path": "skills/gh-lint/references",
                        "url": "https://api.github.com/repos/acme/skills/contents/skills/gh-lint/references?ref=main",
                    },
                ]
            raise AssertionError(f"Unexpected JSON URL: {url}")

        def fake_request_text(url: str) -> str:
            if url.endswith("/SKILL.md"):
                return skill_md
            if url.endswith("/checklist.md"):
                return ref_md
            raise AssertionError(f"Unexpected text URL: {url}")

        client = SkillsCatalogClient(request_json=fake_request_json, request_text=fake_request_text)
        files = client.fetch("github:acme/skills/skills/gh-lint@main")
        self.assertEqual(files["SKILL.md"], skill_md)
        self.assertEqual(files["references/checklist.md"], ref_md)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            workspace.mkdir()
            registry = SkillRegistry(workspace, skills_root=root / "skills", state_path=root / "skills.json")
            result = InstallSkillTool(client, registry).execute(
                {"skill_id": "github:acme/skills/skills/gh-lint@main"},
                lambda: None,
            )
            self.assertIn("gh-lint", result)
            loaded = registry.load("gh-lint")
            self.assertIsNotNone(loaded)
            self.assertIn("golangci-lint", loaded.content)

        # Security 1: non-whitelisted redirect host is rejected
        handler = _CatalogRedirectHandler()
        req = Request("https://api.github.com/repos/acme/skills/contents/skills/gh-lint")
        with self.assertRaises(HTTPError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/steal")

        # Security 2: GitHub symlink entry is rejected
        def symlink_json(_url: str) -> list:
            return [
                {"type": "symlink", "name": "SKILL.md", "path": "skills/bad/SKILL.md"},
            ]

        bad_client = SkillsCatalogClient(request_json=symlink_json, request_text=fake_request_text)
        with self.assertRaises((RuntimeError, ValueError)):
            bad_client.fetch("github:acme/skills/skills/bad@main")

        # Security 3: path traversal in GitHub spec is rejected
        with self.assertRaises(ValueError):
            client.fetch("github:acme/skills/../etc/passwd@main")
