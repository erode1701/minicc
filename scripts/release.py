"""Versioned release builder and manager for MiniCC Harness.

All exported artifacts live under `<repo>/releases/v<version>/`, with
`<repo>/releases/current` pointing to the active version and an optional
global symlink at `~/.local/bin/minicc`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
RELEASES_DIR = REPO_ROOT / "releases"
CURRENT_LINK = RELEASES_DIR / "current"
GLOBAL_BIN_LINK = Path.home() / ".local" / "bin" / "minicc"
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_VERSION_LINE_RE = re.compile(r'^(version\s*=\s*")([^"]+)(")', re.MULTILINE)


def _normalize_version(raw: str) -> str:
    version = raw.strip().lstrip("vV")
    if not _SEMVER_RE.match(version):
        raise ValueError(f"无效版本号 '{raw}'，请使用语义化版本如 0.1.0")
    return version


def _read_pyproject_version() -> str:
    text = PYPROJECT_PATH.read_text(encoding="utf-8")
    match = _VERSION_LINE_RE.search(text)
    if not match:
        raise RuntimeError(f"无法在 {PYPROJECT_PATH} 中找到 version 字段")
    return match.group(2)


def _write_pyproject_version(version: str) -> None:
    text = PYPROJECT_PATH.read_text(encoding="utf-8")
    updated, count = _VERSION_LINE_RE.subn(rf'\g<1>{version}\g<3>', text, count=1)
    if count != 1:
        raise RuntimeError(f"无法更新 {PYPROJECT_PATH} 中的 version 字段")
    if updated != text:
        PYPROJECT_PATH.write_text(updated, encoding="utf-8")


def _run(cmd: list[str], *, cwd: Path = REPO_ROOT) -> str:
    proc = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"命令执行失败 ({' '.join(cmd)}):\n{detail}")
    return proc.stdout.strip()


def _git_metadata() -> tuple[str, bool]:
    try:
        commit = _run(["git", "rev-parse", "--short", "HEAD"])
        dirty = bool(_run(["git", "status", "--porcelain"]))
        return commit, dirty
    except RuntimeError:
        return "unknown", True


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_symlink(link_path: Path, target: Path | str) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    os.symlink(str(target), tmp_link)
    os.replace(tmp_link, link_path)


def _ensure_global_link() -> None:
    target = CURRENT_LINK / "minicc"
    _atomic_symlink(GLOBAL_BIN_LINK, target)


def _write_launcher(release_dir: Path, commit: str, dirty: bool) -> Path:
    launcher = release_dir / "minicc"
    commit_label = f"{commit}-dirty" if dirty else commit
    content = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'SOURCE="${BASH_SOURCE[0]}"\n'
        'while [ -L "$SOURCE" ]; do\n'
        '  DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"\n'
        '  SOURCE="$(readlink "$SOURCE")"\n'
        '  [[ "$SOURCE" != /* ]] && SOURCE="$DIR/$SOURCE"\n'
        "done\n"
        'SCRIPT_DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"\n'
        f'export MINICC_BUILD_COMMIT="{commit_label}"\n'
        f'if [ -z "${{MINICC_MODELS_CONFIG:-}}" ] && [ ! -f "$HOME/.minicc/models.json" ] && [ -f "{REPO_ROOT / "models.json"}" ]; then\n'
        f'  export MINICC_MODELS_CONFIG="{REPO_ROOT / "models.json"}"\n'
        'fi\n'
        'exec "$SCRIPT_DIR/venv/bin/minicc" "$@"\n'
    )
    launcher.write_text(content, encoding="utf-8")
    launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return launcher


def _remove_dir(path: Path) -> None:
    if not path.exists():
        return
    # Rename aside first so partial cleanup never leaves a broken release dir.
    trash = path.parent / f".removing-{path.name}-{os.getpid()}"
    if trash.exists():
        shutil.rmtree(trash, ignore_errors=True)
    path.rename(trash)
    for _ in range(3):
        try:
            shutil.rmtree(trash)
            return
        except OSError:
            continue
    shutil.rmtree(trash, ignore_errors=True)


def _git_tag_exists(tag: str) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
    )
    return proc.returncode == 0


def _cmd_build(args: argparse.Namespace) -> int:
    uv_bin = shutil.which("uv")
    if not uv_bin:
        raise RuntimeError("未找到 uv，请先安装 uv 或确认 PATH 配置。")

    version = _normalize_version(args.version) if args.version else _read_pyproject_version()
    _write_pyproject_version(version)

    if not args.skip_verify:
        verify_cmd = [sys.executable, str(REPO_ROOT / "scripts" / "verify_repo.py")]
        if not args.full_verify:
            verify_cmd.append("--skip-suites")
        print(f"[1/4] 运行仓库门禁: {' '.join(verify_cmd)}")
        _run(verify_cmd)

    release_tag = f"v{version}"
    release_dir = RELEASES_DIR / release_tag
    if release_dir.exists():
        if _git_tag_exists(release_tag) and not args.force:
            raise RuntimeError(
                f"版本 {release_tag} 已打 Git Tag 封版，禁止覆盖。请递增 --version（或显式添加 --force）。"
            )
        print(f"原地覆盖未封版目录 {release_dir} ...")
        _remove_dir(release_dir)
    release_dir.mkdir(parents=True, exist_ok=True)

    print(f"[2/4] 构建 Wheel 到 {release_dir} ...")
    _run([uv_bin, "build", "--wheel", "--out-dir", str(release_dir)])
    wheels = sorted(release_dir.glob("*.whl"))
    if len(wheels) != 1:
        raise RuntimeError(f"预期产出 1 个 .whl 文件，实际找到 {len(wheels)} 个")
    wheel_path = wheels[0]

    venv_dir = release_dir / "venv"
    venv_python = venv_dir / "bin" / "python"
    print(f"[3/4] 安装独立隔离运行环境 {venv_dir} ...")
    _run([uv_bin, "venv", "--python", sys.executable, str(venv_dir)])
    _run([uv_bin, "pip", "install", "--python", str(venv_python), str(wheel_path)])

    commit, dirty = _git_metadata()
    launcher = _write_launcher(release_dir, commit, dirty)
    manifest = {
        "name": "minicc-harness",
        "version": version,
        "tag": release_tag,
        "wheel": wheel_path.name,
        "wheel_sha256": _sha256(wheel_path),
        "git_commit": commit,
        "git_dirty": dirty,
        "python": sys.version.split()[0],
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    (release_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    print(f"[4/4] 激活当前版本 {release_tag} ...")
    _atomic_symlink(CURRENT_LINK, release_tag)
    if not args.no_link:
        _ensure_global_link()

    print(f"\n导出完成: {release_dir}")
    print(f"  Wheel:    {wheel_path}")
    print(f"  Launcher: {launcher}")
    print(f"  Current:  {CURRENT_LINK} -> {release_tag}")
    if not args.no_link:
        print(f"  Global:   {GLOBAL_BIN_LINK} -> {CURRENT_LINK / 'minicc'}")
    return 0


def _active_tag() -> str | None:
    if CURRENT_LINK.is_symlink():
        return Path(os.readlink(CURRENT_LINK)).name
    return None


def _cmd_list(_args: argparse.Namespace) -> int:
    if not RELEASES_DIR.is_dir():
        print("尚无已导出的版本（releases/ 目录不存在）。")
        return 0
    active = _active_tag()
    entries: list[tuple[str, dict[str, object]]] = []
    for child in sorted(RELEASES_DIR.iterdir()):
        manifest_path = child / "manifest.json"
        if child.is_dir() and not child.is_symlink() and manifest_path.is_file():
            entries.append((child.name, json.loads(manifest_path.read_text(encoding="utf-8"))))
    if not entries:
        print("尚无已导出的版本。")
        return 0

    print(f"{'':2} {'VERSION':<12} {'COMMIT':<14} {'BUILT_AT':<26} {'WHEEL'}")
    for tag, info in entries:
        mark = "*" if tag == active else " "
        commit = str(info.get("git_commit", "unknown"))
        if info.get("git_dirty"):
            commit += "-dirty"
        built_at = str(info.get("built_at", ""))
        wheel = str(info.get("wheel", ""))
        print(f"{mark:2} {tag:<12} {commit:<14} {built_at:<26} {wheel}")
    return 0


def _cmd_use(args: argparse.Namespace) -> int:
    version = _normalize_version(args.version)
    tag = f"v{version}"
    target_dir = RELEASES_DIR / tag
    if not (target_dir / "minicc").is_file():
        raise RuntimeError(f"版本 {tag} 不存在或不完整（缺少 {target_dir / 'minicc'}）")
    _atomic_symlink(CURRENT_LINK, tag)
    if not args.no_link:
        _ensure_global_link()
    print(f"已切换当前激活版本为 {tag} ({CURRENT_LINK} -> {tag})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="MiniCC 版本化构建与发布管理工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="构建并导出新版本到 releases/v<version>/")
    p_build.add_argument("--version", help="指定语义化版本号（如 0.1.0）；默认读取 pyproject.toml")
    p_build.add_argument("--force", action="store_true", help="允许覆盖同版本号目录")
    p_build.add_argument("--full-verify", action="store_true", help="构建前运行完整仓库门禁（含单测与评测）")
    p_build.add_argument("--skip-verify", action="store_true", help="跳过构建前门禁检查")
    p_build.add_argument("--no-link", action="store_true", help="不创建/更新 ~/.local/bin/minicc 全局软链接")
    p_build.set_defaults(func=_cmd_build)

    p_list = sub.add_parser("list", help="列出所有已导出版本")
    p_list.set_defaults(func=_cmd_list)

    p_use = sub.add_parser("use", help="切换当前激活版本")
    p_use.add_argument("version", help="目标版本号（如 0.1.0 或 v0.1.0）")
    p_use.add_argument("--no-link", action="store_true", help="不更新 ~/.local/bin/minicc 软链接")
    p_use.set_defaults(func=_cmd_use)

    args = parser.parse_args()
    try:
        return args.func(args)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
