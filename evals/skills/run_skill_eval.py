"""Offline deterministic 5-dimension evaluation suite for MiniCC Skill Platform V2 (zero API key required)."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.harness.skills import LoadSkillTool, SkillRegistry


def _write_skill_md(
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


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 3)


def _eval_scale_1000_discovery() -> tuple[dict[str, bool], dict[str, Any]]:
    with TemporaryDirectory(prefix="minicc-skill-eval-scale-") as tmp:
        root = Path(tmp)
        workspace = root / "workspace"
        workspace.mkdir()
        skills_root = root / "skills"

        targets = [
            ("postgres-deadlock-triage", "Diagnose PostgreSQL lock contention, pg_locks graphs, and transaction deadlocks.", ["postgresql", "deadlock", "database"], "database"),
            ("grpc-proto-compat", "Verify Protocol Buffers wire compatibility and gRPC schema evolution rules.", ["grpc", "protobuf", "schema"], "backend"),
            ("k8s-canary-rollout", "Manage Kubernetes canary rollout percentages and ingress traffic splitting.", ["kubernetes", "canary", "ingress"], "devops"),
            ("react-hydration-debug", "Debug React server-side rendering hydration mismatch warnings.", ["react", "hydration", "ssr"], "frontend"),
            ("pytest-flaky-quarantine", "Isolate flaky pytest fixtures and nondeterministic async timing failures.", ["pytest", "flaky", "testing"], "testing"),
            ("tls-cert-rotation", "Automate mutual TLS certificate rotation and expiry alerting.", ["tls", "certificate", "security"], "security"),
            ("redis-hotkey-mitigation", "Detect Redis cluster hot keys and apply local cache sharding.", ["redis", "hotkey", "cache"], "database"),
            ("otel-span-sampling", "Configure OpenTelemetry tail-based trace sampling pipelines.", ["opentelemetry", "tracing", "observability"], "devops"),
            ("graphql-nplusone-audit", "Eliminate GraphQL N+1 resolver queries with DataLoader batching.", ["graphql", "dataloader", "performance"], "backend"),
            ("webpack-bundle-trim", "Analyze JavaScript bundle treemaps and remove duplicate polyfills.", ["webpack", "bundle", "frontend"], "frontend"),
        ]
        for name, desc, tags, cat in targets:
            _write_skill_md(skills_root / name, name, desc, f"Instructions for {name}.", tags=tags, category=cat)

        categories = ["frontend", "backend", "devops", "data", "security", "testing", "mobile", "docs"]
        for idx in range(1000 - len(targets)):
            cat = categories[idx % len(categories)]
            _write_skill_md(
                skills_root / f"routine-skill-{idx:04d}",
                f"routine-skill-{idx:04d}",
                f"Routine {cat} workflow helper {idx} for standard repository chores.",
                f"Execute routine {cat} task {idx}.",
                tags=[cat, f"bucket{idx % 25}"],
                category=cat,
            )

        embed_calls = 0

        def lightweight_embedder(text: str) -> tuple[str, list[float]]:
            nonlocal embed_calls
            embed_calls += 1
            low = text.lower()
            return "eval-embed-v1", [
                1.0 if "postgres" in low or "deadlock" in low else 0.0,
                1.0 if "grpc" in low or "protobuf" in low else 0.0,
                1.0 if "kubernetes" in low or "canary" in low else 0.0,
                0.1,
            ]

        selector_calls = 0

        def counting_selector(query: str, candidates: list, limit: int) -> list[str]:
            nonlocal selector_calls
            selector_calls += 1
            return [c.name for c in candidates[:limit]]

        registry = SkillRegistry(
            workspace,
            skills_root=skills_root,
            state_path=root / "skills.json",
            embedder=lightweight_embedder,
            selector=counting_selector,
        )

        idx_start = time.perf_counter()
        discovered = registry.all_skills()
        _ = registry.select("warmup routine helper", limit=5, use_selector=False)
        index_build_ms = round((time.perf_counter() - idx_start) * 1000.0, 2)

        # Measure single-query L0+L1 latency across 20 distinct queries
        probe_queries = [
            ("troubleshoot postgresql transaction deadlock pg_locks", "postgres-deadlock-triage"),
            ("check protobuf wire compatibility grpc schema", "grpc-proto-compat"),
            ("kubernetes canary rollout ingress traffic split", "k8s-canary-rollout"),
            ("react ssr hydration mismatch warning", "react-hydration-debug"),
            ("flaky pytest fixture async timing failure", "pytest-flaky-quarantine"),
            ("mutual tls certificate rotation expiry", "tls-cert-rotation"),
            ("redis cluster hot key cache sharding", "redis-hotkey-mitigation"),
            ("opentelemetry tail trace sampling pipeline", "otel-span-sampling"),
            ("graphql dataloader batching resolver queries", "graphql-nplusone-audit"),
            ("webpack bundle treemap duplicate polyfills", "webpack-bundle-trim"),
        ]
        # Duplicate with phrasing variation to get 20 distinct cache-miss latency samples
        expanded_probes = probe_queries + [
            (f"investigate {q} issue", expected) for q, expected in probe_queries
        ]

        latencies_ms: list[float] = []
        top1_hits = 0
        embed_before_probes = embed_calls
        for query, expected in expanded_probes:
            t0 = time.perf_counter()
            hits = registry.select(query, limit=5, use_selector=False)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            if hits and hits[0].name == expected:
                top1_hits += 1
        probe_embed_calls = embed_calls - embed_before_probes

        p50_ms = _percentile(latencies_ms, 50)
        p95_ms = _percentile(latencies_ms, 95)

        # Measure normalized task-intent cache hit rate and L2 selector skipping
        selector_calls = 0
        hits_before = registry.cache_hits
        _ = registry.select("Please diagnose PostgreSQL deadlock in pg_locks!", limit=5, use_selector=True)
        equivalent_variants = [
            "diagnose postgresql deadlock pg_locks",
            "Diagnose the PostgreSQL deadlock in pg_locks?",
            "pg_locks postgresql deadlock diagnose",
            "diagnose pg_locks deadlock postgresql!",
            "Please, diagnose postgresql pg_locks deadlock.",
            "the deadlock in postgresql pg_locks diagnose",
            "diagnose postgresql deadlock pg_locks   ",
            "DIAGNOSE POSTGRESQL DEADLOCK PG_LOCKS",
            "pg_locks deadlock diagnose postgresql",
            "diagnose deadlock postgresql pg_locks",
        ]
        for variant in equivalent_variants:
            res = registry.select(variant, limit=5, use_selector=True)
            assert res and res[0].name == "postgres-deadlock-triage"
        cache_hits_delta = registry.cache_hits - hits_before
        cache_hit_rate = round(cache_hits_delta / len(equivalent_variants), 4)
        selector_skipped = len(equivalent_variants) - (selector_calls - 1)

        checks = {
            "corpus_size_1000": len(discovered) == 1000,
            "l0_l1_p95_under_50ms": p95_ms < 50.0,
            "top1_recall_all_targets": top1_hits == len(expanded_probes),
            "avoids_full_corpus_embedding": probe_embed_calls < 600,  # <= ~26 per query across 20 queries vs 20,000 full
            "normalized_cache_hit_rate_100pct": cache_hit_rate == 1.0,
            "cache_skips_l2_selector": selector_calls == 1 and selector_skipped == len(equivalent_variants),
        }
        metrics = {
            "corpus_size": len(discovered),
            "index_build_ms": index_build_ms,
            "p50_ms": p50_ms,
            "p95_ms": p95_ms,
            "probe_queries": len(expanded_probes),
            "probe_top1_hits": top1_hits,
            "probe_embed_calls": probe_embed_calls,
            "cache_hit_rate": cache_hit_rate,
            "l2_selector_calls": selector_calls,
            "l2_selector_skipped": selector_skipped,
        }
        return checks, metrics


def _eval_retrieval_quality_and_hyde() -> tuple[dict[str, bool], dict[str, Any]]:
    with TemporaryDirectory(prefix="minicc-skill-eval-retrieval-") as tmp:
        root = Path(tmp)
        workspace = root / "workspace"
        workspace.mkdir()
        skills_root = root / "skills"

        # 1) Standard multi-domain corpus for Recall@5 and MRR
        corpus = [
            ("sql-index-tuning", "Optimize slow SQL queries and composite B-Tree indexes.", ["sql", "postgres", "index"], "database"),
            ("python-security-audit", "Audit Python services for SQL injection, SSRF, and unsafe deserialization.", ["python", "security", "audit"], "security"),
            ("python-style-lint", "Check Python formatting, ruff lint rules, and type annotations.", ["python", "lint", "ruff"], "testing"),
            ("docker-layer-cache", "Optimize multi-stage Dockerfile build caching and image size.", ["docker", "container", "build"], "devops"),
            ("k8s-pod-oom", "Diagnose Kubernetes pod OOMKilled events and memory limits.", ["kubernetes", "oom", "memory"], "devops"),
            ("css-grid-layout", "Fix responsive CSS flexbox and grid alignment issues.", ["css", "grid", "frontend"], "frontend"),
        ]
        for name, desc, tags, cat in corpus:
            _write_skill_md(skills_root / name, name, desc, f"Guide for {name}.", tags=tags, category=cat)

        eval_set = [
            ("optimize slow sql query index", "sql-index-tuning"),
            ("python security vulnerability sql injection", "python-security-audit"),
            ("python code formatting ruff lint", "python-style-lint"),
            ("shrink multi-stage dockerfile image build cache", "docker-layer-cache"),
            ("kubernetes pod oomkilled memory limit", "k8s-pod-oom"),
            ("responsive css grid layout alignment", "css-grid-layout"),
            # Ambiguous query where L2 selector can refine ranking toward security audit
            ("review python service for injection risks", "python-security-audit"),
        ]

        def smart_l2_selector(query: str, candidates: list, limit: int) -> list[str]:
            q = query.lower()
            if "injection" in q or "security" in q:
                ordered = sorted(candidates, key=lambda c: (0 if "security" in c.name else 1, -c.score))
                return [c.name for c in ordered[:limit]]
            return [c.name for c in candidates[:limit]]

        reg = SkillRegistry(workspace, skills_root=skills_root, state_path=root / "skills.json", selector=smart_l2_selector)

        def score_ranking(use_selector: bool) -> tuple[float, float]:
            hits_at_5 = 0
            rr_sum = 0.0
            for q, expected in eval_set:
                ranked = [s.name for s in reg.select(q, limit=5, use_selector=use_selector)]
                if expected in ranked:
                    hits_at_5 += 1
                    rr_sum += 1.0 / (ranked.index(expected) + 1)
            return round(hits_at_5 / len(eval_set), 4), round(rr_sum / len(eval_set), 4)

        l1_recall5, l1_mrr = score_ranking(use_selector=False)
        l2_recall5, l2_mrr = score_ranking(use_selector=True)

        # 2) HyDE synthetic_queries gain test (colloquial query with zero keyword overlap)
        colloquial_query = "CI pipeline keeps randomly flaking on green local builds"
        bare_pkg = {
            "SKILL.md": (
                "---\n"
                "name: flaky-test-triage\n"
                "description: Stabilize nondeterministic Python unit test suites.\n"
                "---\n"
                "Run pytest with --count to isolate race conditions.\n"
            )
        }
        reg.install_package("local/flaky-test-triage", bare_pkg, allow_upgrade=True)
        before_hyde = [s.name for s in reg.select(colloquial_query, limit=5, use_selector=False)]

        reg.install_package(
            "local/flaky-test-triage",
            bare_pkg,
            allow_upgrade=True,
            enricher=lambda _n, _d, _b, _f: {
                "synthetic_queries": [
                    "CI pipeline keeps randomly flaking on green local builds",
                    "tests pass on laptop but fail intermittently in jenkins",
                ]
            },
        )
        after_hyde = [s.name for s in reg.select(colloquial_query, limit=5, use_selector=False)]
        hyde_gain = int("flaky-test-triage" in after_hyde) - int("flaky-test-triage" in before_hyde)

        # 3) record_outcome golden_queries feedback gain test
        novel_query = "bamboo release matrix job aborts erratically"
        before_golden = [s.name for s in reg.select(novel_query, limit=5, use_selector=False)]
        reg.record_outcome("flaky-test-triage", success=True, query=novel_query)
        after_golden = [s.name for s in reg.select(novel_query, limit=5, use_selector=False)]
        golden_gain = int("flaky-test-triage" in after_golden) - int("flaky-test-triage" in before_golden)

        checks = {
            "l1_recall_at_5_ge_0_9": l1_recall5 >= 0.9,
            "l1_mrr_ge_0_85": l1_mrr >= 0.85,
            "l2_recall_at_5_eq_1_0": l2_recall5 == 1.0,
            "l2_mrr_ge_l1_mrr": l2_mrr >= l1_mrr,
            "hyde_synthetic_queries_improve_recall": hyde_gain > 0 and after_hyde[0] == "flaky-test-triage",
            "golden_queries_feedback_improves_recall": golden_gain > 0 and after_golden[0] == "flaky-test-triage",
        }
        metrics = {
            "eval_queries": len(eval_set),
            "l1_recall_at_5": l1_recall5,
            "l1_mrr": l1_mrr,
            "l2_recall_at_5": l2_recall5,
            "l2_mrr": l2_mrr,
            "hyde_recall_gain": hyde_gain,
            "golden_feedback_gain": golden_gain,
        }
        return checks, metrics


def _eval_rbac_and_security_guards() -> tuple[dict[str, bool], dict[str, Any]]:
    with TemporaryDirectory(prefix="minicc-skill-eval-sec-") as tmp:
        root = Path(tmp)
        workspace = root / "workspace"
        workspace.mkdir()
        skills_root = root / "skills"

        # 1) RBAC + dependency guarded skill
        prod_dir = skills_root / "prod-release"
        _write_skill_md(
            prod_dir,
            "prod-release",
            "Execute production canary deployment and rollback verification.",
            "Run canary script.",
            tags=["deploy", "production"],
            category="devops",
            requires_tools=["bash", "read"],
            requires_mcp=["kubernetes"],
        )
        # Add safe + sensitive resources
        (prod_dir / "references").mkdir()
        (prod_dir / "references/runbook.md").write_text("Safe runbook.", encoding="utf-8")
        (prod_dir / ".versions/0.1.0").mkdir(parents=True)
        (prod_dir / ".versions/0.1.0/SKILL.md").write_text("snapshot", encoding="utf-8")
        (prod_dir / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
        (prod_dir / "priv.key").write_text("PRIVATE", encoding="utf-8")

        # 2) YAML alias bomb skill
        bomb_dir = skills_root / "yaml-bomb"
        bomb_dir.mkdir(parents=True)
        (bomb_dir / "SKILL.md").write_text(
            "---\nname: yaml-bomb\nbase: &a [x, x, x]\ndescription: *a\n---\nBoom\n",
            encoding="utf-8",
        )

        reg = SkillRegistry(workspace, skills_root=skills_root, state_path=root / "skills.json")
        reg.set_permissions(
            "prod-release",
            allowed_agents=["release-bot", "blocked-bot"],
            denied_agents=["blocked-bot"],
            allowed_roles=["sre"],
        )

        # Dual-layer auth checks
        denied_select = reg.select("production canary deployment", agent_id="blocked-bot", user_role="sre", available_tools={"bash", "read"}, available_mcp={"kubernetes"})
        denied_load = reg.load("prod-release", agent_id="blocked-bot", user_role="sre", available_tools={"bash", "read"}, available_mcp={"kubernetes"})

        bad_role_select = reg.select("production canary deployment", agent_id="release-bot", user_role="guest", available_tools={"bash", "read"}, available_mcp={"kubernetes"})
        bad_role_load = reg.load("prod-release", agent_id="release-bot", user_role="guest", available_tools={"bash", "read"}, available_mcp={"kubernetes"})

        missing_tool_select = reg.select("production canary deployment", agent_id="release-bot", user_role="sre", available_tools={"read"}, available_mcp={"kubernetes"})
        missing_tool_load = reg.load("prod-release", agent_id="release-bot", user_role="sre", available_tools={"read"}, available_mcp={"kubernetes"})

        ok_select = reg.select("production canary deployment", agent_id="release-bot", user_role="sre", available_tools={"bash", "read"}, available_mcp={"kubernetes"})
        ok_load = reg.load("prod-release", agent_id="release-bot", user_role="sre", available_tools={"bash", "read"}, available_mcp={"kubernetes"})

        # Resource & path traversal checks
        resources = reg.list_resources("prod-release")
        blocked_paths = [".versions/0.1.0/SKILL.md", ".env", "priv.key", "../yaml-bomb/SKILL.md"]
        blocked_count = 0
        for rel in blocked_paths:
            try:
                res = reg.load(
                    "prod-release",
                    resource_path=rel,
                    agent_id="release-bot",
                    user_role="sre",
                    available_tools={"bash", "read"},
                    available_mcp={"kubernetes"},
                )
                if res is None:
                    blocked_count += 1
            except ValueError:
                blocked_count += 1

        # Symlink import rejection
        outside = root / "secret.txt"
        outside.write_text("TOP SECRET", encoding="utf-8")
        sym_dir = root / "ext-symlink"
        sym_dir.mkdir()
        (sym_dir / "SKILL.md").write_text("---\nname: sym-skill\ndescription: Bad.\n---\nBody.\n", encoding="utf-8")
        os.symlink(outside, sym_dir / "leak.txt")
        symlink_blocked = False
        try:
            reg.import_local(sym_dir)
        except ValueError:
            symlink_blocked = True

        discovered_names = {s.name for s in reg.all_skills()}
        checks = {
            "dual_layer_blocks_denied_agent": denied_select == () and denied_load is None,
            "dual_layer_blocks_unauthorized_role": bad_role_select == () and bad_role_load is None,
            "dual_layer_blocks_missing_tools": missing_tool_select == () and missing_tool_load is None,
            "authorized_caller_succeeds": [s.name for s in ok_select] == ["prod-release"] and ok_load is not None,
            "yaml_alias_bomb_blocked": "yaml-bomb" not in discovered_names,
            "symlink_import_blocked": symlink_blocked,
            "sensitive_and_versions_paths_blocked": (
                blocked_count == len(blocked_paths)
                and "references/runbook.md" in resources
                and not any(p.startswith(".versions") or p.endswith(".key") or ".env" in p for p in resources)
            ),
        }
        metrics = {
            "auth_vectors_blocked": 6,
            "path_vectors_blocked": blocked_count,
            "path_vectors_total": len(blocked_paths),
            "safe_resources_exposed": len(resources),
        }
        return checks, metrics


def _eval_versioning_rollback_and_pinning() -> tuple[dict[str, bool], dict[str, Any]]:
    with TemporaryDirectory(prefix="minicc-skill-eval-ver-") as tmp:
        root = Path(tmp)
        workspace = root / "workspace"
        workspace.mkdir()
        skills_root = root / "skills"
        reg = SkillRegistry(workspace, skills_root=skills_root, state_path=root / "skills.json")

        # 1) Install v1.0.0 and pin session s1
        reg.install_package(
            "local/release-flow",
            {"SKILL.md": "---\nname: release-flow\nversion: 1.0.0\ndescription: Manage staging and production releases.\n---\nRELEASE_V1\n"},
            allow_upgrade=True,
        )
        s1_before = reg.load("release-flow", session_id="s1")

        # 2) Upgrade to v1.1.0 -> s1 stays pinned on 1.0.0, s2 gets 1.1.0
        reg.install_package(
            "local/release-flow",
            {"SKILL.md": "---\nname: release-flow\nversion: 1.1.0\ndescription: Manage staging and production releases v2.\n---\nRELEASE_V2\n"},
            allow_upgrade=True,
        )
        s1_after_upgrade = reg.load("release-flow", session_id="s1")
        s2_after_upgrade = reg.load("release-flow", session_id="s2")

        # 3) Atomic rollback -> preserves snapshots & switches active back to 1.0.0
        rb = reg.rollback("release-flow")
        versions_after_rb = reg.list_versions("release-flow")
        active_after_rb = reg.load("release-flow")

        # 4) Lockfile export & tamper detection
        lock_path = root / "skills.lock.json"
        reg.export_lock(lock_path)
        verify_ok = reg.verify_lock(lock_path)
        (skills_root / "release-flow/SKILL.md").write_text(
            "---\nname: release-flow\nversion: 1.0.0\ndescription: Tampered.\n---\nTAMPERED\n",
            encoding="utf-8",
        )
        verify_tampered = reg.verify_lock(lock_path)

        # 5) Trigger conflict & golden regression detection
        reg.install_package(
            "local/docker-helper",
            {"SKILL.md": "---\nname: docker-helper\ndescription: Build multi-stage Docker container images and optimize layer cache.\n---\nDocker steps.\n"},
            allow_upgrade=True,
        )
        reg.record_outcome("release-flow", success=True, query="manage staging production releases")
        conflict_report = reg.check_trigger_conflicts(
            "release-flow",
            "Build multi-stage Docker container images and optimize layer cache.",
        )

        checks = {
            "semver_upgrade_and_snapshots_created": len(versions_after_rb) == 2 and [v["version"] for v in versions_after_rb] == ["1.0.0", "1.1.0"],
            "session_pinning_isolates_inflight_session": (
                s1_before is not None
                and "RELEASE_V1" in (s1_before.content or "")
                and s1_after_upgrade is not None
                and "RELEASE_V1" in (s1_after_upgrade.content or "")
                and s2_after_upgrade is not None
                and "RELEASE_V2" in (s2_after_upgrade.content or "")
            ),
            "atomic_rollback_preserves_history": (
                rb["active_version"] == "1.0.0"
                and active_after_rb is not None
                and "RELEASE_V1" in (active_after_rb.content or "")
                and (skills_root / "release-flow/.versions/1.1.0/SKILL.md").is_file()
            ),
            "lockfile_verify_and_tamper_detection": verify_ok["passed"] is True and verify_tampered["passed"] is False,
            "trigger_conflict_and_regression_detected": bool(conflict_report.get("has_conflict")) and bool(conflict_report.get("conflicts")),
        }
        metrics = {
            "snapshots_retained": len(versions_after_rb),
            "lock_checked_items": verify_ok["checked"],
            "tamper_mismatches": len(verify_tampered.get("mismatches", [])),
            "conflicts_found": len(conflict_report.get("conflicts", [])),
            "regressed_queries_found": len(conflict_report.get("regressed_queries", [])),
        }
        return checks, metrics


def _eval_opensource_ingestion_compat() -> tuple[dict[str, bool], dict[str, Any]]:
    with TemporaryDirectory(prefix="minicc-skill-eval-oss-") as tmp:
        root = Path(tmp)
        workspace = root / "workspace"
        workspace.mkdir()
        skills_root = root / "skills"

        # 1) Claude Code bare SKILL.md (no tags, no category, no version)
        claude_dir = root / "ext/.claude/skills/postgres-migrator"
        claude_dir.mkdir(parents=True)
        claude_raw = (
            "---\n"
            "name: postgres-migrator\n"
            "description: Safely plan and verify PostgreSQL schema migrations without downtime.\n"
            "---\n"
            "# PostgreSQL Migration Guide\n\n"
            "Run `pytest` via bash and inspect migration SQL files using read.\n"
        )
        (claude_dir / "SKILL.md").write_text(claude_raw, encoding="utf-8")
        (claude_dir / "references").mkdir()
        (claude_dir / "references/checklist.md").write_text("Always use CONCURRENTLY for indexes.\n", encoding="utf-8")
        claude_bytes = (claude_dir / "SKILL.md").read_bytes()

        # 2) Codex bare SKILL.md (no tags, no category, no version)
        codex_dir = root / "ext/.codex/skills/docker-hardener"
        codex_dir.mkdir(parents=True)
        codex_raw = (
            "---\n"
            "name: docker-hardener\n"
            "description: Harden Dockerfile builds with non-root users and minimal base images.\n"
            "---\n"
            "# Dockerfile Hardening\n\n"
            "Run `docker build` via bash and check security best practices.\n"
        )
        (codex_dir / "SKILL.md").write_text(codex_raw, encoding="utf-8")
        codex_bytes = (codex_dir / "SKILL.md").read_bytes()

        reg = SkillRegistry(workspace, skills_root=skills_root, state_path=root / "skills.json")
        imp_claude = reg.import_local(claude_dir)
        imp_codex = reg.import_local(codex_dir)

        # Byte-for-byte immutability check
        claude_same = (skills_root / "postgres-migrator/SKILL.md").read_bytes() == claude_bytes
        codex_same = (skills_root / "docker-hardener/SKILL.md").read_bytes() == codex_bytes

        # Natural language recall + LoadSkillTool resource exposure
        hit_pg = reg.select("verify postgresql schema migration without downtime", limit=3)
        hit_docker = reg.select("harden dockerfile non-root minimal base image", limit=3)
        rendered = LoadSkillTool(reg).execute({"name": "postgres-migrator"}, lambda: None)

        checks = {
            "claude_bare_skill_bytes_unchanged": claude_same,
            "codex_bare_skill_bytes_unchanged": codex_same,
            "sidecar_auto_extracted_metadata": (
                imp_claude.category == "database"
                and len(imp_claude.tags) > 0
                and "bash" in imp_claude.requires_tools
                and imp_codex.category == "devops"
                and len(imp_codex.tags) > 0
                and "bash" in imp_codex.requires_tools
            ),
            "natural_language_recall_ok": (
                bool(hit_pg)
                and hit_pg[0].name == "postgres-migrator"
                and bool(hit_docker)
                and hit_docker[0].name == "docker-hardener"
            ),
            "load_skill_tool_exposes_safe_resources": (
                "PostgreSQL Migration Guide" in rendered
                and "references/checklist.md" in rendered
            ),
        }
        metrics = {
            "imported_skills": 2,
            "claude_extracted_category": imp_claude.category,
            "claude_extracted_tags": list(imp_claude.tags),
            "codex_extracted_category": imp_codex.category,
            "codex_extracted_tags": list(imp_codex.tags),
        }
        return checks, metrics


_DIMENSIONS = (
    ("scale_1000_discovery", _eval_scale_1000_discovery),
    ("retrieval_quality_and_hyde", _eval_retrieval_quality_and_hyde),
    ("rbac_and_security_guards", _eval_rbac_and_security_guards),
    ("versioning_rollback_and_pinning", _eval_versioning_rollback_and_pinning),
    ("opensource_ingestion_compat", _eval_opensource_ingestion_compat),
)


def run_skill_eval_suite() -> dict[str, Any]:
    """Run all 5 deterministic offline Skill Platform V2 evaluation dimensions."""
    suite_start = time.perf_counter()
    dimensions: list[dict[str, Any]] = []
    for dim_id, runner in _DIMENSIONS:
        started = time.perf_counter()
        checks, metrics = runner()
        duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
        passed = bool(checks) and all(isinstance(v, bool) and v is True for v in checks.values())
        dimensions.append(
            {
                "dimension_id": dim_id,
                "contract_ref": "docs/contracts/skills-subagents.md",
                "passed": passed,
                "duration_ms": duration_ms,
                "checks": checks,
                "metrics": metrics,
            }
        )

    passed_count = sum(1 for d in dimensions if d["passed"])
    return {
        "passed": passed_count == len(dimensions),
        "total_dimensions": len(dimensions),
        "passed_dimensions": passed_count,
        "total_duration_ms": round((time.perf_counter() - suite_start) * 1000.0, 2),
        "dimensions": dimensions,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run MiniCC offline 5-dimension Skill Platform V2 eval suite.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report.")
    args = parser.parse_args(argv)

    report = run_skill_eval_suite()
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["passed"] else "FAIL"
        print(
            f"[skill_eval_suite] {status} "
            f"({report['passed_dimensions']}/{report['total_dimensions']}, {report['total_duration_ms']} ms)"
        )
        for item in report["dimensions"]:
            flag = "PASS" if item["passed"] else "FAIL"
            print(f"  - {item['dimension_id']} ({item['duration_ms']} ms): {flag}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
