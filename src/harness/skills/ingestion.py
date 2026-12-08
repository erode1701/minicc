"""Zero-invasive Skill ingestion, static metadata extraction, and safe path validation."""

from __future__ import annotations

from collections.abc import Callable
import logging
from pathlib import Path
import re

from src.harness.retrieval.lexical import tokenize

logger = logging.getLogger(__name__)

SkillEnricher = Callable[[str, str, str, list[str]], dict | None]

RESOURCE_LIMIT = 1_048_576
PACKAGE_MAX_FILES = 128
PACKAGE_MAX_BYTES = 4 * RESOURCE_LIMIT

_BLOCKED_PARTS = {
    ".aws",
    ".git",
    ".ssh",
    ".versions",
    "credentials",
    "secrets",
    "tokens.json",
    "token.json",
    ".env",
}
_BLOCKED_SUFFIXES = {".pem", ".key", ".p12", ".pfx"}
_INTERNAL_FILES = {".minicc-source", ".version-meta.json"}

_TOOL_HINTS: dict[str, tuple[str, ...]] = {
    "bash": ("bash", "pytest", "unittest", "npm", "pnpm", "cargo", "go test", "ruff", "git", "kubectl", "docker", "helm", "subprocess"),
    "read": ("read", "inspect", "cat", "open file"),
    "write": ("write file", "create file"),
    "edit": ("edit file", "patch"),
    "grep": ("grep", "ripgrep", "search code"),
    "glob": ("glob", "find files"),
}

_CATEGORY_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("testing", ("pytest", "unittest", "test", "flaky", "coverage", "assertion", "jest", "vitest", "fixture")),
    ("database", ("sql", "postgres", "postgresql", "mysql", "sqlite", "deadlock", "migration", "schema", "database", "pg_locks")),
    ("devops", ("docker", "dockerfile", "kubernetes", "k8s", "helm", "deploy", "canary", "ci", "cd", "terraform", "pipeline")),
    ("security", ("security", "audit", "vulnerability", "injection", "xss", "csrf", "bandit", "secret", "auth")),
    ("frontend", ("css", "html", "react", "vue", "flexbox", "grid", "ui", "frontend", "browser", "tailwind")),
    ("backend", ("grpc", "protobuf", "api", "openapi", "rest", "endpoint", "microservice", "backend", "server")),
    ("docs", ("docs", "documentation", "markdown", "readme", "changelog", "guide")),
    ("performance", ("profile", "flamegraph", "latency", "benchmark", "optimize", "performance", "memory")),
)

_TECH_STACK_MARKERS: dict[str, tuple[str, ...]] = {
    "python": ("pyproject.toml", "setup.py", "requirements.txt", "Pipfile"),
    "node": ("package.json",),
    "go": ("go.mod",),
    "rust": ("Cargo.toml",),
    "docker": ("Dockerfile", "docker-compose.yml", "docker-compose.yaml"),
    "java": ("pom.xml", "build.gradle", "build.gradle.kts"),
}


def validate_rel_path(raw_path: str, label: str = "Skill path") -> str:
    """Validate that a relative path stays strictly inside its package and is not sensitive."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError(f"{label} must be a non-empty relative path.")
    normalized = raw_path.replace("\\", "/")
    parts = normalized.split("/")
    if normalized.startswith("/") or "\\" in raw_path or any(p in {"", ".", ".."} for p in parts):
        raise ValueError(f"{label} must stay inside its package.")
    if any(p.casefold() in _BLOCKED_PARTS or p.casefold().startswith(".env") for p in parts):
        raise ValueError(f"{label} contains a protected path.")
    if Path(normalized).suffix.casefold() in _BLOCKED_SUFFIXES or normalized in _INTERNAL_FILES:
        raise ValueError(f"{label} contains a protected file.")
    return normalized


def is_safe_resource_rel_path(rel_path: str) -> bool:
    """Return True if rel_path is safe to expose in <skill_resources>."""
    if not rel_path or rel_path == "SKILL.md":
        return False
    try:
        validate_rel_path(rel_path, "Skill resource")
    except ValueError:
        return False
    return True


def collect_local_package_files(source_dir: Path) -> dict[str, str]:
    """Safely read all UTF-8 files from a local skill directory without following symlinks."""
    raw_dir = Path(source_dir).expanduser()
    if raw_dir.is_symlink():
        raise ValueError("Skill source directory cannot be a symlink.")
    if not raw_dir.is_dir():
        raise ValueError(f"Skill source directory does not exist: {raw_dir}")

    resolved_root = raw_dir.resolve(strict=True)
    files: dict[str, str] = {}
    total_bytes = 0

    def _walk(current: Path) -> None:
        nonlocal total_bytes
        for child in sorted(current.iterdir(), key=lambda p: p.name.casefold()):
            if child.is_symlink():
                raise ValueError(f"Skill package cannot contain symlinks: {child.name}")
            rel = child.relative_to(resolved_root).as_posix()
            parts = rel.split("/")
            # Skip internal VCS/version directories if present at root
            if any(p in {".git", "__pycache__", ".versions"} for p in parts):
                continue
            if child.is_dir():
                _walk(child)
                continue
            if not child.is_file():
                continue
            if rel in _INTERNAL_FILES:
                continue
            normalized = validate_rel_path(rel, "Local skill package")
            resolved_child = child.resolve(strict=True)
            try:
                resolved_child.relative_to(resolved_root)
            except ValueError as error:
                raise ValueError("Skill package file escapes source directory.") from error
            raw_bytes = child.read_bytes()
            size = len(raw_bytes)
            if size > RESOURCE_LIMIT:
                raise ValueError(f"Skill file exceeds 1 MB limit: {normalized}")
            total_bytes += size
            if total_bytes > PACKAGE_MAX_BYTES:
                raise ValueError("Skill package exceeds 4 MB total size limit.")
            if len(files) >= PACKAGE_MAX_FILES:
                raise ValueError("Skill package exceeds 128 file limit.")
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError(f"Skill package file is not valid UTF-8: {normalized}") from error
            files[normalized] = text

    _walk(resolved_root)
    if "SKILL.md" not in files:
        raise ValueError("Local skill directory is missing SKILL.md.")
    return files


def detect_workspace_tech_stack(workspace: Path) -> frozenset[str]:
    """Lightweight marker check to detect workspace tech stacks."""
    if not workspace.is_dir():
        return frozenset()
    found: set[str] = set()
    for stack, markers in _TECH_STACK_MARKERS.items():
        for marker in markers:
            if (workspace / marker).exists():
                found.add(stack)
                break
    return frozenset(found)


def _clean_str_list(raw: object, *, limit: int = 32, max_len: int = 128) -> list[str]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = " ".join(item.strip().split())[:max_len]
        if cleaned and cleaned.casefold() not in seen:
            seen.add(cleaned.casefold())
            out.append(cleaned)
        if len(out) >= limit:
            break
    return out


def extract_sidecar_metadata(
    name: str,
    description: str,
    body: str,
    files: list[str],
    *,
    enricher: SkillEnricher | None = None,
) -> dict[str, object]:
    """Build zero-invasive Sidecar metadata via deterministic static analysis + optional enricher."""
    combined = f"{name} {description} {body} {' '.join(files)}".casefold()

    # 1. Deterministic category detection
    inferred_category = ""
    best_hits = 0
    for cat, keywords in _CATEGORY_HINTS:
        hits = sum(1 for kw in keywords if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", combined))
        if hits > best_hits:
            best_hits = hits
            inferred_category = cat
    if not inferred_category:
        inferred_category = "general"

    # 2. Deterministic tag extraction from name + description tokens + matched category
    tokens = tokenize(f"{name} {description}", drop_stopwords=True)
    inferred_tags: list[str] = []
    seen_tags: set[str] = set()
    for candidate in [inferred_category, *tokens]:
        if candidate and candidate != "general" and len(candidate) >= 2 and candidate not in seen_tags:
            seen_tags.add(candidate)
            inferred_tags.append(candidate[:64])
        if len(inferred_tags) >= 8:
            break

    # 3. Deterministic tool dependency hints from body/scripts
    inferred_tools: list[str] = []
    body_lower = f"{body} {' '.join(files)}".casefold()
    for tool_name, hints in _TOOL_HINTS.items():
        if any(re.search(rf"(?<![a-z0-9]){re.escape(h)}(?![a-z0-9])", body_lower) for h in hints):
            inferred_tools.append(tool_name)

    # 4. Deterministic fallback synthetic queries
    inferred_queries: list[str] = []
    if description.strip():
        inferred_queries.append(description.strip()[:200])

    sidecar: dict[str, object] = {
        "tags": inferred_tags,
        "category": inferred_category,
        "requires_tools": inferred_tools,
        "requires_mcp": [],
        "requires_tech_stack": [],
        "synthetic_queries": inferred_queries,
    }

    # 5. Optional offline LLM / custom enricher callback
    if enricher is not None:
        try:
            enriched = enricher(name, description, body, list(files))
        except Exception as error:
            logger.warning("Skill enricher failed for %s; falling back to static extraction: %s", name, error)
            enriched = None
        if isinstance(enriched, dict):
            if enriched_tags := _clean_str_list(enriched.get("tags"), limit=16, max_len=64):
                merged_tags = list(dict.fromkeys([*enriched_tags, *inferred_tags]))[:16]
                sidecar["tags"] = merged_tags
            if isinstance(enriched.get("category"), str) and enriched["category"].strip():
                sidecar["category"] = enriched["category"].strip()[:64]
            if enriched_tools := _clean_str_list(enriched.get("requires_tools"), limit=16, max_len=64):
                sidecar["requires_tools"] = list(dict.fromkeys([*enriched_tools, *inferred_tools]))[:16]
            if enriched_mcp := _clean_str_list(enriched.get("requires_mcp"), limit=16, max_len=64):
                sidecar["requires_mcp"] = enriched_mcp
            if enriched_stack := _clean_str_list(enriched.get("requires_tech_stack"), limit=16, max_len=64):
                sidecar["requires_tech_stack"] = enriched_stack
            if enriched_queries := _clean_str_list(enriched.get("synthetic_queries"), limit=16, max_len=240):
                sidecar["synthetic_queries"] = list(dict.fromkeys([*enriched_queries, *inferred_queries]))[:16]

    return sidecar
