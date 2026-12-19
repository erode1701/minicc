"""Built-in tool collection and its default registry."""

from pathlib import Path

from src.harness.permission.workspace import Workspace
from src.harness.tools.builtins.bash import BashTool
from src.harness.tools.builtins.edit import EditTool
from src.harness.tools.builtins.glob import GlobTool
from src.harness.tools.builtins.grep import GrepTool
from src.harness.tools.builtins.read import ReadTool
from src.harness.tools.builtins.tool_search import ToolSearchTool
from src.harness.tools.builtins.web import WebFetchTool, WebSearchTool
from src.harness.tools.builtins.write import WriteTool
from src.harness.tools.registry import ToolRegistry


def create_builtin_registry(
    root: Path,
    *,
    use_sandbox: bool = True,
    readonly_roots: tuple[Path, ...] = (),
) -> ToolRegistry:
    workspace = Workspace(root, readonly_roots=readonly_roots)
    registry = ToolRegistry()
    for tool in (ReadTool(workspace), WriteTool(workspace), EditTool(workspace)):
        registry.register(tool)
    registry.register(ToolSearchTool(registry))
    for tool in (BashTool(workspace.root, use_sandbox=use_sandbox), GlobTool(workspace), GrepTool(workspace), WebSearchTool(), WebFetchTool()):
        registry.register(tool)
    return registry
