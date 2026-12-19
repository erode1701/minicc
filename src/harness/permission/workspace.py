"""Filesystem boundary for workspace-relative agent operations."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import ctypes
from dataclasses import dataclass
import difflib
import errno
import fnmatch
import hashlib
import os
from pathlib import Path
import secrets
import stat
import sys


class WorkspaceError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class FileSnapshot:
    text: str
    identity: tuple[int, int]
    digest: str


_MAX_FILE_BYTES = 1_048_576
_MAX_SCAN_FILES = 10_000
_READ_CHUNK = 65_536
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_BLOCKED = {
    ".aws", ".git", ".gitmodules", ".hg", ".netrc", ".npmrc", ".pypirc", ".ssh", ".svn",
    "auth.json", "credential", "credentials", "id_dsa", "id_ecdsa", "id_ed25519", "id_rsa",
    "secret", "secrets", "token.json", "tokens.json",
}
_BLOCKED_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_SYSTEM_PREFIXES = (
    Path("/etc"),
    Path("/private/etc"),
    Path("/System"),
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/dev"),
    Path("/proc"),
)


def _is_blocked_name(part: str) -> bool:
    lowered = part.lower()
    return (
        lowered in _BLOCKED
        or lowered.startswith(("credential", "secret", ".env."))
        or lowered == ".env"
        or lowered.endswith(_BLOCKED_SUFFIXES)
    )
_SKIP_DIRECTORIES = {
    ".cache", ".git", ".hg", ".idea", ".mypy_cache", ".nox", ".pytest_cache", ".ruff_cache",
    ".svn", ".tox", ".venv", ".vscode", "build", "coverage", "dist", "node_modules", "target",
    "vendor", "venv",
}


def diff_preview(before: str, after: str, path: str, label: str = "写入") -> str:
    preview = "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )
    if len(preview.encode("utf-8")) > 8_000:
        raise WorkspaceError("PREVIEW_TOO_LARGE", f"{label}预览太长，请缩小修改范围。")
    return preview or f"将创建空文件：{path}"


def glob_matches(path: str, base_parts: tuple[str, ...], pattern: str) -> bool:
    parts = tuple(path.split("/"))
    relative = "/".join(parts[len(base_parts) :]) if parts[: len(base_parts)] == base_parts else path
    patterns = (pattern, pattern[3:]) if pattern.startswith("**/") else (pattern,)
    return any(fnmatch.fnmatchcase(candidate, item) for candidate in (path, relative) for item in patterns)


class Workspace:
    """A resolved workspace root with descriptor-relative file operations."""

    def __init__(self, root: Path, *, readonly_roots: tuple[Path, ...] = ()) -> None:
        if not _O_NOFOLLOW or os.open not in os.supports_dir_fd:
            raise ValueError("当前平台不支持安全的工作区文件访问，请使用 --chat-only。")
        try:
            self.root = Path(root).expanduser().resolve(strict=True)
        except OSError as error:
            raise ValueError("工作区目录不可访问。") from error
        if not self.root.is_dir():
            raise ValueError("工作区根目录必须是目录。")
        resolved_ro: list[Path] = []
        for ro in readonly_roots:
            try:
                cand = Path(ro).expanduser().resolve(strict=False)
            except OSError:
                continue
            if cand not in resolved_ro:
                resolved_ro.append(cand)
        self.readonly_roots: tuple[Path, ...] = tuple(resolved_ro)

    @staticmethod
    def is_absolute_or_home(path: str) -> bool:
        if not isinstance(path, str):
            return False
        normalized = path.replace("\\", "/")
        return normalized.startswith(("/", "~/")) or normalized == "~" or (len(normalized) > 1 and normalized[1] == ":")

    def resolve_readonly(self, path: str) -> Path | None:
        """Resolve an absolute/~ path if it falls inside an allowed readonly root and passes blacklist checks."""
        if not isinstance(path, str) or "\x00" in path or not self.is_absolute_or_home(path):
            return None
        try:
            target = Path(path).expanduser().resolve(strict=False)
        except OSError:
            return None
        for ro_root in self.readonly_roots:
            try:
                rel = target.relative_to(ro_root)
            except ValueError:
                continue
            for part in rel.parts:
                if _is_blocked_name(part):
                    raise WorkspaceError("ACCESS_DENIED", "该受保护路径不可访问。")
            return target
        return None

    def snapshot_path(self, target: Path, display: str) -> FileSnapshot:
        """Read a validated absolute file path outside workspace with O_NOFOLLOW and size bounds."""
        fd = -1
        try:
            fd = os.open(target, os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK)
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode):
                raise WorkspaceError("INVALID_TARGET", f"目标不是普通文件：{display}")
            if metadata.st_size > _MAX_FILE_BYTES:
                raise WorkspaceError("TOO_LARGE", f"文件超过 {_MAX_FILE_BYTES} 字节上限。")
            chunks: list[bytes] = []
            total = 0
            while chunk := os.read(fd, _READ_CHUNK):
                total += len(chunk)
                if total > _MAX_FILE_BYTES:
                    raise WorkspaceError("TOO_LARGE", f"文件超过 {_MAX_FILE_BYTES} 字节上限。")
                chunks.append(chunk)
            data = b"".join(chunks)
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as error:
                raise WorkspaceError("NOT_TEXT", "文件不是 UTF-8 文本。") from error
            return FileSnapshot(text, (metadata.st_dev, metadata.st_ino), hashlib.sha256(data).hexdigest())
        except OSError as error:
            raise self._map_error(error, display) from error
        finally:
            if fd >= 0:
                os.close(fd)

    def validate_external_path(self, path: str) -> Path:
        """Validate an external absolute/~ path for elevated user-approved write/edit."""
        if not isinstance(path, str) or "\x00" in path or not self.is_absolute_or_home(path):
            raise WorkspaceError("INVALID_PATH", "路径格式无效。")
        try:
            raw = Path(path).expanduser()
            target = raw.resolve(strict=False)
        except OSError as error:
            raise WorkspaceError("INVALID_PATH", "无法解析目标路径。") from error
        for prefix in _SYSTEM_PREFIXES:
            try:
                target.relative_to(prefix)
            except ValueError:
                continue
            raise WorkspaceError("ACCESS_DENIED", f"禁止修改系统目录：{target}")
        for part in (*raw.parts, *target.parts):
            if part not in {"", "/", "."} and _is_blocked_name(part):
                raise WorkspaceError("ACCESS_DENIED", "该路径涉及受保护的敏感文件或目录。")
        return target

    def write_external(
        self,
        target: Path,
        content: str,
        checkpoint: Callable[[], None],
        *,
        expected_identity: tuple[int, int] | None = None,
        expected_digest: str | None = None,
    ) -> None:
        """Atomically write an elevated external file while preserving mode bits on replace."""
        data = content.encode("utf-8")
        if len(data) > _MAX_FILE_BYTES:
            raise WorkspaceError("TOO_LARGE", f"文件超过 {_MAX_FILE_BYTES} 字节上限。")
        existing_mode: int | None = None
        if expected_identity is not None and expected_digest is not None:
            current = self.snapshot_path(target, str(target))
            if current.identity != expected_identity or current.digest != expected_digest:
                raise WorkspaceError("FILE_CHANGED", "文件在审批后发生变化，已取消写入。")
            try:
                existing_mode = stat.S_IMODE(os.lstat(target).st_mode)
            except OSError:
                existing_mode = None
        target.parent.mkdir(parents=True, exist_ok=True)
        temp_path = target.parent / f".minicc-{secrets.token_hex(12)}.tmp"
        fd = -1
        try:
            mode = existing_mode if existing_mode is not None else 0o644
            fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, mode)
            view = memoryview(data)
            while view:
                checkpoint()
                view = view[os.write(fd, view) :]
            if existing_mode is not None:
                os.fchmod(fd, existing_mode)
            os.fsync(fd)
            os.close(fd)
            fd = -1
            checkpoint()
            os.replace(temp_path, target)
        except OSError as error:
            raise self._map_error(error, str(target)) from error
        finally:
            if fd >= 0:
                os.close(fd)
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def iter_readonly_files(self, base: Path, ro_root: Path, checkpoint: Callable[[], None] = lambda: None) -> Iterator[Path]:
        if not base.is_dir():
            return
        queue = [base]
        scanned = 0
        while queue and scanned < _MAX_SCAN_FILES:
            checkpoint()
            directory = queue.pop(0)
            try:
                entries = sorted(directory.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for entry in entries:
                checkpoint()
                scanned += 1
                if scanned > _MAX_SCAN_FILES:
                    return
                try:
                    rel = entry.relative_to(ro_root)
                except ValueError:
                    continue
                if any(_is_blocked_name(p) for p in rel.parts):
                    continue
                try:
                    mode = os.lstat(entry).st_mode
                except OSError:
                    continue
                if stat.S_ISLNK(mode):
                    continue
                if stat.S_ISDIR(mode) and entry.name not in _SKIP_DIRECTORIES:
                    queue.append(entry)
                elif stat.S_ISREG(mode):
                    yield entry

    @staticmethod
    def parts(path: str, *, allow_root: bool = False) -> tuple[str, ...]:
        if not isinstance(path, str) or "\x00" in path:
            raise WorkspaceError("INVALID_PATH", "路径格式无效。")
        normalized = path.replace("\\", "/")
        if normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
            raise WorkspaceError("INVALID_PATH", "只能访问工作区内的相对路径。")
        parts = tuple(part for part in normalized.split("/") if part not in {"", "."})
        if not allow_root and not parts:
            raise WorkspaceError("INVALID_PATH", "必须提供工作区内的文件路径。")
        if any(part == ".." for part in parts):
            raise WorkspaceError("INVALID_PATH", "路径不能离开工作区。")
        for part in parts:
            if _is_blocked_name(part):
                raise WorkspaceError("ACCESS_DENIED", "该工作区路径受保护。")
        return parts

    def display(self, parts: tuple[str, ...]) -> str:
        return "/".join(parts) or "."

    def _open_directory(self, parts: tuple[str, ...], *, create_missing: bool = False) -> int:
        try:
            fd = os.open(self.root, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
        except OSError as error:
            raise self._map_error(error, ".") from error
        try:
            for part in parts:
                if create_missing:
                    try:
                        os.mkdir(part, 0o755, dir_fd=fd)
                    except FileExistsError:
                        pass
                child = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except OSError as error:
            os.close(fd)
            raise self._map_error(error, self.display(parts)) from error
        except BaseException:
            os.close(fd)
            raise

    def _open_parent(self, parts: tuple[str, ...], *, create_missing: bool = False) -> tuple[int, str]:
        if not parts:
            raise WorkspaceError("INVALID_PATH", "需要文件路径。")
        return self._open_directory(parts[:-1], create_missing=create_missing), parts[-1]

    @staticmethod
    def _map_error(error: OSError, display: str) -> WorkspaceError:
        if isinstance(error, FileNotFoundError):
            return WorkspaceError("NOT_FOUND", f"工作区内找不到：{display}")
        if isinstance(error, PermissionError):
            return WorkspaceError("ACCESS_DENIED", f"无法访问工作区路径：{display}")
        if isinstance(error, (NotADirectoryError, IsADirectoryError)):
            return WorkspaceError("INVALID_TARGET", f"工作区目标不是有效文件：{display}")
        if getattr(error, "errno", None) == errno.ELOOP:
            return WorkspaceError("ACCESS_DENIED", "工作区工具不跟随符号链接。")
        return WorkspaceError("IO_ERROR", f"无法访问工作区路径：{display}")

    def snapshot(self, path: str) -> FileSnapshot:
        parts = self.parts(path)
        parent, leaf = self._open_parent(parts)
        try:
            return self._snapshot_at(parent, leaf, self.display(parts))
        finally:
            os.close(parent)

    def _snapshot_at(self, parent: int, leaf: str, display: str | None = None) -> FileSnapshot:
        fd = -1
        try:
            fd = os.open(leaf, os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK, dir_fd=parent)
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode):
                raise WorkspaceError("INVALID_TARGET", "工作区工具只读取普通文件。")
            if metadata.st_size > _MAX_FILE_BYTES:
                raise WorkspaceError("TOO_LARGE", f"文件超过 {_MAX_FILE_BYTES} 字节上限。")
            chunks: list[bytes] = []
            total = 0
            while chunk := os.read(fd, _READ_CHUNK):
                total += len(chunk)
                if total > _MAX_FILE_BYTES:
                    raise WorkspaceError("TOO_LARGE", f"文件超过 {_MAX_FILE_BYTES} 字节上限。")
                chunks.append(chunk)
            data = b"".join(chunks)
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as error:
                raise WorkspaceError("NOT_TEXT", "文件不是 UTF-8 文本。") from error
            return FileSnapshot(text, (metadata.st_dev, metadata.st_ino), hashlib.sha256(data).hexdigest())
        except OSError as error:
            raise self._map_error(error, display or leaf) from error
        finally:
            if fd >= 0:
                os.close(fd)

    def is_file(self, path: str) -> bool:
        parts = self.parts(path)
        parent, leaf = self._open_parent(parts)
        try:
            metadata = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        except OSError as error:
            raise self._map_error(error, self.display(parts)) from error
        finally:
            os.close(parent)
        if stat.S_ISLNK(metadata.st_mode):
            raise WorkspaceError("ACCESS_DENIED", "工作区工具不跟随符号链接。")
        return stat.S_ISREG(metadata.st_mode)

    def create(self, path: str, content: str, checkpoint: Callable[[], None]) -> None:
        parts = self.parts(path)
        parent, leaf = self._open_parent(parts, create_missing=True)
        try:
            self._publish(parent, leaf, content, checkpoint, replace=False)
        finally:
            os.close(parent)

    def replace(
        self,
        path: str,
        content: str,
        expected_identity: tuple[int, int],
        expected_digest: str,
        checkpoint: Callable[[], None],
    ) -> None:
        parts = self.parts(path)
        parent, leaf = self._open_parent(parts)
        try:
            current = self.snapshot(path)
            if current.identity != expected_identity or current.digest != expected_digest:
                raise WorkspaceError("FILE_CHANGED", "文件在审批后发生变化，已取消写入。")
            self._publish(
                parent, leaf, content, checkpoint, replace=True,
                expected_identity=expected_identity, expected_digest=expected_digest,
            )
        finally:
            os.close(parent)

    def _rollback_swap(
        self, parent: int, temporary: str, leaf: str, staged_identity: tuple[int, int], staged_digest: str,
    ) -> bool:
        """Attempt to swap back original file on race conflict; return True if temporary must be preserved."""
        try:
            current = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != staged_identity:
                return True
            _exchange(parent, temporary, leaf)
            rolled_back = self._snapshot_at(parent, temporary)
            return rolled_back.identity != staged_identity or rolled_back.digest != staged_digest
        except (OSError, WorkspaceError):
            return True

    def _publish(
        self,
        parent: int,
        leaf: str,
        content: str,
        checkpoint: Callable[[], None],
        *,
        replace: bool,
        expected_identity: tuple[int, int] | None = None,
        expected_digest: str | None = None,
    ) -> None:
        data = content.encode("utf-8")
        if len(data) > _MAX_FILE_BYTES:
            raise WorkspaceError("TOO_LARGE", f"文件超过 {_MAX_FILE_BYTES} 字节上限。")
        temporary = f".minicc-{secrets.token_hex(12)}.tmp"
        fd = -1
        preserve_temporary = False
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, 0o600, dir_fd=parent)
            view = memoryview(data)
            while view:
                checkpoint()
                view = view[os.write(fd, view) :]
            os.fsync(fd)
            staged_meta = os.fstat(fd)
            staged_id = (staged_meta.st_dev, staged_meta.st_ino)
            staged_digest = hashlib.sha256(data).hexdigest()
            os.close(fd)
            fd = -1
            checkpoint()
            if replace:
                _exchange(parent, temporary, leaf)
                try:
                    previous = self._snapshot_at(parent, temporary)
                except WorkspaceError:
                    previous = None
                if previous is None or previous.identity != expected_identity or previous.digest != expected_digest:
                    preserve_temporary = self._rollback_swap(parent, temporary, leaf, staged_id, staged_digest)
                    detail = "文件在审批后发生变化，已取消写入。"
                    if preserve_temporary:
                        detail += f" 原文件副本保留在 {temporary}。"
                    raise WorkspaceError("FILE_CHANGED", detail)
            else:
                os.link(temporary, leaf, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                os.unlink(temporary, dir_fd=parent)
        except FileExistsError as error:
            raise WorkspaceError("ALREADY_EXISTS", "目标文件已存在。") from error
        except OSError as error:
            raise self._map_error(error, leaf) from error
        finally:
            if fd >= 0:
                os.close(fd)
            if not preserve_temporary:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except OSError:
                    pass

    def files(self, base: str = "", checkpoint: Callable[[], None] = lambda: None) -> Iterator[str]:
        queue = [self.parts(base, allow_root=True)]
        scanned = 0
        while queue and scanned < _MAX_SCAN_FILES:
            checkpoint()
            directory = queue.pop(0)
            fd = self._open_directory(directory)
            try:
                for name in sorted(os.listdir(fd)):
                    checkpoint()
                    scanned += 1
                    if scanned > _MAX_SCAN_FILES:
                        break
                    child = (*directory, name)
                    try:
                        self.parts(self.display(child))
                        mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                    except (OSError, WorkspaceError):
                        continue
                    if stat.S_ISDIR(mode) and name not in _SKIP_DIRECTORIES:
                        queue.append(child)
                    elif stat.S_ISREG(mode):
                        yield self.display(child)
            finally:
                os.close(fd)


def _exchange(parent: int, left: str, right: str) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameatx_np if sys.platform == "darwin" else (libc.renameat2 if sys.platform.startswith("linux") else None)
    except AttributeError:
        rename = None
    if rename is None:
        raise WorkspaceError("ATOMIC_REPLACE_UNAVAILABLE", "当前平台不支持安全的原子文件交换。")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(left), parent, os.fsencode(right), 0x00000002) != 0:
        err = ctypes.get_errno()
        if err in {errno.ENOTSUP, errno.EINVAL, errno.ENOSYS}:
            raise WorkspaceError("ATOMIC_REPLACE_UNAVAILABLE", "当前文件系统不支持安全的原子文件交换。")
        raise OSError(err, os.strerror(err), right)
