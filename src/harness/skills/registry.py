"""Slim Pi-style Skill registry: discovery, precise lexical matching, toggles, install/uninstall, and loading."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Protocol
import yaml

from src.adapters.storage.json_file import atomic_write_json, file_lock, read_json
from src.harness.retrieval.lexical import bm25_score, corpus_stats, tokenize

RESOURCE_LIMIT = 5_000_000
TEXT_LOAD_LIMIT = 1_000_000
PACKAGE_MAX_BYTES = 20_000_000
PACKAGE_MAX_FILES = 256

_BLOCKED_PARTS = frozenset({".git", ".venv", "__pycache__", "node_modules", ".versions"})
_BLOCKED_SUFFIXES = frozenset({".env", ".pem", ".key", ".p12", ".pfx", ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe"})
_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)


class _NoAliasSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader that disables anchors/aliases to prevent alias expansion bombs."""


def _reject_alias(self, node):  # noqa: ANN001, ANN202
    raise yaml.constructor.ConstructorError(None, None, "YAML aliases are not allowed in SKILL.md", node.start_mark)


_NoAliasSafeLoader.add_constructor(None, yaml.SafeLoader.construct_undefined)
_NoAliasSafeLoader.compose_node = lambda self, parent, index: (  # type: ignore[method-assign]
    (_reject_alias(self, self.peek_event()) if isinstance(self.peek_event(), yaml.AliasEvent) else yaml.SafeLoader.compose_node(self, parent, index))
)


def validate_rel_path(rel_path: str, label: str = "Skill") -> str:
    """Validate and normalize a safe POSIX relative path inside a skill package."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError(f"{label} path must be a non-empty relative path.")
    cleaned = rel_path.strip()
    if "\\" in cleaned or cleaned.startswith("/") or "\x00" in cleaned:
        raise ValueError(f"{label} path must be a safe POSIX relative path: {rel_path}")
    parts = [part for part in cleaned.split("/") if part]
    if not parts or any(part in {".", ".."} or part in _BLOCKED_PARTS for part in parts):
        raise ValueError(f"{label} path contains forbidden segments: {rel_path}")
    leaf = parts[-1].casefold()
    if leaf == ".env" or leaf.startswith(".env.") or any(leaf.endswith(suf) for suf in _BLOCKED_SUFFIXES):
        raise ValueError(f"{label} path points to a restricted file type: {rel_path}")
    return "/".join(parts)


def is_safe_resource_rel_path(rel_path: str) -> bool:
    try:
        normalized = validate_rel_path(rel_path, "Skill resource")
    except ValueError:
        return False
    return normalized != "SKILL.md"


@dataclass(frozen=True)
class Skill:
    id: str
    name: str
    description: str
    path: Path
    source: str
    tags: tuple[str, ...] = ()
    enabled: bool = True
    model_invocable: bool = True
    user_invocable: bool = True
    content: str | None = None
    score: float = 0.0


class SkillProvider(Protocol):
    def select(self, query: str, *, limit: int = 5) -> tuple[Skill, ...]: ...


def _scalar_str(value: Any, fallback: str = "") -> str:
    if isinstance(value, str):
        return value.strip()
    return fallback


def _as_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().casefold()
        if low in {"true", "1", "yes"}:
            return True
        if low in {"false", "0", "no"}:
            return False
    return default


def _parse_tags(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        items = [t.strip() for t in value.split(",") if t.strip()]
        return tuple(dict.fromkeys(items))[:12]
    if isinstance(value, list):
        items = [str(t).strip() for t in value if isinstance(t, (str, int, float)) and str(t).strip()]
        return tuple(dict.fromkeys(items))[:12]
    return ()


def _parse_skill_md(skill_md: Path, *, source: str) -> tuple[Skill, str] | None:
    try:
        if skill_md.is_symlink() or not skill_md.is_file() or skill_md.stat().st_size > RESOURCE_LIMIT:
            return None
        raw = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None

    meta: dict[str, Any] = {}
    body = raw
    if match := _FRONTMATTER_RE.match(raw):
        try:
            parsed = yaml.load(match.group(1), Loader=_NoAliasSafeLoader)
            if isinstance(parsed, dict):
                meta = parsed
        except yaml.YAMLError:
            meta = {}
        body = raw[match.end() :].strip()

    name = _scalar_str(meta.get("name"), skill_md.parent.name)
    if not name:
        return None
    description = _scalar_str(meta.get("description"))
    if not description:
        for line in body.splitlines():
            stripped = line.strip().lstrip("#").strip()
            if stripped:
                description = stripped[:240]
                break
    tags = _parse_tags(meta.get("tags"))
    model_invocable = _as_bool(meta.get("model_invocable", meta.get("model-invocable", True)), True)
    user_invocable = _as_bool(meta.get("user_invocable", meta.get("user-invocable", True)), True)
    skill = Skill(
        id=name,
        name=name,
        description=description,
        path=skill_md,
        source=source,
        tags=tags,
        model_invocable=model_invocable,
        user_invocable=user_invocable,
    )
    return skill, body


def _slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", name.strip().casefold()).strip("-.")
    if not slug or slug in {".", ".."}:
        raise ValueError(f"Invalid skill directory name: {name}")
    return slug[:80]


def _verify_no_symlink_components(base_dir: Path, rel_path: str) -> Path:
    current = base_dir
    for part in rel_path.split("/"):
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Symlinks are not allowed inside skill packages: {rel_path}")
    return current


class SkillRegistry:
    """Minimal Pi-style Skill registry with toggle, lexical search, install/uninstall, and deferred load."""

    def __init__(
        self,
        workspace: Path,
        *,
        skills_root: Path | None = None,
        shared_skills_root: Path | None = None,
        state_path: Path | None = None,
        feature_enabled: bool = True,
    ) -> None:
        self.workspace = workspace.resolve()
        self.skills_root = (skills_root or (Path.home() / ".minicc" / "skills")).expanduser().resolve()
        self.shared_skills_root = (
            shared_skills_root.expanduser().resolve()
            if shared_skills_root is not None
            else (Path.home() / ".agents" / "skills").expanduser().resolve()
        )
        self.state_path = (state_path or (self.skills_root.parent / "skills.json")).expanduser().resolve()
        self._feature_enabled = bool(feature_enabled)
        self._skills: dict[str, Skill] = {}
        self._bodies: dict[str, str] = {}
        self.reload()

    def _read_state(self) -> tuple[bool, set[str]]:
        data = read_json(self.state_path, {})
        if not isinstance(data, dict):
            return True, set()
        enabled = bool(data.get("enabled", True))
        raw_disabled = data.get("disabled", [])
        disabled = {str(item).strip() for item in raw_disabled if isinstance(item, str) and item.strip()} if isinstance(raw_disabled, list) else set()
        return enabled, disabled

    def _write_state(self, *, enabled: bool, disabled: set[str]) -> None:
        with file_lock(self.state_path):
            atomic_write_json(self.state_path, {"enabled": enabled, "disabled": sorted(disabled)})

    @property
    def enabled(self) -> bool:
        if not self._feature_enabled:
            return False
        state_enabled, _ = self._read_state()
        return state_enabled

    def set_enabled(self, flag: bool) -> bool:
        if flag and not self._feature_enabled:
            return False
        _, disabled = self._read_state()
        self._write_state(enabled=bool(flag), disabled=disabled)
        return True

    def reload(self) -> None:
        _, disabled = self._read_state()
        discovered: dict[str, Skill] = {}
        bodies: dict[str, str] = {}

        # Scan order: shared (~/.agents/skills) -> installed (~/.minicc/skills) -> workspace overrides.
        roots = (
            (self.shared_skills_root, "shared"),
            (self.skills_root, "installed"),
            (self.workspace / ".minicc" / "skills", "workspace"),
            (self.workspace / ".agents" / "skills", "workspace"),
        )
        for root_dir, source in roots:
            if not root_dir.is_dir() or root_dir.is_symlink():
                continue
            for entry in sorted(root_dir.iterdir(), key=lambda p: p.name):
                if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                    continue
                parsed = _parse_skill_md(entry / "SKILL.md", source=source)
                if parsed is None:
                    continue
                skill, body = parsed
                discovered[skill.name] = replace(skill, enabled=skill.name not in disabled)
                bodies[skill.name] = body

        self._skills = discovered
        self._bodies = bodies

    def all_skills(self) -> list[Skill]:
        _, disabled = self._read_state()
        return [
            replace(skill, enabled=skill.name not in disabled)
            for skill in sorted(self._skills.values(), key=lambda s: s.name.casefold())
        ]

    def get(self, name: str) -> Skill | None:
        skill = self._skills.get(name)
        if skill is None:
            low = name.strip().casefold()
            skill = next((s for s in self._skills.values() if s.name.casefold() == low), None)
        if skill is None:
            return None
        _, disabled = self._read_state()
        return replace(skill, enabled=skill.name not in disabled)

    def enable(self, name: str) -> bool:
        skill = self.get(name)
        if skill is None:
            return False
        state_enabled, disabled = self._read_state()
        disabled.discard(skill.name)
        self._write_state(enabled=state_enabled, disabled=disabled)
        self._skills[skill.name] = replace(skill, enabled=True)
        return True

    def disable(self, name: str) -> bool:
        skill = self.get(name)
        if skill is None:
            return False
        state_enabled, disabled = self._read_state()
        disabled.add(skill.name)
        self._write_state(enabled=state_enabled, disabled=disabled)
        self._skills[skill.name] = replace(skill, enabled=False)
        return True

    def _rank(self, query: str, candidates: list[Skill], *, limit: int) -> tuple[Skill, ...]:
        if not candidates or limit <= 0:
            return ()
        q_clean = query.strip().casefold()
        q_terms = set(tokenize(q_clean, drop_stopwords=True)) if q_clean else set()

        docs = [
            Counter(tokenize(f"{s.name} {s.name} {s.name} {' '.join(s.tags)} {' '.join(s.tags)} {s.description}", drop_stopwords=True))
            for s in candidates
        ]
        df, avg_len = corpus_stats(docs)

        scored: list[Skill] = []
        for skill, doc in zip(candidates, docs, strict=True):
            score = 0.0
            name_low = skill.name.casefold()
            name_norm = name_low.replace("-", " ").replace("_", " ")
            if q_clean:
                if q_clean == name_low or q_clean == name_norm:
                    score += 10.0
                elif name_low in q_clean or name_norm in q_clean:
                    score += 6.0
                if q_terms:
                    score += bm25_score(q_terms, doc, df, len(candidates), avg_len)
            if score > 0.0:
                scored.append(replace(skill, score=score))

        if scored:
            scored.sort(key=lambda s: (-s.score, s.name.casefold()))
            return tuple(scored[:limit])

        # Pi-style fallback: when the enabled library fits within limit, expose all enabled skills directly.
        if len(candidates) <= limit:
            return tuple(replace(s, score=0.1) for s in candidates)
        return ()

    def select(self, query: str, *, limit: int = 5) -> tuple[Skill, ...]:
        if not self.enabled or limit <= 0:
            return ()
        candidates = [s for s in self.all_skills() if s.enabled and s.model_invocable]
        return self._rank(query, candidates, limit=limit)

    def discover_local(self, query: str, *, limit: int = 10) -> tuple[Skill, ...]:
        candidates = self.all_skills()
        if not query.strip():
            return tuple(candidates[:limit])
        return self._rank(query, candidates, limit=limit)

    def load(
        self,
        name: str,
        *,
        resource_path: str | None = None,
        user_initiated: bool = False,
    ) -> Skill | None:
        if not user_initiated and not self.enabled:
            return None
        skill = self.get(name)
        if skill is None:
            return None
        if not user_initiated and (not skill.enabled or not skill.model_invocable):
            return None
        if user_initiated and not skill.user_invocable:
            return None

        if resource_path is not None:
            rel = validate_rel_path(resource_path, "Skill resource")
            if rel == "SKILL.md":
                return replace(skill, content=self._bodies.get(skill.name, ""))
            target = _verify_no_symlink_components(skill.path.parent, rel)
            if not target.is_file():
                raise ValueError(f"Skill resource does not exist: {rel}")
            size = target.stat().st_size
            if size > TEXT_LOAD_LIMIT:
                raise ValueError(
                    f"Skill resource '{rel}' ({size} bytes) exceeds text read limit at {target}. "
                    "Use its path directly if it is a large template or asset."
                )
            try:
                text = target.read_text(encoding="utf-8")
            except UnicodeDecodeError as error:
                raise ValueError(
                    f"Skill resource '{rel}' is a binary asset ({size} bytes) at {target}. "
                    "Use its file path directly instead of reading it as text."
                ) from error
            return replace(skill, content=text)

        return replace(skill, content=self._bodies.get(skill.name, ""))

    def list_resources(self, name: str) -> tuple[str, ...]:
        skill = self.get(name)
        if skill is None:
            return ()
        base = skill.path.parent
        found: list[str] = []
        for path in sorted(base.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(base).as_posix()
            if is_safe_resource_rel_path(rel):
                found.append(rel)
            if len(found) >= PACKAGE_MAX_FILES:
                break
        return tuple(found)

    def install_package(self, skill_id: str, files: dict[str, bytes | str], *, overwrite: bool = False) -> Skill:
        if not files or "SKILL.md" not in files:
            raise ValueError("Skill package must contain SKILL.md.")
        if len(files) > PACKAGE_MAX_FILES:
            raise ValueError(f"Skill package exceeds {PACKAGE_MAX_FILES} file limit.")

        raw_skill_md = files["SKILL.md"]
        if isinstance(raw_skill_md, bytes):
            try:
                skill_md_text = raw_skill_md.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError("SKILL.md must be valid UTF-8 text.") from error
        else:
            skill_md_text = raw_skill_md

        normalized_files: dict[str, bytes] = {}
        total_bytes = 0
        for rel, payload in files.items():
            clean_rel = validate_rel_path(rel, "Skill package")
            raw = payload if isinstance(payload, bytes) else payload.encode("utf-8")
            if len(raw) > RESOURCE_LIMIT or (total_bytes := total_bytes + len(raw)) > PACKAGE_MAX_BYTES:
                raise ValueError("Skill package exceeds size limit.")
            normalized_files[clean_rel] = raw

        # Determine canonical skill name from SKILL.md frontmatter or skill_id.
        slug_source = skill_id.rstrip("/").split("/")[-1]
        if match := _FRONTMATTER_RE.match(skill_md_text):
            try:
                meta = yaml.load(match.group(1), Loader=_NoAliasSafeLoader)
                if isinstance(meta, dict) and isinstance(meta.get("name"), str) and meta["name"].strip():
                    slug_source = meta["name"].strip()
            except yaml.YAMLError:
                pass
        slug = _slugify(slug_source)
        self.skills_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        target_dir = self.skills_root / slug
        if target_dir.exists() and not overwrite:
            raise FileExistsError(f"Skill '{slug}' is already installed at {target_dir}.")

        staging_dir = Path(tempfile.mkdtemp(prefix=f".{slug}-", dir=self.skills_root))
        try:
            for clean_rel, raw in normalized_files.items():
                dest = staging_dir / clean_rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
            if target_dir.exists():
                shutil.rmtree(target_dir)
            staging_dir.rename(target_dir)
        except BaseException:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

        self.reload()
        installed = self.get(slug_source) or self.get(slug)
        if installed is None:
            raise RuntimeError(f"Installed Skill at {target_dir} could not be parsed.")
        return installed

    def import_local(self, source_dir: Path, *, overwrite: bool = False) -> Skill:
        src = source_dir.expanduser().resolve()
        if not src.is_dir() or src.is_symlink():
            raise ValueError(f"Local skill directory does not exist: {source_dir}")
        skill_md = src / "SKILL.md"
        if not skill_md.is_file() or skill_md.is_symlink():
            raise ValueError(f"Local skill directory is missing SKILL.md: {source_dir}")

        files: dict[str, bytes | str] = {}
        total_bytes = 0
        for path in sorted(src.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(src).as_posix()
            try:
                clean_rel = validate_rel_path(rel, "Local skill")
            except ValueError:
                continue
            size = path.stat().st_size
            if size > RESOURCE_LIMIT or (total_bytes := total_bytes + size) > PACKAGE_MAX_BYTES:
                raise ValueError("Local skill directory exceeds size limit.")
            files[clean_rel] = path.read_bytes()
            if len(files) > PACKAGE_MAX_FILES:
                raise ValueError(f"Local skill directory exceeds {PACKAGE_MAX_FILES} file limit.")
        return self.install_package(src.name, files, overwrite=overwrite)

    def uninstall(self, name: str) -> bool:
        skill = self.get(name)
        if skill is None:
            return False
        if skill.source != "installed":
            origin = "共享目录 (~/.agents/skills)" if skill.source == "shared" else "工作区目录"
            raise ValueError(f"Skill '{skill.name}' 来自{origin}（{skill.path.parent}），不能直接卸载；请使用 disable 关闭或手动删除。")
        target_dir = skill.path.parent.resolve()
        if target_dir.is_symlink() or target_dir.parent != self.skills_root.resolve():
            raise ValueError(f"Refusing to delete skill outside {self.skills_root}: {target_dir}")
        shutil.rmtree(target_dir)
        state_enabled, disabled = self._read_state()
        if skill.name in disabled:
            disabled.discard(skill.name)
            self._write_state(enabled=state_enabled, disabled=disabled)
        self.reload()
        return True
