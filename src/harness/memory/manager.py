"""Scope routing, hybrid ranking, and lifecycle orchestration shared by tools and Context."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
import logging
from pathlib import Path

from src.harness.memory.store import MEMORY_CATEGORIES, Memory, MemoryStore, arbitrate_conflict
from src.harness.retrieval.lexical import (
    blend_hybrid_score,
    bm25_score,
    corpus_stats,
    embed_batch,
    normalize_whitespace,
    tokenize,
)

EmbeddingFunction = Callable[[str], tuple[str, list[float]] | None]
PROJECT_ONLY_CATEGORIES = {"project_fact", "decision", "procedure", "reference"}
GLOBAL_CATEGORIES = {"user_preference", "user_correction"}


@dataclass(frozen=True)
class MemoryHit:
    memory: Memory
    score: float
    reasons: tuple[str, ...]


def rank_memories(
    memories: list[Memory], query: str, *, query_embedding: tuple[str, list[float]] | None = None,
    limit: int = 5, threshold: float = 0.12,
) -> list[MemoryHit]:
    query_terms = set(tokenize(query))
    if not memories or (not query_terms and query_embedding is None):
        return []
    documents = [Counter(tokenize(" ".join((m.content, m.category, *m.keywords, *m.entities)))) for m in memories]
    df, avg_len = corpus_stats(documents)
    model_name, query_vec = query_embedding if query_embedding else (None, None)
    norm_q = normalize_whitespace(query)
    hits: list[MemoryHit] = []
    for item, terms in zip(memories, documents, strict=True):
        raw_lex = bm25_score(query_terms, terms, df, len(memories), avg_len)
        lexical = raw_lex / (raw_lex + 1.8) if raw_lex else 0.0
        reasons = ["keyword overlap"] if raw_lex else []
        if norm_q and norm_q in normalize_whitespace(item.content):
            reasons.append("exact phrase")
            lexical = min(1.0, lexical + 0.15)
        item_vec = item.embedding if item.embedding and item.embedding_model == model_name else None
        score, used_sem = blend_hybrid_score(lexical, query_vec, item_vec)
        if used_sem:
            reasons.append("semantic similarity")
        if item.status == "conflict":
            reasons.append("unresolved conflict group")
        if item.scope == "project":
            score = min(1.0, score + 0.015)
        if score >= threshold:
            hits.append(MemoryHit(item, score, tuple(reasons)))
    hits.sort(key=lambda h: (h.score, h.memory.effective_at or h.memory.created_at), reverse=True)
    selected = hits[:limit]
    selected_ids = {h.memory.id for h in selected}
    if groups := {h.memory.conflict_group for h in selected if h.memory.conflict_group}:
        by_id = {h.memory.id: h for h in hits}
        for m in memories:
            if m.conflict_group in groups and m.id not in selected_ids:
                selected.append(by_id.get(m.id) or MemoryHit(m, 0.0, ("unresolved conflict peer",)))
                selected_ids.add(m.id)
        hit_by_id = {h.memory.id: h for h in selected}
        ordered: list[MemoryHit] = []
        emitted_groups: set[str] = set()
        for h in selected:
            grp = h.memory.conflict_group
            if not grp:
                ordered.append(h)
            elif grp not in emitted_groups:
                emitted_groups.add(grp)
                peers = [x.memory for x in selected if x.memory.conflict_group == grp]
                ordered.extend(hit_by_id[m.id] for m in arbitrate_conflict(peers))
        selected = ordered
    return selected


class MemoryManager:
    def __init__(self, root: Path, project_id: str, embedder: EmbeddingFunction | None = None):
        self.root, self.project_id, self.embedder = root, project_id, embedder
        self.stores = {
            "global": MemoryStore(root / "memories.json", "global"),
            "project": MemoryStore(root / "projects" / project_id / "memories.json", "project"),
        }

    def _store(self, scope: str) -> MemoryStore:
        if scope not in self.stores:
            raise ValueError("记忆范围必须是 global 或 project。")
        return self.stores[scope]

    def remember(self, arguments: dict, source_ref: str | None) -> tuple[Memory, str]:
        category, scope = arguments["category"], arguments["scope"]
        if category not in MEMORY_CATEGORIES:
            raise ValueError(f"不支持的记忆类别：{category}")
        store = self._store(scope)
        if category in PROJECT_ONLY_CATEGORIES and scope != "project":
            raise ValueError(f"{category} 记忆必须保存在 project 范围。")
        if scope == "global" and category not in GLOBAL_CATEGORIES:
            raise ValueError("global 范围只允许跨项目适用的用户偏好或纠正。")
        embedded = self._embed(arguments["content"])
        vec, model = (embedded[1], embedded[0]) if embedded else (None, None)
        return store.remember(
            arguments["content"], category=category, source_type=arguments["source_type"], source_ref=source_ref,
            relation=arguments.get("relation", "new"), related_ids=arguments.get("related_ids", []),
            effective_at=arguments.get("effective_at"), embedding=vec, embedding_model=model,
        )

    def search(
        self, query: str, *, scope: str = "current", include_history: bool = False, limit: int = 5, threshold: float = 0.12,
    ) -> list[MemoryHit]:
        if scope not in {"current", "global", "project"} or not 1 <= limit <= 10:
            raise ValueError("搜索范围或条数无效。")
        names = ("global", "project") if scope == "current" else (scope,)
        memories = [m for name in names for m in self.stores[name].list(include_history=include_history)]
        self._ensure_embeddings(names, memories)
        return rank_memories(memories, query, query_embedding=self._embed(query), limit=limit, threshold=threshold)

    def list(self, scope: str, *, include_history: bool = False) -> list[Memory]:
        return self._store(scope).list(include_history=include_history)

    def conflicts(self, scope: str) -> list[Memory]:
        return self._store(scope).conflicts()

    def update(self, scope: str, memory_id: str, content: str) -> Memory:
        embedded = self._embed(content)
        vec, model = (embedded[1], embedded[0]) if embedded else (None, None)
        return self._store(scope).update(memory_id, content, embedding=vec, embedding_model=model)

    def delete(self, scope: str, memory_id: str) -> None:
        self._store(scope).delete(memory_id)

    def forget(self, memory_id: str, *, scope: str | None = None) -> tuple[str, str]:
        names = (scope,) if scope is not None else ("project", "global")
        for name in names:
            store = self._store(name)
            try:
                item = store.get(memory_id)
            except KeyError:
                continue
            store.delete(item.id)
            return name, item.id
        raise KeyError("没有找到这条记忆。")

    def resolve(self, scope: str, memory_id: str) -> Memory:
        return self._store(scope).resolve(memory_id)

    def history(self, scope: str, memory_id: str) -> Memory:
        return self._store(scope).history(memory_id)

    def _embed(self, text: str) -> tuple[str, list[float]] | None:
        if self.embedder is None:
            return None
        try:
            res = self.embedder(text)
            return res if res and 0 < len(res[1]) <= 8192 else None
        except Exception:
            logging.getLogger(__name__).warning("Memory embedding failed; falling back to keyword retrieval.")
            return None

    def _ensure_embeddings(self, names: tuple[str, ...], memories: list[Memory]) -> None:
        if self.embedder is None:
            return
        expected = getattr(self.embedder, "model_name", None)
        missing = [m for m in memories if not m.embedding or (expected and m.embedding_model != expected)]
        if not missing:
            return
        try:
            scoped: dict[str, dict[str, tuple[list[float], str]]] = {n: {} for n in names}
            for m, val in zip(missing, embed_batch(self.embedder, [m.content for m in missing]), strict=True):
                if val and 0 < len(val[1]) <= 8192:
                    m.embedding_model, m.embedding = val
                    scoped[m.scope][m.id] = (val[1], val[0])
            for name, updates in scoped.items():
                self.stores[name].set_embeddings(updates)
        except Exception:
            logging.getLogger(__name__).warning("Memory embedding failed; falling back to keyword retrieval.")
