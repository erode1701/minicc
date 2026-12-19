"""Search bounded UTF-8 workspace files with a regular expression."""

from collections.abc import Callable
import regex

from src.harness.permission.workspace import Workspace, WorkspaceError, glob_matches
from src.harness.tools.base import BaseTool, ToolFailure


class GrepTool(BaseTool):
    name = "grep"
    description = "Search files by regex."
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "minLength": 1, "maxLength": 4096},
            "path": {"type": "string", "maxLength": 4096, "default": "."},
            "glob": {"type": "string", "maxLength": 4096},
        },
        "required": ["pattern"],
        "additionalProperties": False,
    }

    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        try:
            pattern = regex.compile(arguments["pattern"])
        except regex.error as error:
            raise ToolFailure("INVALID_PATTERN", f"正则表达式无效：{error.msg}") from error
        base = arguments.get("path", ".")
        glob_pat = arguments.get("glob")
        if glob_pat and (glob_pat.startswith("/") or ".." in glob_pat.replace("\\", "/").split("/")):
            raise ToolFailure("INVALID_PATTERN", "glob 只能匹配工作区内的相对路径。")
        try:
            ro_target = self.workspace.resolve_readonly(base)
            if ro_target is not None:
                ro_root = next(r for r in self.workspace.readonly_roots if ro_target.is_relative_to(r))
                candidates: list[tuple[str, object]] = (
                    [(str(ro_target), ro_target)]
                    if ro_target.is_file()
                    else [(str(e), e) for e in self.workspace.iter_readonly_files(ro_target, ro_root, checkpoint)]
                )
                base_parts: tuple[str, ...] = ()
            else:
                base_parts = self.workspace.parts(base, allow_root=True)
                ws_candidates = [base] if (base != "." and self.workspace.is_file(base)) else list(self.workspace.files(base, checkpoint))
                candidates = [(p, None) for p in ws_candidates]
            matches: list[str] = []
            scanned_bytes = total_chars = 0
            for path, ro_path in candidates:
                checkpoint()
                if glob_pat and not glob_matches(path, base_parts, glob_pat):
                    continue
                try:
                    text = (
                        self.workspace.snapshot_path(ro_path, path).text  # type: ignore[arg-type]
                        if ro_path is not None
                        else self.workspace.snapshot(path).text
                    )
                except WorkspaceError as error:
                    if error.code in {"NOT_TEXT", "TOO_LARGE"}:
                        continue
                    raise
                scanned_bytes += len(text.encode("utf-8"))
                if scanned_bytes > 8 * 1024 * 1024:
                    return ("\n".join(matches) + "\n[扫描达到 8 MiB 上限。]") if matches else "扫描达到 8 MiB 上限，未找到匹配文本。"
                for line_no, line in enumerate(text.splitlines(), 1):
                    checkpoint()
                    try:
                        matched = pattern.search(line, timeout=0.05)
                    except TimeoutError as error:
                        raise ToolFailure("REGEX_TIMEOUT", "正则表达式匹配超时，请简化表达式或缩小搜索范围。") from error
                    if matched:
                        entry = f"{path}:{line_no}: {line[:1_000]}"
                        if total_chars + len(entry) > 7_500:
                            return "\n".join(matches) + "\n[结果达到 7,500 字符上限。]"
                        matches.append(entry)
                        total_chars += len(entry)
                        if len(matches) >= 100:
                            return "\n".join(matches) + "\n[结果已限制为前 100 条。]"
            return "\n".join(matches) if matches else "没有找到匹配文本。"
        except WorkspaceError as error:
            if error.code in {"NOT_TEXT", "TOO_LARGE"}:
                return "没有找到匹配文本。"
            raise ToolFailure(error.code, str(error)) from error
