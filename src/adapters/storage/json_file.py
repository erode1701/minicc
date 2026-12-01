"""Atomic, file-locked JSON persistence helpers shared across runtime, harness, and adapters."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import tempfile
from typing import Any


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
