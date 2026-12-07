"""Skill discovery, hybrid matching, state, and deferred loading for portable Skills."""

from __future__ import annotations

from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import logging
import math
from pathlib import Path
import re
import shutil
import tempfile
from typing import Protocol

import yaml

from src.adapters.storage.json_file import load_disabled, read_json, state_root, update_json
from src.harness.retrieval.lexical import blend_hybrid_score, bm25_score, corpus_stats, embed_batch, tokenize

logger = logging.getLogger(__name__)
EmbeddingFunction = Callable[[str], tuple[str, list[float]] | None]
_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$")
_BLOCKED_PARTS = {".aws", ".git", ".ssh", "credentials", "secrets", "tokens.json", "token.json", ".env"}
_BLOCKED_SUFFIXES = {".pem", ".key", ".p12", ".pfx"}
_RESOURCE_LIMIT = 1_048_576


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

    @property
    def body(self) -> str | None:
        return self.content


class SkillProvider(Protocol):
    def select(self, query: str, *, agent_id: str, limit: int = 5) -> tuple[Skill, ...]: ...


def _validate_rel_path(raw_path: str, label: str = "Skill path") -> str:
    normalized = raw_path.replace("\\", "/")
    parts = normalized.split("/")
    if normalized.startswith("/") or "\\" in raw_path or any(p in {"", ".", ".."} for p in parts):
        raise ValueError(f"{label} must stay inside its package.")
    if any(p.casefold() in _BLOCKED_PARTS or p.casefold().startswith(".env") for p in parts):
        raise ValueError(f"{label} contains a protected path.")
    if Path(normalized).suffix.casefold() in _BLOCKED_SUFFIXES or normalized == ".minicc-source":
        raise ValueError(f"{label} contains a protected file.")
    return normalized


class SkillRegistry(SkillProvider):
    """Manage Skills installed in MiniCC's own directory."""

    def __init__(
        self,
        workspace: Path,
        *,
        skills_root: Path | None = None,
        state_path: Path | None = None,
        embedder: EmbeddingFunction | None = None,
        feature_enabled: bool = True,
    ) -> None:
        self.workspace = workspace.expanduser().resolve()
        self.skills_root = (skills_root or state_root() / "skills").expanduser().resolve()
        self.state_path = state_path or state_root() / "skills.json"
        self.embedder = embedder
        self.feature_enabled = bool(feature_enabled)
        self._skills: tuple[Skill, ...] | None = None
        self._vectors: dict[str, tuple[str, tuple[int, int], list[float]]] = {}
        self._lexical_index: tuple | None = None
        self._query_cache: OrderedDict[tuple, tuple[Skill, ...]] = OrderedDict()
        self._query_cache_maxsize = 64
        self._cache_hits = 0

    @property
    def enabled(self) -> bool:
        return self.feature_enabled and bool(read_json(self.state_path, {}).get("enabled", True))

    @property
    def cache_hits(self) -> int:
        return self._cache_hits

    def reload(self) -> None:
        self._skills = None
        self._lexical_index = None
        self._query_cache.clear()

    def all_skills(self) -> list[Skill]:
        disabled = load_disabled(self.state_path)
        return [replace(s, enabled=self.enabled and s.id not in disabled) for s in self._discover()]

    def list(self) -> list[Skill]:
        return [s for s in self.all_skills() if s.enabled]

    def select(
        self,
        query: str,
        *,
        agent_id: str | None = None,
        category: str | None = None,
        tags: tuple[str, ...] | list[str] | set[str] | None = None,
        limit: int = 5,
    ) -> tuple[Skill, ...]:
        return tuple(self.match(query, top_k=limit, agent_id=agent_id, category=category, tags=tags)) if self.enabled else ()

    def _ensure_lexical_index(self) -> tuple:
        if self._lexical_index is None:
            active = [s for s in self.list() if s.model_invocable]
            texts = [f"{s.name} {' '.join(s.tags)} {s.description}" for s in active]
            docs = [Counter(tokenize(t, drop_stopwords=True)) for t in texts]
            df, avg_len = corpus_stats(docs)
            self._lexical_index = (
                active,
                {s.id: d for s, d in zip(active, docs, strict=True)},
                {s.id: set(tokenize(s.name, drop_stopwords=True)) for s in active},
                {s.id: set(tokenize(" ".join(s.tags), drop_stopwords=True)) for s in active},
                {s.id: t for s, t in zip(active, texts, strict=True)},
                df,
                avg_len,
                len(docs),
            )
        return self._lexical_index

    def match(
        self,
        query: str,
        *,
        top_k: int = 5,
        agent_id: str | None = None,
        category: str | None = None,
        tags: tuple[str, ...] | list[str] | set[str] | None = None,
    ) -> list[Skill]:
        query = query.strip()
        if not self.enabled or top_k <= 0 or not query:
            return []
        norm_cat = category.strip().casefold() if isinstance(category, str) and category.strip() else None
        norm_tags = tuple(sorted({t.strip().casefold() for t in tags if isinstance(t, str) and t.strip()})) if tags else ()
        cache_key = (query, top_k, agent_id or None, norm_cat, norm_tags)
        if cache_key in self._query_cache:
            self._query_cache.move_to_end(cache_key)
            self._cache_hits += 1
            return list(self._query_cache[cache_key])

        active, docs_map, name_tok_map, tag_tok_map, text_map, df, avg_len, doc_count = self._ensure_lexical_index()
        candidates = [
            s for s in active
            if (not agent_id or not s.allowed_agents or agent_id in s.allowed_agents)
            and (norm_cat is None or s.category.casefold() == norm_cat)
            and (not norm_tags or set(norm_tags).issubset({t.casefold() for t in s.tags}))
        ]
        if not candidates:
            self._store_cache(cache_key, ())
            return []

        query_terms = set(tokenize(query, drop_stopwords=True))
        query_vec = self._embed_query(query)
        if query_vec is not None:
            self._ensure_vectors(candidates, query_vec[0], [text_map[s.id] for s in candidates])
        usage_map = read_json(self.state_path, {}).get("usage", {})
        if not isinstance(usage_map, dict):
            usage_map = {}

        hits: list[Skill] = []
        for skill in candidates:
            name_hits = len(query_terms & name_tok_map[skill.id])
            tag_hits = len(query_terms & tag_tok_map[skill.id])
            raw_lex = bm25_score(query_terms, docs_map[skill.id], df, doc_count, avg_len)
            lexical = min(1.0, (raw_lex / (raw_lex + 1.8) if raw_lex else 0.0) + 0.12 * name_hits + 0.08 * tag_hits)
            explicit = any(
                re.search(rf"(?<![\w-]){re.escape(form)}(?![\w-])", query, re.IGNORECASE)
                for form in {skill.name, skill.name.replace("-", " ")}
            )
            item_vec = self._cached_vector(skill, query_vec[0]) if query_vec else None
            blended, used_sem = blend_hybrid_score(lexical, query_vec[1] if query_vec else None, item_vec)
            score = 2.0 if explicit else blended
            if score >= 0.12:
                usage_entry = usage_map.get(skill.name)
                count = usage_entry.get("count", 0) if isinstance(usage_entry, dict) and isinstance(usage_entry.get("count"), int) else 0
                if count > 0 and not explicit:
                    score += min(0.08, 0.02 * math.log1p(count))
                reasons = [
                    r for c, r in (
                        (explicit, "explicit skill name"), (bool(name_hits), "name match"),
                        (bool(tag_hits), "capability tag"), (bool(raw_lex), "BM25 description match"),
                        (used_sem and not explicit, "semantic similarity"),
                        (count > 0 and not explicit, "usage boost"),
                    ) if c
                ]
                hits.append(replace(skill, score=score, reasons=tuple(reasons)))
        hits.sort(key=lambda s: (-s.score, s.name))
        result = hits[:top_k]
        self._store_cache(cache_key, tuple(result))
        return result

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

    def load(self, name: str, *, resource_path: str | None = None, user_initiated: bool = False) -> Skill | None:
        if not self.enabled:
            return None
        skill = next((s for s in self.all_skills() if s.name == name and s.enabled), None)
        if skill is None or skill.path is None:
            return None
        if (not user_initiated and not skill.model_invocable) or (user_initiated and not skill.user_invocable):
            return None
        if resource_path:
            content = self._read_resource(skill, resource_path)
            if content is None:
                return None
            self._record_usage(skill.name)
            return replace(skill, content=content)
        try:
            parsed = _parse_skill(skill.path.read_text(encoding="utf-8-sig"), skill.path)
            if parsed[0] != skill.name:
                self.reload()
                return None
            self._record_usage(skill.name)
            return replace(skill, content=parsed[2])
        except (OSError, UnicodeError, ValueError) as error:
            logger.warning("Unable to load Skill %s from %s: %s", name, skill.path, error)
            return None

    def _record_usage(self, name: str) -> None:
        now = datetime.now(timezone.utc).isoformat()

        def apply(data: dict) -> None:
            usage = data.get("usage")
            if not isinstance(usage, dict):
                usage = {}
                data["usage"] = usage
            entry = usage.get(name)
            count = entry.get("count", 0) if isinstance(entry, dict) and isinstance(entry.get("count"), int) else 0
            usage[name] = {"count": count + 1, "last_used": now}

        update_json(self.state_path, {}, apply)
        self._query_cache.clear()

    def enable(self, name: str) -> bool:
        return self._set_skill_enabled(name, True)

    def disable(self, name: str) -> bool:
        return self._set_skill_enabled(name, False)

    def _set_skill_enabled(self, name: str, enabled: bool) -> bool:
        skill = next((s for s in self._discover() if s.name == name), None)
        if skill is None:
            return False

        def apply(data: dict) -> None:
            disabled = {item for item in data.get("disabled", []) if isinstance(item, str)}
            disabled.discard(skill.id) if enabled else disabled.add(skill.id)
            data["disabled"] = sorted(disabled)

        update_json(self.state_path, {}, apply)
        self.reload()
        return True

    def set_enabled(self, enabled: bool) -> bool:
        if enabled and not self.feature_enabled:
            return False
        update_json(self.state_path, {}, lambda d: d.update(enabled=bool(enabled)))
        self.reload()
        return True

    def install_package(self, source_id: str, files: dict[str, str]) -> Skill:
        if not self.enabled:
            raise RuntimeError("Skills are disabled.")
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 256 or any(ord(c) < 32 for c in source_id):
            raise ValueError("Skill source ID is invalid.")
        if not isinstance(files, dict) or not 1 <= len(files) <= 128:
            raise ValueError("Skill package must contain between 1 and 128 files.")

        package: dict[str, str] = {}
        total_bytes = 0
        for file_path, contents in files.items():
            if not isinstance(file_path, str) or not isinstance(contents, str):
                raise ValueError("Skill package files must be UTF-8 text.")
            normalized = _validate_rel_path(file_path, "Skill package")
            size = len(contents.encode("utf-8"))
            if size > _RESOURCE_LIMIT or (total_bytes := total_bytes + size) > 4 * _RESOURCE_LIMIT:
                raise ValueError("Skill package exceeds size limit.")
            if normalized in package:
                raise ValueError("Skill package contains duplicate paths.")
            package[normalized] = contents

        if "SKILL.md" not in package:
            raise ValueError("Skill package is missing SKILL.md.")
        name = _parse_skill(package["SKILL.md"], Path("SKILL.md"))[0]
        if not _NAME.fullmatch(name):
            raise ValueError("Skill name must be a lowercase slug.")
        self.skills_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = self.skills_root / name
        if any(s.name == name for s in self._discover()) or destination.exists():
            raise FileExistsError(f'Skill "{name}" is already installed.')

        staging = Path(tempfile.mkdtemp(prefix=".minicc-skill-", dir=self.skills_root.parent))
        try:
            for rel, contents in (*package.items(), (".minicc-source", f"skillmd.com/{source_id.strip()}\n")):
                target = staging / rel
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                target.write_text(contents, encoding="utf-8")
                target.chmod(0o600)
            staging.chmod(0o700)
            staging.rename(destination)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

        self.reload()
        installed = next((s for s in self.all_skills() if s.name == name), None)
        if installed is None:
            raise RuntimeError("Skill was installed but could not be registered.")
        return installed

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
        if skill.path is None or not isinstance(relative_path, str) or not relative_path.strip():
            return None
        normalized = _validate_rel_path(relative_path, "Skill resource")
        root = skill.path.parent.resolve(strict=True)
        target = (root / normalized).resolve(strict=True)
        try:
            target.relative_to(root)
        except ValueError as error:
            raise ValueError("Skill resource path must stay inside its package.") from error
        if not target.is_file() or target.stat().st_size > _RESOURCE_LIMIT:
            raise ValueError("Skill resource must be a text file no larger than 1 MB.")
        try:
            return target.read_text(encoding="utf-8")[:16_000]
        except UnicodeError as error:
            raise ValueError("Skill resource is not UTF-8 text.") from error


def _load_metadata(path: Path) -> Skill | None:
    try:
        name, desc, _body, tags, model_inv, user_inv, category, allowed_agents = _parse_skill(
            path.read_text(encoding="utf-8-sig"), path
        )
    except (OSError, UnicodeError, ValueError) as error:
        logger.warning("Skipping invalid Skill manifest %s: %s", path, error)
        return None
    if not _NAME.fullmatch(name) or len(name) > 64:
        return None
    source = "minicc"
    try:
        if raw_src := (path.parent / ".minicc-source").read_text(encoding="utf-8").strip():
            source = raw_src[:256]
    except OSError:
        pass
    return Skill(
        name, name, None, source, desc, tags, path.resolve(), True, model_inv, user_inv,
        category=category, allowed_agents=allowed_agents,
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


def _parse_skill(raw: str, path: Path) -> tuple[str, str, str, tuple[str, ...], bool, bool, str, tuple[str, ...]]:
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
    if when := _scalar_str(meta.get("when_to_use") or meta.get("whenToUse")):
        desc = f"{desc} {when}".strip()
    if not desc:
        desc = next((line.strip("# ") for line in body.splitlines() if line.strip()), "")[:1024]
    if not desc:
        raise ValueError("frontmatter needs a description or a non-empty instruction body")

    raw_tags = meta.get("tags") or (meta.get("metadata").get("tags") if isinstance(meta.get("metadata"), dict) else None)
    tags = _parse_str_list(raw_tags, "tags")
    category = _scalar_str(meta.get("category"))[:64]
    raw_agents = meta.get("allowed-agents")
    if raw_agents is None:
        raw_agents = meta.get("allowed_agents")
    allowed_agents = _parse_str_list(raw_agents, "allowed-agents")

    return (
        name,
        desc[:1024],
        body,
        tags,
        not _as_bool(meta.get("disable-model-invocation"), False),
        _as_bool(meta.get("user-invocable"), True),
        category,
        allowed_agents,
    )
