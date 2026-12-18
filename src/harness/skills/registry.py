"""Skill discovery, 4-stage funnel matching, governance, versioning, and deferred loading."""

from __future__ import annotations

from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import re
from typing import Any, Protocol

import yaml

from src.adapters.storage.json_file import load_disabled, read_json, state_root, update_json
from src.harness.retrieval.lexical import blend_hybrid_score, bm25_score, corpus_stats, embed_batch, tokenize
from src.harness.skills.ingestion import (
    PACKAGE_MAX_BYTES,
    PACKAGE_MAX_FILES,
    RESOURCE_LIMIT,
    SkillEnricher,
    collect_local_package_files,
    detect_workspace_tech_stack,
    extract_sidecar_metadata,
    is_safe_resource_rel_path,
    validate_rel_path,
)
from src.harness.skills.versioning import (
    activate_files,
    compute_dir_sha256,
    list_versions_on_disk,
    read_snapshot_files,
    resolve_install_version,
    write_version_snapshot,
)

logger = logging.getLogger(__name__)
EmbeddingFunction = Callable[[str], tuple[str, list[float]] | None]
SkillSelector = Callable[[str, list["Skill"], int], list[str]]

_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$")
_SCOPE_PRIORITY = {"enterprise": 3, "personal": 2, "project": 1}
_COARSE_TOP_M = 25
_MAX_GOLDEN_QUERIES = 20
_MAX_AUDIT_LOG = 500


@dataclass(frozen=True)
class Skill:
    id: str
    name: str
    content: str | None
    source: str
    description: str = ""
    tags: tuple[str, ...] = ()
    path: Path | None = None
    enabled: bool = True
    model_invocable: bool = True
    user_invocable: bool = True
    score: float = 0.0
    reasons: tuple[str, ...] = ()
    category: str = ""
    allowed_agents: tuple[str, ...] = ()
    version: str = ""
    scope: str = "personal"
    allowed_roles: tuple[str, ...] = ()
    denied_agents: tuple[str, ...] = ()
    requires_tools: tuple[str, ...] = ()
    requires_mcp: tuple[str, ...] = ()
    requires_tech_stack: tuple[str, ...] = ()
    synthetic_queries: tuple[str, ...] = ()
    golden_queries: tuple[str, ...] = ()

    @property
    def body(self) -> str | None:
        return self.content


class SkillProvider(Protocol):
    def select(self, query: str, *, agent_id: str | None = None, limit: int = 5) -> tuple[Skill, ...]: ...


@dataclass(frozen=True)
class _ParsedSkill:
    name: str
    description: str
    body: str
    tags: tuple[str, ...]
    model_invocable: bool
    user_invocable: bool
    category: str
    allowed_agents: tuple[str, ...]
    denied_agents: tuple[str, ...]
    allowed_roles: tuple[str, ...]
    requires_tools: tuple[str, ...]
    requires_mcp: tuple[str, ...]
    requires_tech_stack: tuple[str, ...]
    version: str
    scope: str


def _validate_rel_path(raw_path: str, label: str = "Skill path") -> str:
    return validate_rel_path(raw_path, label)


def _normalize_task_signature(query: str) -> str:
    terms = sorted(set(tokenize(query, drop_stopwords=True)))
    return " ".join(terms) if terms else " ".join(query.strip().casefold().split())


def _normalize_str_set(items: tuple[str, ...] | list[str] | set[str] | None) -> tuple[str, ...] | None:
    if items is None:
        return None
    return tuple(sorted({item.strip().casefold() for item in items if isinstance(item, str) and item.strip()}))


def _append_audit(data: dict[str, Any], action: str, skill: str, detail: dict[str, Any] | None = None) -> None:
    log = data.get("audit_log")
    if not isinstance(log, list):
        log = []
        data["audit_log"] = log
    log.append(
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "action": action,
            "skill": skill,
            "detail": detail or {},
        }
    )
    if len(log) > _MAX_AUDIT_LOG:
        del log[:-_MAX_AUDIT_LOG]


def _usage_boost(entry: object) -> float:
    if not isinstance(entry, dict):
        return 0.0
    count = entry.get("count", 0)
    if not isinstance(count, int) or count <= 0:
        return 0.0
    base = min(0.08, 0.02 * math.log1p(count))

    decay = 1.0
    last_used = entry.get("last_used")
    if isinstance(last_used, str) and last_used:
        try:
            dt = datetime.fromisoformat(last_used.replace("Z", "+00:00"))
            age_days = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
            decay = max(0.25, 0.5 ** (age_days / 30.0))
        except ValueError:
            decay = 1.0

    succ = entry.get("success_count", 0)
    fail = entry.get("failure_count", 0)
    if isinstance(succ, int) and isinstance(fail, int) and (succ + fail) > 0:
        quality = (succ + 1.0) / (succ + fail + 2.0)
    else:
        quality = 1.0
    return base * decay * quality


class SkillRegistry(SkillProvider):
    """Manage Skills installed in MiniCC's private library with V2 governance and 4-stage discovery."""

    def __init__(
        self,
        workspace: Path,
        *,
        skills_root: Path | None = None,
        state_path: Path | None = None,
        embedder: EmbeddingFunction | None = None,
        selector: SkillSelector | None = None,
        feature_enabled: bool = True,
    ) -> None:
        self.workspace = workspace.expanduser().resolve()
        self.skills_root = (skills_root or state_root() / "skills").expanduser().resolve()
        self.state_path = state_path or state_root() / "skills.json"
        self.embedder = embedder
        self.selector = selector
        self.feature_enabled = bool(feature_enabled)
        self._skills: tuple[Skill, ...] | None = None
        self._vectors: dict[str, tuple[str, tuple[int, int], list[float]]] = {}
        self._lexical_index: dict[str, Any] | None = None
        self._query_cache: OrderedDict[tuple, tuple[Skill, ...]] = OrderedDict()
        self._query_cache_maxsize = 128
        self._cache_hits = 0
        self._registry_epoch = 0
        self._fs_signature: tuple | None = None
        self._session_pins: dict[str, dict[str, str]] = {}
        self._workspace_stack = detect_workspace_tech_stack(self.workspace)

    @property
    def enabled(self) -> bool:
        return self.feature_enabled and bool(read_json(self.state_path, {}).get("enabled", True))

    @property
    def cache_hits(self) -> int:
        return self._cache_hits

    @property
    def registry_epoch(self) -> int:
        return self._registry_epoch

    def _bump_epoch(self) -> None:
        self._registry_epoch += 1
        self._query_cache.clear()

    def reload(self) -> None:
        self._skills = None
        self._lexical_index = None
        self._fs_signature = None
        self._bump_epoch()

    def _compute_fs_signature(self) -> tuple:
        state_sig: tuple[int, int] | None = None
        try:
            st = self.state_path.stat()
            state_sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            state_sig = None

        entries: list[tuple[str, int, int]] = []
        if self.skills_root.is_dir():
            try:
                with os.scandir(self.skills_root) as it:
                    for entry in it:
                        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                            continue
                        manifest = os.path.join(entry.path, "SKILL.md")
                        try:
                            mst = os.lstat(manifest)
                            entries.append((entry.name, mst.st_mtime_ns, mst.st_size))
                        except OSError:
                            continue
            except OSError:
                pass
        entries.sort()
        return (state_sig, tuple(entries))

    def _check_hot_reload(self) -> None:
        sig = self._compute_fs_signature()
        if self._fs_signature is None:
            self._fs_signature = sig
            return
        if sig != self._fs_signature:
            self._fs_signature = sig
            self._skills = None
            self._lexical_index = None
            self._bump_epoch()

    def _read_state(self) -> dict[str, Any]:
        raw = read_json(self.state_path, {})
        return raw if isinstance(raw, dict) else {}

    def _apply_state_overlays(self, raw_skills: tuple[Skill, ...], state: dict[str, Any]) -> list[Skill]:
        disabled = load_disabled(self.state_path)
        perms_map = state.get("permissions") if isinstance(state.get("permissions"), dict) else {}
        overrides_map = state.get("meta_overrides") if isinstance(state.get("meta_overrides"), dict) else {}
        sidecar_map = state.get("sidecar") if isinstance(state.get("sidecar"), dict) else {}
        channels_map = state.get("channels") if isinstance(state.get("channels"), dict) else {}
        usage_map = state.get("usage") if isinstance(state.get("usage"), dict) else {}

        result: list[Skill] = []
        for s in raw_skills:
            sidecar = sidecar_map.get(s.name) if isinstance(sidecar_map.get(s.name), dict) else {}
            override = overrides_map.get(s.name) if isinstance(overrides_map.get(s.name), dict) else {}
            perm = perms_map.get(s.name) if isinstance(perms_map.get(s.name), dict) else {}
            channel = channels_map.get(s.name) if isinstance(channels_map.get(s.name), dict) else {}
            usage = usage_map.get(s.name) if isinstance(usage_map.get(s.name), dict) else {}

            # Precedence: meta_override > frontmatter > sidecar
            if "tags" in override and isinstance(override["tags"], list):
                tags = tuple(str(t) for t in override["tags"] if isinstance(t, str) and t.strip())
            elif s.tags:
                tags = s.tags
            elif isinstance(sidecar.get("tags"), list):
                tags = tuple(str(t) for t in sidecar["tags"] if isinstance(t, str) and t.strip())
            else:
                tags = ()

            if "category" in override and isinstance(override["category"], str):
                category = override["category"].strip()
            elif s.category:
                category = s.category
            elif isinstance(sidecar.get("category"), str):
                category = sidecar["category"].strip()
            else:
                category = ""

            # Permissions: centralized skills.json overrides frontmatter if explicitly set
            allowed_agents = (
                tuple(str(a) for a in perm["allowed_agents"] if isinstance(a, str) and a.strip())
                if "allowed_agents" in perm and isinstance(perm["allowed_agents"], list)
                else s.allowed_agents
            )
            denied_agents = (
                tuple(str(a) for a in perm["denied_agents"] if isinstance(a, str) and a.strip())
                if "denied_agents" in perm and isinstance(perm["denied_agents"], list)
                else s.denied_agents
            )
            allowed_roles = (
                tuple(str(r) for r in perm["allowed_roles"] if isinstance(r, str) and r.strip())
                if "allowed_roles" in perm and isinstance(perm["allowed_roles"], list)
                else s.allowed_roles
            )

            # Dependencies: merge frontmatter + sidecar
            req_tools = tuple(dict.fromkeys([
                *s.requires_tools,
                *(str(t) for t in sidecar.get("requires_tools", []) if isinstance(t, str) and t.strip()),
            ]))
            req_mcp = tuple(dict.fromkeys([
                *s.requires_mcp,
                *(str(m) for m in sidecar.get("requires_mcp", []) if isinstance(m, str) and m.strip()),
            ]))
            req_stack = tuple(dict.fromkeys([
                *s.requires_tech_stack,
                *(str(st) for st in sidecar.get("requires_tech_stack", []) if isinstance(st, str) and st.strip()),
            ]))

            synthetic = tuple(str(q) for q in sidecar.get("synthetic_queries", []) if isinstance(q, str) and q.strip())
            golden = tuple(str(q) for q in usage.get("golden_queries", []) if isinstance(q, str) and q.strip())
            version = str(channel.get("stable") or s.version or "")
            scope = str(sidecar.get("scope") or s.scope or "personal")

            result.append(
                replace(
                    s,
                    enabled=self.enabled and s.id not in disabled,
                    tags=tags,
                    category=category,
                    allowed_agents=allowed_agents,
                    denied_agents=denied_agents,
                    allowed_roles=allowed_roles,
                    requires_tools=req_tools,
                    requires_mcp=req_mcp,
                    requires_tech_stack=req_stack,
                    synthetic_queries=synthetic,
                    golden_queries=golden,
                    version=version,
                    scope=scope,
                )
            )
        return result

    def all_skills(self) -> list[Skill]:
        self._check_hot_reload()
        raw = self._discover()
        return self._apply_state_overlays(raw, self._read_state())

    def list(self) -> list[Skill]:
        return [s for s in self.all_skills() if s.enabled]

    def _is_authorized(
        self,
        skill: Skill,
        *,
        agent_id: str | None = None,
        user_role: str | None = None,
        available_tools: tuple[str, ...] | list[str] | set[str] | None = None,
        available_mcp: tuple[str, ...] | list[str] | set[str] | None = None,
    ) -> bool:
        if skill.denied_agents and agent_id and agent_id in skill.denied_agents:
            return False
        if skill.allowed_agents and (not agent_id or agent_id not in skill.allowed_agents):
            return False
        if skill.allowed_roles and (not user_role or user_role not in skill.allowed_roles):
            return False
        if available_tools is not None and skill.requires_tools:
            avail = {t.casefold() for t in available_tools if isinstance(t, str)}
            if not {t.casefold() for t in skill.requires_tools}.issubset(avail):
                return False
        if available_mcp is not None and skill.requires_mcp:
            avail_m = {m.casefold() for m in available_mcp if isinstance(m, str)}
            if not {m.casefold() for m in skill.requires_mcp}.issubset(avail_m):
                return False
        if skill.requires_tech_stack and self._workspace_stack:
            if not ({st.casefold() for st in skill.requires_tech_stack} & self._workspace_stack):
                return False
        return True

    def select(
        self,
        query: str,
        *,
        agent_id: str | None = None,
        user_role: str | None = None,
        category: str | None = None,
        tags: tuple[str, ...] | list[str] | set[str] | None = None,
        available_tools: tuple[str, ...] | list[str] | set[str] | None = None,
        available_mcp: tuple[str, ...] | list[str] | set[str] | None = None,
        limit: int = 5,
        use_selector: bool = True,
    ) -> tuple[Skill, ...]:
        if not self.enabled:
            return ()
        return tuple(
            self.match(
                query,
                top_k=limit,
                agent_id=agent_id,
                user_role=user_role,
                category=category,
                tags=tags,
                available_tools=available_tools,
                available_mcp=available_mcp,
                use_selector=use_selector,
            )
        )

    def _ensure_lexical_index(self) -> dict[str, Any]:
        if self._lexical_index is None:
            active = [s for s in self.list() if s.model_invocable]
            texts = [
                f"{s.name} {' '.join(s.tags)} {s.description} {' '.join(s.synthetic_queries)} {' '.join(s.golden_queries)}"
                for s in active
            ]
            docs = [Counter(tokenize(t, drop_stopwords=True)) for t in texts]
            df, avg_len = corpus_stats(docs)

            term_postings: dict[str, set[str]] = {}
            docs_map: dict[str, Counter[str]] = {}
            name_tok_map: dict[str, set[str]] = {}
            tag_tok_map: dict[str, set[str]] = {}
            hyde_tok_map: dict[str, set[str]] = {}
            golden_tok_map: dict[str, set[str]] = {}
            text_map: dict[str, str] = {}

            for s, doc, text in zip(active, docs, texts, strict=True):
                docs_map[s.id] = doc
                text_map[s.id] = text
                name_tok_map[s.id] = set(tokenize(s.name, drop_stopwords=True))
                tag_tok_map[s.id] = set(tokenize(" ".join(s.tags), drop_stopwords=True))
                hyde_tok_map[s.id] = set(tokenize(" ".join(s.synthetic_queries), drop_stopwords=True))
                golden_tok_map[s.id] = set(tokenize(" ".join(s.golden_queries), drop_stopwords=True))
                for term in doc:
                    postings = term_postings.get(term)
                    if postings is None:
                        term_postings[term] = {s.id}
                    else:
                        postings.add(s.id)

            self._lexical_index = {
                "active": active,
                "docs_map": docs_map,
                "name_tok_map": name_tok_map,
                "tag_tok_map": tag_tok_map,
                "hyde_tok_map": hyde_tok_map,
                "golden_tok_map": golden_tok_map,
                "text_map": text_map,
                "term_postings": term_postings,
                "df": df,
                "avg_len": avg_len,
                "doc_count": len(docs),
            }
        return self._lexical_index

    def match(
        self,
        query: str,
        *,
        top_k: int = 5,
        agent_id: str | None = None,
        user_role: str | None = None,
        category: str | None = None,
        tags: tuple[str, ...] | list[str] | set[str] | None = None,
        available_tools: tuple[str, ...] | list[str] | set[str] | None = None,
        available_mcp: tuple[str, ...] | list[str] | set[str] | None = None,
        use_selector: bool = True,
    ) -> list[Skill]:
        self._check_hot_reload()
        query = query.strip()
        if not self.enabled or top_k <= 0 or not query:
            return []

        norm_cat = category.strip().casefold() if isinstance(category, str) and category.strip() else None
        norm_tags = tuple(sorted({t.strip().casefold() for t in tags if isinstance(t, str) and t.strip()})) if tags else ()
        norm_tools = _normalize_str_set(available_tools)
        norm_mcp = _normalize_str_set(available_mcp)
        task_sig = _normalize_task_signature(query)

        cache_key = (
            task_sig,
            top_k,
            agent_id or None,
            user_role or None,
            norm_cat,
            norm_tags,
            norm_tools,
            norm_mcp,
            bool(use_selector and self.selector is not None),
            self._registry_epoch,
        )
        if cache_key in self._query_cache:
            self._query_cache.move_to_end(cache_key)
            self._cache_hits += 1
            return list(self._query_cache[cache_key])

        idx = self._ensure_lexical_index()
        active: list[Skill] = idx["active"]

        # L0: Hard pre-filter (RBAC, dependencies, category, tags)
        l0_candidates = [
            s
            for s in active
            if self._is_authorized(
                s,
                agent_id=agent_id,
                user_role=user_role,
                available_tools=available_tools,
                available_mcp=available_mcp,
            )
            and (norm_cat is None or s.category.casefold() == norm_cat)
            and (not norm_tags or set(norm_tags).issubset({t.casefold() for t in s.tags}))
        ]
        if not l0_candidates:
            self._store_cache(cache_key, ())
            return []

        l0_by_id = {s.id: s for s in l0_candidates}
        query_terms = set(tokenize(query, drop_stopwords=True))
        term_postings: dict[str, set[str]] = idx["term_postings"]
        docs_map = idx["docs_map"]
        name_tok_map = idx["name_tok_map"]
        tag_tok_map = idx["tag_tok_map"]
        hyde_tok_map = idx["hyde_tok_map"]
        golden_tok_map = idx["golden_tok_map"]
        text_map = idx["text_map"]
        df = idx["df"]
        avg_len = idx["avg_len"]
        doc_count = idx["doc_count"]

        # L1 Stage A: Inverted index pruning + BM25 coarse ranking
        matched_ids: set[str] = set()
        for term in query_terms:
            if postings := term_postings.get(term):
                matched_ids.update(postings)
        matched_ids &= l0_by_id.keys()

        usage_map = self._read_state().get("usage", {})
        if not isinstance(usage_map, dict):
            usage_map = {}

        coarse_limit = max(_COARSE_TOP_M, top_k * 3)
        lexical_scored: list[tuple[float, Skill, dict[str, Any]]] = []
        for sid in matched_ids:
            skill = l0_by_id[sid]
            name_hits = len(query_terms & name_tok_map[sid])
            tag_hits = len(query_terms & tag_tok_map[sid])
            hyde_hits = len(query_terms & hyde_tok_map[sid])
            golden_hits = len(query_terms & golden_tok_map[sid])
            raw_lex = bm25_score(query_terms, docs_map[sid], df, doc_count, avg_len)
            lexical = min(
                1.0,
                (raw_lex / (raw_lex + 1.8) if raw_lex else 0.0)
                + 0.12 * name_hits
                + 0.08 * tag_hits
                + 0.10 * hyde_hits
                + 0.12 * golden_hits,
            )
            explicit = any(
                re.search(rf"(?<![\w-]){re.escape(form)}(?![\w-])", query, re.IGNORECASE)
                for form in {skill.name, skill.name.replace("-", " ")}
            )
            u_boost = 0.0 if explicit else _usage_boost(usage_map.get(skill.name))
            pre_score = 2.0 if explicit else (lexical + u_boost)
            lexical_scored.append(
                (
                    pre_score,
                    skill,
                    {
                        "lexical": lexical,
                        "raw_lex": raw_lex,
                        "name_hits": name_hits,
                        "tag_hits": tag_hits,
                        "hyde_hits": hyde_hits,
                        "golden_hits": golden_hits,
                        "explicit": explicit,
                        "u_boost": u_boost,
                    },
                )
            )

        lexical_scored.sort(key=lambda item: (-item[0], -_SCOPE_PRIORITY.get(item[1].scope, 1), item[1].name))
        coarse_entries = lexical_scored[:coarse_limit]

        # Backfill up to coarse_limit when embedder is present so small corpora without shared keywords still recall semantically
        if self.embedder is not None and len(coarse_entries) < coarse_limit:
            chosen_ids = {item[1].id for item in coarse_entries}
            for skill in l0_candidates:
                if skill.id in chosen_ids:
                    continue
                u_boost = _usage_boost(usage_map.get(skill.name))
                coarse_entries.append(
                    (
                        u_boost,
                        skill,
                        {
                            "lexical": 0.0,
                            "raw_lex": 0.0,
                            "name_hits": 0,
                            "tag_hits": 0,
                            "hyde_hits": 0,
                            "golden_hits": 0,
                            "explicit": False,
                            "u_boost": u_boost,
                        },
                    )
                )
                chosen_ids.add(skill.id)
                if len(coarse_entries) >= coarse_limit:
                    break

        # L1 Stage B: Vector semantic blending ONLY on Top-M coarse candidates
        query_vec = self._embed_query(query) if (self.embedder is not None and coarse_entries) else None
        if query_vec is not None:
            coarse_skills = [item[1] for item in coarse_entries]
            self._ensure_vectors(coarse_skills, query_vec[0], [text_map[s.id] for s in coarse_skills])

        hits: list[Skill] = []
        for _pre, skill, info in coarse_entries:
            item_vec = self._cached_vector(skill, query_vec[0]) if query_vec else None
            blended, used_sem = blend_hybrid_score(info["lexical"], query_vec[1] if query_vec else None, item_vec)
            score = 2.0 if info["explicit"] else blended
            if score >= 0.12:
                if info["u_boost"] > 0 and not info["explicit"]:
                    score += info["u_boost"]
                reasons = [
                    r
                    for cond, r in (
                        (info["explicit"], "explicit skill name"),
                        (bool(info["name_hits"]), "name match"),
                        (bool(info["tag_hits"]), "capability tag"),
                        (bool(info["hyde_hits"]), "synthetic query match"),
                        (bool(info["golden_hits"]), "golden query match"),
                        (bool(info["raw_lex"]), "BM25 description match"),
                        (used_sem and not info["explicit"], "semantic similarity"),
                        (info["u_boost"] > 0 and not info["explicit"], "usage boost"),
                    )
                    if cond
                ]
                hits.append(replace(skill, score=score, reasons=tuple(reasons)))

        hits.sort(key=lambda s: (-s.score, -_SCOPE_PRIORITY.get(s.scope, 1), s.name))

        # L2: Pluggable selector rerank with graceful fallback
        if use_selector and self.selector is not None and hits:
            stage1 = hits[: max(top_k, 10)]
            result = self._apply_selector(query, stage1, top_k)
        else:
            result = hits[:top_k]

        self._store_cache(cache_key, tuple(result))
        return result

    def _apply_selector(self, query: str, stage1: list[Skill], limit: int) -> list[Skill]:
        try:
            picked = self.selector(query, list(stage1), limit)  # type: ignore[misc]
        except Exception as error:
            logger.warning("L2 skill selector failed; falling back to L1 ranking: %s", error)
            return stage1[:limit]
        if not isinstance(picked, (list, tuple)) or not all(isinstance(x, str) for x in picked):
            logger.warning("L2 skill selector returned invalid payload; falling back to L1 ranking.")
            return stage1[:limit]
        by_name = {s.name: s for s in stage1}
        reranked: list[Skill] = []
        seen: set[str] = set()
        for name in picked:
            if name in by_name and name not in seen:
                seen.add(name)
                reranked.append(by_name[name])
            if len(reranked) >= limit:
                break
        return reranked if reranked else stage1[:limit]

    def discover_local(
        self,
        query: str = "",
        *,
        category: str | None = None,
        tags: tuple[str, ...] | list[str] | set[str] | None = None,
        agent_id: str | None = None,
        user_role: str | None = None,
        limit: int = 20,
    ) -> list[Skill]:
        self._check_hot_reload()
        if not self.enabled or limit <= 0:
            return []
        if query and query.strip():
            return self.match(
                query,
                top_k=limit,
                agent_id=agent_id,
                user_role=user_role,
                category=category,
                tags=tags,
                use_selector=False,
            )
        norm_cat = category.strip().casefold() if isinstance(category, str) and category.strip() else None
        norm_tags = tuple(sorted({t.strip().casefold() for t in tags if isinstance(t, str) and t.strip()})) if tags else ()
        filtered = [
            s
            for s in self.list()
            if self._is_authorized(s, agent_id=agent_id, user_role=user_role)
            and (norm_cat is None or s.category.casefold() == norm_cat)
            and (not norm_tags or set(norm_tags).issubset({t.casefold() for t in s.tags}))
        ]
        return filtered[:limit]

    def _store_cache(self, key: tuple, value: tuple[Skill, ...]) -> None:
        self._query_cache[key] = value
        self._query_cache.move_to_end(key)
        while len(self._query_cache) > self._query_cache_maxsize:
            self._query_cache.popitem(last=False)

    def _embed_query(self, query: str) -> tuple[str, list[float]] | None:
        if self.embedder is None:
            return None
        try:
            return self.embedder(query)
        except Exception as error:
            logger.warning("Skill query embedding failed; using BM25 ranking: %s", error)
            return None

    def _cached_vector(self, skill: Skill, model_name: str) -> list[float] | None:
        if skill.path is None:
            return None
        try:
            st = skill.path.stat()
            cached = self._vectors.get(skill.id)
            return cached[2] if cached and cached[0] == model_name and cached[1] == (st.st_mtime_ns, st.st_size) else None
        except OSError:
            return None

    def _ensure_vectors(self, skills: list[Skill], model_name: str, texts: list[str]) -> None:
        missing: list[tuple[Skill, tuple[int, int], str]] = []
        for s, t in zip(skills, texts, strict=True):
            if s.path is not None and self._cached_vector(s, model_name) is None:
                try:
                    st = s.path.stat()
                    missing.append((s, (st.st_mtime_ns, st.st_size), t))
                except OSError:
                    continue
        if not missing:
            return
        try:
            for (s, sig, _), val in zip(missing, embed_batch(self.embedder, [m[2] for m in missing]), strict=True):
                if val and val[0] == model_name and val[1]:
                    self._vectors[s.id] = (val[0], sig, val[1])
        except Exception as error:
            logger.warning("Skill metadata embedding failed; using BM25 ranking: %s", error)

    def pin_session(self, session_id: str) -> dict[str, str]:
        """Snapshot current active versions for all installed skills under session_id."""
        self._check_hot_reload()
        pins = self._session_pins.setdefault(session_id, {})
        for skill in self.all_skills():
            if skill.name not in pins and skill.version:
                pins[skill.name] = skill.version
        return dict(pins)

    def _resolve_base_dir(self, skill: Skill, session_id: str | None) -> tuple[Path, str]:
        assert skill.path is not None
        active_dir = skill.path.parent
        active_ver = skill.version
        if not session_id:
            return active_dir, active_ver

        pins = self._session_pins.setdefault(session_id, {})
        pinned = pins.get(skill.name)
        if pinned is None:
            if active_ver and (active_dir / ".versions" / active_ver / "SKILL.md").is_file():
                pins[skill.name] = active_ver
                pinned = active_ver
            else:
                return active_dir, active_ver

        snap_dir = active_dir / ".versions" / pinned
        if not snap_dir.is_symlink() and (snap_dir / "SKILL.md").is_file():
            return snap_dir, pinned
        return active_dir, active_ver

    def load(
        self,
        name: str,
        *,
        resource_path: str | None = None,
        user_initiated: bool = False,
        agent_id: str | None = None,
        user_role: str | None = None,
        available_tools: tuple[str, ...] | list[str] | set[str] | None = None,
        available_mcp: tuple[str, ...] | list[str] | set[str] | None = None,
        session_id: str | None = None,
    ) -> Skill | None:
        self._check_hot_reload()
        if not self.enabled:
            return None
        skill = next((s for s in self.all_skills() if s.name == name and s.enabled), None)
        if skill is None or skill.path is None:
            return None
        if (not user_initiated and not skill.model_invocable) or (user_initiated and not skill.user_invocable):
            return None
        if not self._is_authorized(
            skill,
            agent_id=agent_id,
            user_role=user_role,
            available_tools=available_tools,
            available_mcp=available_mcp,
        ):
            return None

        base_dir, resolved_ver = self._resolve_base_dir(skill, session_id)
        if resource_path:
            content = self._read_resource_from_dir(base_dir, resource_path)
            if content is None:
                return None
            self._record_usage(skill.name)
            return replace(skill, content=content, version=resolved_ver)
        manifest = base_dir / "SKILL.md"
        try:
            parsed = _parse_skill(manifest.read_text(encoding="utf-8-sig"), manifest)
            if parsed.name != skill.name:
                self.reload()
                return None
            self._record_usage(skill.name)
            return replace(skill, content=parsed.body, version=resolved_ver)
        except (OSError, UnicodeError, ValueError) as error:
            logger.warning("Unable to load Skill %s from %s: %s", name, manifest, error)
            return None

    def list_resources(self, name: str, *, session_id: str | None = None) -> list[str]:
        self._check_hot_reload()
        skill = next((s for s in self.all_skills() if s.name == name), None)
        if skill is None or skill.path is None:
            return []
        base_dir, _ = self._resolve_base_dir(skill, session_id)
        if not base_dir.is_dir():
            return []
        resolved_base = base_dir.resolve(strict=True)
        resources: list[str] = []

        def _walk(current: Path) -> None:
            for child in sorted(current.iterdir(), key=lambda p: p.name.casefold()):
                if child.is_symlink():
                    continue
                if child.name == ".versions":
                    continue
                if child.is_dir():
                    _walk(child)
                elif child.is_file():
                    rel = child.relative_to(resolved_base).as_posix()
                    if is_safe_resource_rel_path(rel):
                        resources.append(rel)

        _walk(resolved_base)
        return sorted(resources)

    def _record_usage(self, name: str) -> None:
        now = datetime.now(timezone.utc).isoformat()

        def apply(data: dict) -> None:
            usage = data.get("usage")
            if not isinstance(usage, dict):
                usage = {}
                data["usage"] = usage
            entry = usage.get(name) if isinstance(usage.get(name), dict) else {}
            count = entry.get("count", 0) if isinstance(entry.get("count"), int) else 0
            usage[name] = {
                **entry,
                "count": count + 1,
                "last_used": now,
            }

        update_json(self.state_path, {}, apply)
        self._fs_signature = self._compute_fs_signature()
        self._query_cache.clear()

    def record_outcome(self, name: str, *, success: bool = True, query: str | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        cleaned_query = " ".join(query.strip().split())[:240] if isinstance(query, str) and query.strip() else ""

        def apply(data: dict) -> None:
            usage = data.get("usage")
            if not isinstance(usage, dict):
                usage = {}
                data["usage"] = usage
            entry = dict(usage.get(name)) if isinstance(usage.get(name), dict) else {}
            entry["count"] = (entry.get("count", 0) if isinstance(entry.get("count"), int) else 0) + 1
            if success:
                entry["success_count"] = (entry.get("success_count", 0) if isinstance(entry.get("success_count"), int) else 0) + 1
            else:
                entry["failure_count"] = (entry.get("failure_count", 0) if isinstance(entry.get("failure_count"), int) else 0) + 1
            entry["last_used"] = now
            if success and cleaned_query:
                golden = [q for q in entry.get("golden_queries", []) if isinstance(q, str) and q.strip()]
                if cleaned_query not in golden:
                    golden.append(cleaned_query)
                entry["golden_queries"] = golden[-_MAX_GOLDEN_QUERIES:]
            usage[name] = entry

        update_json(self.state_path, {}, apply)
        self.reload()

    def set_permissions(
        self,
        name: str,
        *,
        allowed_agents: list[str] | tuple[str, ...] | None = None,
        denied_agents: list[str] | tuple[str, ...] | None = None,
        allowed_roles: list[str] | tuple[str, ...] | None = None,
    ) -> bool:
        self._check_hot_reload()
        if not any(s.name == name for s in self._discover()):
            return False

        def apply(data: dict) -> None:
            perms = data.get("permissions")
            if not isinstance(perms, dict):
                perms = {}
                data["permissions"] = perms
            entry = dict(perms.get(name)) if isinstance(perms.get(name), dict) else {}
            if allowed_agents is not None:
                entry["allowed_agents"] = [str(a).strip() for a in allowed_agents if str(a).strip()]
            if denied_agents is not None:
                entry["denied_agents"] = [str(a).strip() for a in denied_agents if str(a).strip()]
            if allowed_roles is not None:
                entry["allowed_roles"] = [str(r).strip() for r in allowed_roles if str(r).strip()]
            perms[name] = entry
            _append_audit(data, "set_permissions", name, entry)

        update_json(self.state_path, {}, apply)
        self.reload()
        return True

    def set_meta_override(
        self,
        name: str,
        *,
        tags: list[str] | tuple[str, ...] | None = None,
        category: str | None = None,
    ) -> bool:
        self._check_hot_reload()
        if not any(s.name == name for s in self._discover()):
            return False

        def apply(data: dict) -> None:
            overrides = data.get("meta_overrides")
            if not isinstance(overrides, dict):
                overrides = {}
                data["meta_overrides"] = overrides
            entry = dict(overrides.get(name)) if isinstance(overrides.get(name), dict) else {}
            if tags is not None:
                entry["tags"] = [str(t).strip()[:64] for t in tags if str(t).strip()]
            if category is not None:
                entry["category"] = str(category).strip()[:64]
            overrides[name] = entry
            _append_audit(data, "set_meta_override", name, entry)

        update_json(self.state_path, {}, apply)
        self.reload()
        return True

    def enable(self, name: str) -> bool:
        return self._set_skill_enabled(name, True)

    def disable(self, name: str) -> bool:
        return self._set_skill_enabled(name, False)

    def _set_skill_enabled(self, name: str, enabled: bool) -> bool:
        self._check_hot_reload()
        skill = next((s for s in self._discover() if s.name == name), None)
        if skill is None:
            return False

        def apply(data: dict) -> None:
            disabled = {item for item in data.get("disabled", []) if isinstance(item, str)}
            disabled.discard(skill.id) if enabled else disabled.add(skill.id)
            data["disabled"] = sorted(disabled)
            _append_audit(data, "enable" if enabled else "disable", name)

        update_json(self.state_path, {}, apply)
        self.reload()
        return True

    def set_enabled(self, enabled: bool) -> bool:
        if enabled and not self.feature_enabled:
            return False
        update_json(self.state_path, {}, lambda d: d.update(enabled=bool(enabled)))
        self.reload()
        return True

    def install_package(
        self,
        source_id: str,
        files: dict[str, str],
        *,
        allow_upgrade: bool = True,
        version: str | None = None,
        scope: str = "personal",
        source_kind: str = "local",
        enricher: SkillEnricher | None = None,
    ) -> Skill:
        if not self.enabled:
            raise RuntimeError("Skills are disabled.")
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 256 or any(ord(c) < 32 for c in source_id):
            raise ValueError("Skill source ID is invalid.")
        if not isinstance(files, dict) or not 1 <= len(files) <= PACKAGE_MAX_FILES:
            raise ValueError("Skill package must contain between 1 and 128 files.")

        package: dict[str, str] = {}
        total_bytes = 0
        for file_path, contents in files.items():
            if not isinstance(file_path, str) or not isinstance(contents, str):
                raise ValueError("Skill package files must be UTF-8 text.")
            normalized = validate_rel_path(file_path, "Skill package")
            size = len(contents.encode("utf-8"))
            if size > RESOURCE_LIMIT or (total_bytes := total_bytes + size) > PACKAGE_MAX_BYTES:
                raise ValueError("Skill package exceeds size limit.")
            if normalized in package:
                raise ValueError("Skill package contains duplicate paths.")
            package[normalized] = contents

        if "SKILL.md" not in package:
            raise ValueError("Skill package is missing SKILL.md.")
        parsed = _parse_skill(package["SKILL.md"], Path("SKILL.md"))
        name = parsed.name
        if not _NAME.fullmatch(name):
            raise ValueError("Skill name must be a lowercase slug.")

        self.skills_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = self.skills_root / name
        already_exists = any(s.name == name for s in self._discover()) or destination.exists()
        if already_exists and not allow_upgrade:
            raise FileExistsError(f'Skill "{name}" is already installed.')

        target_version = resolve_install_version(
            destination,
            explicit_version=version,
            frontmatter_version=parsed.version or None,
        )
        source_prefix = "skillmd.com" if source_kind == "catalog" else source_kind
        source_label = source_id.strip() if source_id.strip().startswith(("github:", "local/", "skillmd.com/")) else f"{source_prefix}/{source_id.strip()}"

        meta = write_version_snapshot(
            destination,
            target_version,
            package,
            source_label=source_label,
            scope=scope,
        )
        activate_files(destination, package, source_label=source_label)

        sidecar = extract_sidecar_metadata(
            name,
            parsed.description,
            parsed.body,
            sorted(package.keys()),
            enricher=enricher,
        )
        sidecar["scope"] = scope

        def apply(data: dict) -> None:
            sc = data.get("sidecar")
            if not isinstance(sc, dict):
                sc = {}
                data["sidecar"] = sc
            sc[name] = sidecar

            channels = data.get("channels")
            if not isinstance(channels, dict):
                channels = {}
                data["channels"] = channels
            prev_ch = channels.get(name) if isinstance(channels.get(name), dict) else {}
            old_stable = prev_ch.get("stable")
            new_ch = {"stable": target_version}
            if isinstance(old_stable, str) and old_stable and old_stable != target_version:
                new_ch["previous"] = old_stable
            elif isinstance(prev_ch.get("previous"), str) and prev_ch["previous"] != target_version:
                new_ch["previous"] = prev_ch["previous"]
            channels[name] = new_ch

            _append_audit(
                data,
                "upgrade" if already_exists else "install",
                name,
                {"version": target_version, "sha256": meta["sha256"], "source": source_label, "scope": scope},
            )

        update_json(self.state_path, {}, apply)
        self.reload()
        installed = next((s for s in self.all_skills() if s.name == name), None)
        if installed is None:
            raise RuntimeError("Skill was installed but could not be registered.")
        return installed

    def import_local(
        self,
        path: Path | str,
        *,
        scope: str = "personal",
        allow_upgrade: bool = True,
        enricher: SkillEnricher | None = None,
    ) -> Skill:
        source_dir = Path(path).expanduser()
        files = collect_local_package_files(source_dir)
        return self.install_package(
            f"local/{source_dir.name}",
            files,
            allow_upgrade=allow_upgrade,
            scope=scope,
            source_kind="local",
            enricher=enricher,
        )

    def list_versions(self, name: str) -> list[dict[str, Any]]:
        self._check_hot_reload()
        skill_dir = self.skills_root / name
        if not skill_dir.is_dir():
            return []
        channels = self._read_state().get("channels", {})
        stable = channels.get(name, {}).get("stable") if isinstance(channels, dict) and isinstance(channels.get(name), dict) else None
        return list_versions_on_disk(skill_dir, stable_version=stable)

    def rollback(self, name: str, target_version: str | None = None) -> dict[str, Any]:
        self._check_hot_reload()
        skill_dir = self.skills_root / name
        if not skill_dir.is_dir():
            raise ValueError(f"Skill '{name}' is not installed.")
        state = self._read_state()
        channels = state.get("channels") if isinstance(state.get("channels"), dict) else {}
        ch_entry = channels.get(name) if isinstance(channels.get(name), dict) else {}
        current_stable = ch_entry.get("stable") if isinstance(ch_entry.get("stable"), str) else None
        versions = list_versions_on_disk(skill_dir, stable_version=current_stable)
        ver_names = [v["version"] for v in versions]
        if not ver_names:
            raise ValueError(f"Skill '{name}' has no version snapshots to roll back to.")

        if target_version is None:
            prev = ch_entry.get("previous")
            if isinstance(prev, str) and prev in ver_names and prev != current_stable:
                chosen = prev
            elif current_stable in ver_names:
                idx = ver_names.index(current_stable)
                if idx <= 0:
                    raise ValueError(f"Skill '{name}' has no previous version before '{current_stable}'.")
                chosen = ver_names[idx - 1]
            elif len(ver_names) >= 2:
                chosen = ver_names[-2]
            else:
                raise ValueError(f"Skill '{name}' has no previous version to roll back to.")
        else:
            if target_version not in ver_names:
                raise ValueError(f"Target version '{target_version}' not found for skill '{name}'.")
            chosen = target_version

        snap_files, snap_meta = read_snapshot_files(skill_dir, chosen)
        source_label = str(snap_meta.get("source") or f"local/{name}")
        activate_files(skill_dir, snap_files, source_label=source_label)

        def apply(data: dict) -> None:
            chs = data.get("channels")
            if not isinstance(chs, dict):
                chs = {}
                data["channels"] = chs
            chs[name] = {
                "stable": chosen,
                **({"previous": current_stable} if current_stable and current_stable != chosen else {}),
            }
            _append_audit(
                data,
                "rollback",
                name,
                {"from_version": current_stable, "to_version": chosen},
            )

        update_json(self.state_path, {}, apply)
        self.reload()
        return {"skill": name, "previous_version": current_stable, "active_version": chosen}

    def export_lock(self, lock_path: Path | str | None = None) -> dict[str, Any]:
        self._check_hot_reload()
        target = Path(lock_path) if lock_path is not None else (self.state_path.parent / "skills.lock.json")
        locked_skills: dict[str, dict[str, str]] = {}
        for skill in self.all_skills():
            if skill.path is None:
                continue
            skill_dir = skill.path.parent
            locked_skills[skill.name] = {
                "version": skill.version or "0.1.0",
                "sha256": compute_dir_sha256(skill_dir),
                "source": skill.source,
                "scope": skill.scope,
            }
        payload = {
            "schema_version": 1,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "skills": locked_skills,
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return payload

    def verify_lock(self, lock_path: Path | str | None = None) -> dict[str, Any]:
        self._check_hot_reload()
        target = Path(lock_path) if lock_path is not None else (self.state_path.parent / "skills.lock.json")
        if not target.is_file():
            return {"passed": False, "checked": 0, "mismatches": [{"reason": "lock_file_missing", "path": str(target)}]}
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            return {"passed": False, "checked": 0, "mismatches": [{"reason": "invalid_lock_json", "error": str(error)}]}

        expected_map = payload.get("skills") if isinstance(payload, dict) and isinstance(payload.get("skills"), dict) else {}
        installed_by_name = {s.name: s for s in self.all_skills()}
        mismatches: list[dict[str, Any]] = []
        for name, expected in expected_map.items():
            if not isinstance(expected, dict):
                continue
            skill = installed_by_name.get(name)
            if skill is None or skill.path is None:
                mismatches.append({"skill": name, "reason": "missing"})
                continue
            actual_sha = compute_dir_sha256(skill.path.parent)
            expected_sha = str(expected.get("sha256") or "")
            if expected_sha and actual_sha != expected_sha:
                mismatches.append(
                    {"skill": name, "reason": "sha256_mismatch", "expected": expected_sha, "actual": actual_sha}
                )
            expected_ver = str(expected.get("version") or "")
            actual_ver = skill.version or "0.1.0"
            if expected_ver and actual_ver != expected_ver:
                mismatches.append(
                    {"skill": name, "reason": "version_mismatch", "expected": expected_ver, "actual": actual_ver}
                )
        return {"passed": len(mismatches) == 0, "checked": len(expected_map), "mismatches": mismatches}

    def check_trigger_conflicts(self, name: str, candidate_description: str) -> dict[str, Any]:
        """Detect trigger hijacking against sibling skills and regression on golden queries."""
        self._check_hot_reload()
        skills = self.all_skills()
        cand_tokens = set(tokenize(candidate_description, drop_stopwords=True))
        conflicts: list[dict[str, Any]] = []
        regressed_queries: list[str] = []

        target_skill = next((s for s in skills if s.name == name), None)
        for other in skills:
            if other.name == name:
                continue
            other_tokens = set(tokenize(f"{other.name} {other.description} {' '.join(other.tags)}", drop_stopwords=True))
            if not cand_tokens or not other_tokens:
                continue
            overlap = cand_tokens & other_tokens
            jaccard = len(overlap) / max(1, len(cand_tokens | other_tokens))
            containment = len(overlap) / max(1, min(len(cand_tokens), len(other_tokens)))
            if jaccard >= 0.35 or containment >= 0.6:
                conflicts.append(
                    {
                        "other_skill": other.name,
                        "jaccard": round(jaccard, 3),
                        "containment": round(containment, 3),
                        "shared_terms": sorted(overlap)[:10],
                    }
                )

        if target_skill is not None and target_skill.golden_queries:
            orig_tokens = set(tokenize(f"{target_skill.name} {target_skill.description} {' '.join(target_skill.tags)}", drop_stopwords=True))
            for gq in target_skill.golden_queries:
                q_tokens = set(tokenize(gq, drop_stopwords=True))
                if not q_tokens:
                    continue
                orig_hit = len(q_tokens & orig_tokens) / len(q_tokens)
                cand_hit = len(q_tokens & cand_tokens) / len(q_tokens)
                if orig_hit > 0 and cand_hit < min(0.25, orig_hit * 0.5):
                    regressed_queries.append(gq)

        return {
            "skill": name,
            "has_conflict": bool(conflicts or regressed_queries),
            "conflicts": conflicts,
            "regressed_queries": regressed_queries,
        }

    def _discover(self) -> tuple[Skill, ...]:
        if self._skills is not None:
            return self._skills
        if not self.skills_root.is_dir():
            self._skills = ()
            return ()
        by_name: dict[str, Skill] = {}
        try:
            children = sorted(self.skills_root.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            return ()
        for child in children:
            manifest = child / "SKILL.md"
            if child.is_symlink() or not child.is_dir() or manifest.is_symlink() or not manifest.is_file():
                continue
            if (skill := _load_metadata(manifest)) is not None:
                by_name.setdefault(skill.name, skill)
        self._skills = tuple(by_name[k] for k in sorted(by_name))
        return self._skills

    @staticmethod
    def _read_resource(skill: Skill, relative_path: str) -> str | None:
        if skill.path is None:
            return None
        return SkillRegistry._read_resource_from_dir(skill.path.parent, relative_path)

    @staticmethod
    def _read_resource_from_dir(base_dir: Path, relative_path: str) -> str | None:
        if not isinstance(relative_path, str) or not relative_path.strip():
            return None
        normalized = validate_rel_path(relative_path, "Skill resource")
        root = base_dir.resolve(strict=True)
        raw_target = root / normalized
        if raw_target.is_symlink():
            raise ValueError("Skill resource cannot be a symlink.")
        target = raw_target.resolve(strict=True)
        try:
            target.relative_to(root)
        except ValueError as error:
            raise ValueError("Skill resource path must stay inside its package.") from error
        if not target.is_file() or target.stat().st_size > RESOURCE_LIMIT:
            raise ValueError("Skill resource must be a text file no larger than 1 MB.")
        try:
            return target.read_text(encoding="utf-8")[:16_000]
        except UnicodeError as error:
            raise ValueError("Skill resource is not UTF-8 text.") from error


def _load_metadata(path: Path) -> Skill | None:
    try:
        parsed = _parse_skill(path.read_text(encoding="utf-8-sig"), path)
    except (OSError, UnicodeError, ValueError) as error:
        logger.warning("Skipping invalid Skill manifest %s: %s", path, error)
        return None
    if not _NAME.fullmatch(parsed.name) or len(parsed.name) > 64:
        return None
    source = "minicc"
    try:
        if raw_src := (path.parent / ".minicc-source").read_text(encoding="utf-8").strip():
            source = raw_src[:256]
    except OSError:
        pass
    return Skill(
        parsed.name,
        parsed.name,
        None,
        source,
        parsed.description,
        parsed.tags,
        path.resolve(),
        True,
        parsed.model_invocable,
        parsed.user_invocable,
        category=parsed.category,
        allowed_agents=parsed.allowed_agents,
        version=parsed.version,
        scope=parsed.scope,
        allowed_roles=parsed.allowed_roles,
        denied_agents=parsed.denied_agents,
        requires_tools=parsed.requires_tools,
        requires_mcp=parsed.requires_mcp,
        requires_tech_stack=parsed.requires_tech_stack,
    )


class _NoAliasSafeLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.events.AliasEvent):
            raise yaml.YAMLError("YAML aliases are not allowed in Skill frontmatter")
        return super().compose_node(parent, index)


def _scalar_str(val: object) -> str:
    if val is None:
        return ""
    if isinstance(val, (str, int, float, bool)):
        return str(val).strip()
    raise ValueError("frontmatter scalar field cannot be a nested container")


def _as_bool(val: object, default: bool) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    s = _scalar_str(val).casefold()
    if s in {"true", "yes", "on", "1"}:
        return True
    if s in {"false", "no", "off", "0"}:
        return False
    raise ValueError(f"invalid boolean frontmatter value: {val}")


def _parse_str_list(raw: object, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, list):
        return tuple(dict.fromkeys(_scalar_str(item)[:64] for item in raw[:32] if _scalar_str(item)))
    if isinstance(raw, str):
        return tuple(dict.fromkeys(t.strip(" '\"")[:64] for t in raw.strip("[]").split(",")[:32] if t.strip(" '\"")))
    raise ValueError(f"frontmatter {field_name} must be a list or comma-separated string")


def _get_field(meta: dict, *keys: str) -> object:
    for key in keys:
        if key in meta and meta[key] is not None:
            return meta[key]
    return None


def _parse_skill(raw: str, path: Path) -> _ParsedSkill:
    lines = raw.splitlines()
    meta: dict = {}
    body_start = 0
    if lines and lines[0].rstrip() == "---":
        try:
            end = next(i for i in range(1, len(lines)) if lines[i].rstrip() in {"---", "..."})
        except StopIteration as error:
            raise ValueError("unterminated frontmatter") from error
        body_start = end + 1
        try:
            loaded = yaml.load("\n".join(lines[1:end]), Loader=_NoAliasSafeLoader) or {}
        except yaml.YAMLError as error:
            raise ValueError(f"invalid YAML frontmatter: {error}") from error
        if not isinstance(loaded, dict):
            raise ValueError("frontmatter must be a mapping")
        meta = loaded

    body = "\n".join(lines[body_start:]).strip()
    name = _scalar_str(meta.get("name")) or (path.stem if path.name.casefold() != "skill.md" else path.parent.name)
    desc = _scalar_str(meta.get("description"))
    if when := _scalar_str(_get_field(meta, "when_to_use", "whenToUse")):
        desc = f"{desc} {when}".strip()
    if not desc:
        desc = next((line.strip("# ") for line in body.splitlines() if line.strip()), "")[:1024]
    if not desc:
        raise ValueError("frontmatter needs a description or a non-empty instruction body")

    raw_tags = meta.get("tags") or (meta.get("metadata").get("tags") if isinstance(meta.get("metadata"), dict) else None)
    tags = _parse_str_list(raw_tags, "tags")
    category = _scalar_str(meta.get("category"))[:64]
    allowed_agents = _parse_str_list(_get_field(meta, "allowed-agents", "allowed_agents"), "allowed-agents")
    denied_agents = _parse_str_list(_get_field(meta, "denied-agents", "denied_agents"), "denied-agents")
    allowed_roles = _parse_str_list(_get_field(meta, "allowed-roles", "allowed_roles"), "allowed-roles")
    requires_tools = _parse_str_list(_get_field(meta, "requires-tools", "requires_tools"), "requires-tools")
    requires_mcp = _parse_str_list(_get_field(meta, "requires-mcp", "requires_mcp"), "requires-mcp")
    requires_tech_stack = _parse_str_list(_get_field(meta, "requires-tech-stack", "requires_tech_stack"), "requires-tech-stack")
    version = _scalar_str(meta.get("version"))[:32]
    scope = _scalar_str(meta.get("scope"))[:32] or "personal"

    return _ParsedSkill(
        name=name,
        description=desc[:1024],
        body=body,
        tags=tags,
        model_invocable=not _as_bool(meta.get("disable-model-invocation"), False),
        user_invocable=_as_bool(meta.get("user-invocable"), True),
        category=category,
        allowed_agents=allowed_agents,
        denied_agents=denied_agents,
        allowed_roles=allowed_roles,
        requires_tools=requires_tools,
        requires_mcp=requires_mcp,
        requires_tech_stack=requires_tech_stack,
        version=version,
        scope=scope,
    )
