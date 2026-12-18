"""Replace one exact, unique text span after explicit approval."""

from collections.abc import Callable

from src.harness.permission.workspace import Workspace, WorkspaceError, diff_preview
from src.harness.tools.base import ApprovalAction, ApprovalSpec, BaseTool, ToolFailure


class EditTool(BaseTool):
    name = "edit"
    description = "Replace one exact text span in a workspace file. Default permission mode requires approval."
    requires_approval = True
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "old_text": {"type": "string", "minLength": 1, "maxLength": 200_000},
            "new_text": {"type": "string", "maxLength": 200_000},
        },
        "required": ["path", "old_text", "new_text"],
        "additionalProperties": False,
    }

    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        raise ToolFailure("APPROVAL_REQUIRED", "edit 需要先经用户批准。")

    def approval(self, arguments: dict, checkpoint: Callable[[], None]) -> ApprovalAction:
        path, old, new = arguments["path"], arguments["old_text"], arguments["new_text"]
        if not old.strip() or old == new:
            raise ToolFailure("INVALID_ARGUMENTS", "old_text 不能为空，且新旧文本必须不同。")
        try:
            checkpoint()
            baseline = self.workspace.snapshot(path)
        except WorkspaceError as error:
            raise ToolFailure(error.code, str(error)) from error
        first = baseline.text.find(old)
        if first < 0 or baseline.text.find(old, first + 1) >= 0:
            raise ToolFailure("EDIT_NOT_UNIQUE", "old_text 必须在文件中恰好出现一次。")
        updated = baseline.text[:first] + new + baseline.text[first + len(old) :]
        try:
            preview = diff_preview(baseline.text, updated, path, "编辑")
        except WorkspaceError as error:
            raise ToolFailure(error.code, str(error)) from error

        def run(cp: Callable[[], None]) -> str:
            try:
                self.workspace.replace(path, updated, baseline.identity, baseline.digest, cp)
            except WorkspaceError as error:
                raise ToolFailure(error.code, str(error)) from error
            return f"Updated {path}."

        return ApprovalSpec(preview=preview, run=run)
