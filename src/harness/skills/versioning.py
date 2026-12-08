"""SemVer snapshots, atomic activation, rollback, and lockfile verification for Skills."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any

from src.harness.skills.ingestion import validate_rel_path

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+][A-Za-z0-9._-]+)?$")
_IGNORED_ACTIVE_ENTRIES = {".versions", ".minicc-source", ".version-meta.json"}


def parse_semver(raw: str) -> tuple[int, int, int, str] | None:
    """Parse a SemVer string into a comparable tuple, or return None if invalid."""
    if not isinstance(raw, str):
        return None
    match = _SEMVER_RE.fullmatch(raw.strip())
    if not match:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    canonical = raw.strip().lstrip("v")
    return major, minor, patch, canonical


def semver_sort_key(version: str) -> tuple[int, int, int, str]:
    parsed = parse_semver(version)
    if parsed is None:
        return (0, 0, 0, str(version))
    return parsed


def compute_package_sha256(files: dict[str, str]) -> str:
    """Compute a deterministic SHA-256 digest over all package files."""
    hasher = hashlib.sha256()
    for rel in sorted(files):
        if rel in _IGNORED_ACTIVE_ENTRIES or rel.startswith(".versions/"):
            continue
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(files[rel].encode("utf-8"))
        hasher.update(b"\x00")
    return hasher.hexdigest()


def compute_dir_sha256(skill_dir: Path) -> str:
    """Compute the same deterministic SHA-256 digest directly from an active skill directory."""
    if not skill_dir.is_dir():
        return ""
    resolved_root = skill_dir.resolve(strict=True)
    files: dict[str, str] = {}

    def _walk(current: Path) -> None:
        for child in sorted(current.iterdir(), key=lambda p: p.name.casefold()):
            if child.is_symlink():
                continue
            rel = child.relative_to(resolved_root).as_posix()
            if rel in _IGNORED_ACTIVE_ENTRIES or rel.startswith(".versions/") or child.name == ".versions":
                continue
            if child.is_dir():
                _walk(child)
            elif child.is_file():
                try:
                    files[rel] = child.read_bytes().decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    continue

    _walk(resolved_root)
    return compute_package_sha256(files)


def list_versions_on_disk(skill_dir: Path, stable_version: str | None = None) -> list[dict[str, Any]]:
    """List all installed SemVer snapshots under skill_dir/.versions sorted ascending."""
    versions_root = skill_dir / ".versions"
    if not versions_root.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for child in versions_root.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        if not (child / "SKILL.md").is_file():
            continue
        meta_path = child / ".version-meta.json"
        meta: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, json.JSONDecodeError):
                pass
        ver = str(meta.get("version") or child.name)
        entries.append(
            {
                "version": ver,
                "sha256": str(meta.get("sha256") or compute_dir_sha256(child)),
                "source": str(meta.get("source") or ""),
                "scope": str(meta.get("scope") or "personal"),
                "installed_at": str(meta.get("installed_at") or ""),
                "stable": bool(stable_version and ver == stable_version),
            }
        )
    entries.sort(key=lambda item: semver_sort_key(item["version"]))
    return entries


def resolve_install_version(
    skill_dir: Path,
    *,
    explicit_version: str | None = None,
    frontmatter_version: str | None = None,
) -> str:
    """Resolve target SemVer: explicit > frontmatter > auto-bump (0.1.0 -> 0.1.1)."""
    for candidate in (explicit_version, frontmatter_version):
        if candidate:
            parsed = parse_semver(candidate)
            if parsed is None:
                raise ValueError(f"Invalid SemVer version: {candidate}")
            return parsed[3]

    existing = list_versions_on_disk(skill_dir)
    if not existing:
        return "0.1.0"
    highest = existing[-1]["version"]
    parsed = parse_semver(highest)
    if parsed is None:
        return "0.1.0"
    return f"{parsed[0]}.{parsed[1]}.{parsed[2] + 1}"


def _write_exact_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=".minicc-tmp-", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(text.encode("utf-8"))
        tmp_path.chmod(0o600)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def write_version_snapshot(
    skill_dir: Path,
    version: str,
    files: dict[str, str],
    *,
    source_label: str,
    scope: str = "personal",
) -> dict[str, Any]:
    """Write an immutable version snapshot under skill_dir/.versions/<version>."""
    parsed = parse_semver(version)
    if parsed is None:
        raise ValueError(f"Invalid SemVer version: {version}")
    canonical_ver = parsed[3]

    skill_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    versions_root = skill_dir / ".versions"
    versions_root.mkdir(parents=True, exist_ok=True, mode=0o700)

    sha256 = compute_package_sha256(files)
    installed_at = datetime.now(timezone.utc).isoformat()
    meta = {
        "version": canonical_ver,
        "sha256": sha256,
        "source": source_label,
        "scope": scope,
        "installed_at": installed_at,
    }

    target_dir = versions_root / canonical_ver
    staging = Path(tempfile.mkdtemp(prefix=".minicc-ver-", dir=versions_root))
    try:
        for rel, contents in files.items():
            normalized = validate_rel_path(rel, "Skill snapshot")
            target = staging / normalized
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            target.write_bytes(contents.encode("utf-8"))
            target.chmod(0o600)
        meta_file = staging / ".version-meta.json"
        meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        meta_file.chmod(0o600)
        staging.chmod(0o700)
        if target_dir.exists():
            shutil.rmtree(target_dir)
        staging.rename(target_dir)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return meta


def activate_files(skill_dir: Path, files: dict[str, str], *, source_label: str) -> None:
    """Atomically sync active skill files at skill_dir root while preserving .versions/."""
    skill_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    # Remove stale active files/directories except .versions
    for child in list(skill_dir.iterdir()):
        if child.name == ".versions":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink(missing_ok=True)

    for rel, contents in files.items():
        normalized = validate_rel_path(rel, "Skill active file")
        _write_exact_utf8(skill_dir / normalized, contents)
    _write_exact_utf8(skill_dir / ".minicc-source", f"{source_label}\n")


def read_snapshot_files(skill_dir: Path, version: str) -> tuple[dict[str, str], dict[str, Any]]:
    """Read all package files and metadata from a stored SemVer snapshot."""
    parsed = parse_semver(version)
    if parsed is None:
        raise ValueError(f"Invalid target version: {version}")
    snap_dir = skill_dir / ".versions" / parsed[3]
    if snap_dir.is_symlink() or not snap_dir.is_dir() or not (snap_dir / "SKILL.md").is_file():
        raise ValueError(f"Version snapshot '{version}' does not exist.")

    files: dict[str, str] = {}
    resolved_snap = snap_dir.resolve(strict=True)

    def _walk(current: Path) -> None:
        for child in sorted(current.iterdir(), key=lambda p: p.name.casefold()):
            if child.is_symlink():
                raise ValueError("Snapshot contains a symlink.")
            rel = child.relative_to(resolved_snap).as_posix()
            if rel == ".version-meta.json":
                continue
            if child.is_dir():
                _walk(child)
            elif child.is_file():
                normalized = validate_rel_path(rel, "Snapshot file")
                files[normalized] = child.read_bytes().decode("utf-8")

    _walk(resolved_snap)
    meta: dict[str, Any] = {}
    meta_path = snap_dir / ".version-meta.json"
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except (OSError, json.JSONDecodeError):
            pass
    return files, meta
