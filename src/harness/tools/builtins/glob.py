"""Find workspace files by a bounded glob pattern."""

from collections.abc import Callable

from src.harness.permission.workspace import Workspace, WorkspaceError, glob_matches
from src.harness.tools.base import BaseTool, ToolFailure


class GlobTool(BaseTool):
    name = "glob"
    description = "Find files by glob."
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "minLength": 1, "maxLength": 4096},
            "path": {"type": "string", "maxLength": 4096, "default": "."},
        },
        "required": ["pattern"],
        "additionalProperties": False,
    }

    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        pattern = arguments["pattern"].replace("\\", "/")
        if pattern.startswith("/") or ".." in pattern.split("/"):
            raise ToolFailure("INVALID_PATTERN", "glob 只能匹配工作区内的相对路径。")
        base = arguments.get("path", ".")
        try:
            ro_target = self.workspace.resolve_readonly(base)
            if ro_target is not None:
                ro_root = next(r for r in self.workspace.readonly_roots if ro_target.is_relative_to(r))
                results = []
                for entry in self.workspace.iter_readonly_files(ro_target, ro_root, checkpoint):
                    rel = entry.relative_to(ro_target).as_posix()
                    if glob_matches(rel, (), pattern):
                        results.append(str(entry))
            else:
                base_parts = self.workspace.parts(base, allow_root=True)
                results = [c for c in self.workspace.files(base, checkpoint) if glob_matches(c, base_parts, pattern)]
        except WorkspaceError as error:
            raise ToolFailure(error.code, str(error)) from error
        if not results:
            return "没有匹配的工作区文件。"
        text = "\n".join(results[:500])
        return text + ("\n[结果已限制为前 500 条。]" if len(results) > 500 else "")
