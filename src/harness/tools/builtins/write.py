"""Create or replace a workspace text file after explicit approval."""

from collections.abc import Callable

from src.harness.permission.workspace import Workspace, WorkspaceError, diff_preview
from src.harness.tools.base import ApprovalAction, ApprovalSpec, BaseTool, ToolFailure


class WriteTool(BaseTool):
    name = "write"
    description = "Create or replace text files in the workspace. Default permission mode requires approval."
    requires_approval = True
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "content": {"type": "string", "maxLength": 1_048_576},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    }

    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        raise ToolFailure("APPROVAL_REQUIRED", "write 需要先经用户批准。")

    def approval(self, arguments: dict, checkpoint: Callable[[], None]) -> ApprovalAction:
        path, content = arguments["path"], arguments["content"]
        checkpoint()
        baseline = None
        try:
            baseline = self.workspace.snapshot(path)
        except WorkspaceError as error:
            if error.code != "NOT_FOUND":
                raise ToolFailure(error.code, str(error)) from error
        if baseline is not None and baseline.text == content:
            raise ToolFailure("UNCHANGED", "文件内容没有变化。")
        try:
            preview = diff_preview("" if baseline is None else baseline.text, content, path, "写入")
        except WorkspaceError as error:
            raise ToolFailure(error.code, str(error)) from error

        def run(cp: Callable[[], None]) -> str:
            try:
                if baseline is None:
                    self.workspace.create(path, content, cp)
                    return f"Created {path}."
                self.workspace.replace(path, content, baseline.identity, baseline.digest, cp)
                return f"Updated {path}."
            except WorkspaceError as error:
                raise ToolFailure(error.code, str(error)) from error

        return ApprovalSpec(preview=preview, run=run)
