"""Atomic, file-locked JSON persistence helpers shared across runtime, harness, and adapters."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any
from uuid import uuid4


class StateVersionConflictError(RuntimeError):
    """Raised when an optimistic-locking CAS write detects a stale version."""


class LeaseBusyError(RuntimeError):
    """Raised when another active worker currently holds the single-writer lease."""


def state_root() -> Path:
    return Path.home() / ".minicc"


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.chmod(0o700)
    except OSError:
        pass
    return path


@contextmanager
def file_lock(target: Path) -> Iterator[None]:
    ensure_private_dir(target.parent)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def atomic_write_json(path: Path, payload: Any) -> None:
    ensure_private_dir(path.parent)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            temp_path.chmod(0o600)
        except OSError:
            pass
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def read_json(path: Path | None, default: Any) -> Any:
    if path is None:
        return default
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return default
    return value if isinstance(value, type(default)) else default


def update_json(path: Path | None, default: dict, updater: Callable[[dict], None]) -> dict:
    if path is None:
        data = dict(default)
        updater(data)
        return data
    with file_lock(path):
        data = dict(read_json(path, default))
        updater(data)
        atomic_write_json(path, data)
        return data


def load_disabled(path: Path | None, key: str = "disabled") -> set[str]:
    values = read_json(path, {}).get(key, [])
    return {item for item in values if isinstance(item, str)} if isinstance(values, list) else set()


def save_disabled(path: Path | None, disabled: set[str], key: str = "disabled") -> None:
    update_json(path, {}, lambda data: data.update({key: sorted(disabled)}))


def cas_write_json(path: Path, payload: dict[str, Any], *, expected_version: int | None = None) -> dict[str, Any]:
    """Atomically write JSON with optimistic-locking version increment."""
    with file_lock(path):
        current = read_json(path, {})
        current_version = int(current.get("version", 0)) if isinstance(current, dict) else 0
        if expected_version is not None and current_version != expected_version:
            raise StateVersionConflictError(
                f"状态版本冲突（{path.name}）：期望版本 {expected_version}，当前版本 {current_version}。"
            )
        next_payload = dict(payload)
        next_payload["version"] = current_version + 1
        atomic_write_json(path, next_payload)
        return next_payload


class FileLease:
    """Single-writer file lease with heartbeat renewal and TTL-based takeover."""

    def __init__(self, path: Path, owner_id: str | None = None, ttl_seconds: float = 30.0) -> None:
        self.path = path
        self.owner_id = owner_id or uuid4().hex
        self.ttl_seconds = max(0.01, float(ttl_seconds))

    def is_expired(self, now: float | None = None) -> bool:
        current = read_json(self.path, {})
        if not current or not isinstance(current, dict):
            return True
        expires_at = current.get("expires_at")
        if not isinstance(expires_at, (int, float)):
            return True
        return float(expires_at) <= (time.time() if now is None else now)

    def acquire(self) -> dict[str, Any]:
        with file_lock(self.path):
            now = time.time()
            current = read_json(self.path, {})
            holder = current.get("owner_id") if isinstance(current, dict) else None
            expires_at = current.get("expires_at") if isinstance(current, dict) else None
            if holder and holder != self.owner_id and isinstance(expires_at, (int, float)) and float(expires_at) > now:
                raise LeaseBusyError(f"租约正由 {holder} 持有，尚未过期。")
            record = {
                "owner_id": self.owner_id,
                "acquired_at": now,
                "updated_at": now,
                "expires_at": now + self.ttl_seconds,
            }
            atomic_write_json(self.path, record)
            return record

    def renew(self) -> dict[str, Any]:
        with file_lock(self.path):
            now = time.time()
            current = read_json(self.path, {})
            holder = current.get("owner_id") if isinstance(current, dict) else None
            expires_at = current.get("expires_at") if isinstance(current, dict) else None
            if holder and holder != self.owner_id and isinstance(expires_at, (int, float)) and float(expires_at) > now:
                raise LeaseBusyError(f"无法续约：租约正由 {holder} 持有。")
            acquired_at = float(current.get("acquired_at", now)) if holder == self.owner_id else now
            record = {
                "owner_id": self.owner_id,
                "acquired_at": acquired_at,
                "updated_at": now,
                "expires_at": now + self.ttl_seconds,
            }
            atomic_write_json(self.path, record)
            return record

    def release(self) -> bool:
        with file_lock(self.path):
            current = read_json(self.path, {})
            if not current or current.get("owner_id") == self.owner_id:
                self.path.unlink(missing_ok=True)
                return True
            return False


def _snapshot_checksum(payload: Any) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _load_verified_file(path: Path) -> tuple[bool, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return False, None
    if not isinstance(raw, dict) or "sha256" not in raw or "payload" not in raw:
        return False, None
    if not isinstance(raw["sha256"], str):
        return False, None
    try:
        expected = _snapshot_checksum(raw["payload"])
    except (TypeError, ValueError):
        return False, None
    return (expected == raw["sha256"], raw["payload"] if expected == raw["sha256"] else None)


def write_verified_snapshot(path: Path, payload: Any) -> dict[str, Any]:
    """Write a sha256-verified JSON snapshot with dual-slot .bak rotation."""
    envelope = {"sha256": _snapshot_checksum(payload), "payload": payload}
    bak_path = path.with_suffix(path.suffix + ".bak")
    with file_lock(path):
        if path.exists():
            ok, prev_payload = _load_verified_file(path)
            if ok:
                atomic_write_json(bak_path, {"sha256": _snapshot_checksum(prev_payload), "payload": prev_payload})
        atomic_write_json(path, envelope)
    return envelope


def read_verified_snapshot(path: Path | None, default: Any = None) -> Any:
    """Read and verify a snapshot; automatically fall back to .bak if primary is tampered or corrupt."""
    if path is None:
        return default
    ok, payload = _load_verified_file(path)
    if ok:
        return payload
    bak_path = path.with_suffix(path.suffix + ".bak")
    ok_bak, bak_payload = _load_verified_file(bak_path)
    if ok_bak:
        return bak_payload
    return default
