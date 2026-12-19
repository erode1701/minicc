"""Model-facing tools for searching, installing, managing (enable/disable/uninstall), and loading Skills."""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path

from src.harness.skills.marketplace import SkillsCatalogClient
from src.harness.skills.registry import SkillRegistry
from src.harness.tools.base import ApprovalAction, ApprovalSpec, BaseTool, ToolFailure

_MAX_SKILL_BODY_CHARS = 7_000
_MAX_SKILL_RESOURCE_CHARS = 7_200


def _is_local_skill_source(skill_id: str) -> bool:
    return skill_id.startswith(("local:", "/", "./", "../", "~/"))


class SearchSkillsTool(BaseTool):
    name = "search_skills"
    description = (
        "Search Skills either in the online catalog (source='catalog') "
        "or in MiniCC's local installed Skills library (source='local')."
    )
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 300},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            "source": {"type": "string", "enum": ["catalog", "local"]},
        },
        "required": ["query"],
        "additionalProperties": False,
    }

    def __init__(self, catalog: SkillsCatalogClient, registry: SkillRegistry | None = None) -> None:
        self.catalog = catalog
        self.registry = registry

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        checkpoint()
        source = str(arguments.get("source") or "catalog").strip().casefold()
        query = str(arguments.get("query") or "")
        limit = int(arguments.get("limit", 5))

        if source == "local":
            if self.registry is None:
                raise ToolFailure("SKILL_SEARCH_FAILED", "Local Skill registry is not configured.")
            hits = self.registry.discover_local(query, limit=limit)
            checkpoint()
            return json.dumps(
                [
                    {
                        "name": s.name,
                        "description": s.description,
                        "source": s.source,
                        "enabled": s.enabled,
                        "tags": list(s.tags),
                    }
                    for s in hits
                ],
                ensure_ascii=False,
            )

        try:
            results = self.catalog.search(query, limit=min(limit, 10))
        except (OSError, RuntimeError, ValueError) as error:
            raise ToolFailure("SKILL_SEARCH_FAILED", str(error)[:400]) from error
        checkpoint()
        if not results:
            return "没有找到匹配的 Skill。可以换一种能力描述重新搜索。"
        return json.dumps(
            [
                {
                    "id": r.id,
                    "name": r.name,
                    "description": r.description,
                    "source": r.source,
                    "verified_publisher": r.verified,
                    "url": r.url,
                }
                for r in results
            ],
            ensure_ascii=False,
        )


class InstallSkillTool(BaseTool):
    name = "install_skill"
    description = (
        "Install a Skill from skillmd.com ID, github:owner/repo[/path][@ref], GitHub HTTPS URL, "
        "or local directory path into MiniCC's Skill library."
    )
    requires_approval = True
    read_only = False
    parameters = {
        "type": "object",
        "properties": {"skill_id": {"type": "string", "minLength": 2, "maxLength": 256}},
        "required": ["skill_id"],
        "additionalProperties": False,
    }

    def __init__(self, catalog: SkillsCatalogClient, registry: SkillRegistry) -> None:
        self.catalog = catalog
        self.registry = registry

    def approval(self, arguments: dict, checkpoint: Callable[[], None]) -> ApprovalAction:
        checkpoint()
        skill_id = arguments["skill_id"].strip()
        if _is_local_skill_source(skill_id):
            origin = "本地目录"
        elif skill_id.startswith(("github:", "https://github.com/")):
            origin = "GitHub HTTPS 仓库"
        else:
            origin = "公开目录 skillmd.com"
        preview = f"从{origin}获取并安装 Skill：{skill_id}\n目标目录：{self.registry.skills_root}"
        return ApprovalSpec(preview=preview, run=lambda cp: self.execute({"skill_id": skill_id}, cp))

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        checkpoint()
        skill_id = arguments["skill_id"].strip()
        try:
            if _is_local_skill_source(skill_id):
                raw_path = skill_id[len("local:") :] if skill_id.startswith("local:") else skill_id
                skill = self.registry.import_local(Path(raw_path))
            else:
                files = self.catalog.fetch(skill_id)
                checkpoint()
                skill = self.registry.install_package(skill_id, files)
        except FileExistsError as error:
            raise ToolFailure("SKILL_ALREADY_INSTALLED", str(error)) from error
        except (OSError, RuntimeError, ValueError) as error:
            raise ToolFailure("SKILL_INSTALL_FAILED", str(error)[:400]) from error
        checkpoint()
        return f"已安装 {skill.name}（来源：{skill.source}）并注册到 MiniCC。现在可以调用 load_skill 读取它的指令。"


class ManageSkillTool(BaseTool):
    name = "manage_skill"
    description = (
        "List, enable, disable, or uninstall local Skills. "
        "Omit name (or pass 'all') with enable/disable to toggle the global Skills switch."
    )
    requires_approval = False
    read_only = False
    parameters = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "enable", "disable", "uninstall"]},
            "name": {"type": "string", "minLength": 1, "maxLength": 128},
        },
        "required": ["action"],
        "additionalProperties": False,
    }

    def __init__(self, registry: SkillRegistry) -> None:
        self.registry = registry

    def approval(self, arguments: dict, checkpoint: Callable[[], None]) -> ApprovalAction | None:
        checkpoint()
        if arguments.get("action") != "uninstall":
            return None
        name = str(arguments.get("name") or "").strip()
        if not name:
            return None
        preview = f"卸载已安装 Skill：{name}\n目录：{self.registry.skills_root}"
        return ApprovalSpec(preview=preview, run=lambda cp: self.execute(arguments, cp))

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        checkpoint()
        action = str(arguments["action"]).strip().casefold()
        name = str(arguments.get("name") or "").strip()

        if action == "list":
            items = [
                {
                    "name": s.name,
                    "enabled": s.enabled,
                    "source": s.source,
                    "description": s.description,
                }
                for s in self.registry.all_skills()
            ]
            return json.dumps({"global_enabled": self.registry.enabled, "skills": items}, ensure_ascii=False)

        if action in {"enable", "disable"}:
            target = action == "enable"
            if not name or name.casefold() in {"all", "*"}:
                if not self.registry.set_enabled(target):
                    raise ToolFailure("SKILL_TOGGLE_FAILED", "skills.enabled=false，无法开启全局 Skills。")
                return f"已{'开启' if target else '关闭'}全局 Skills 开关。"
            ok = self.registry.enable(name) if target else self.registry.disable(name)
            if not ok:
                raise ToolFailure("SKILL_NOT_FOUND", f"未找到 Skill：{name}")
            return f"已{'开启' if target else '关闭'} Skill：{name}。"

        if action == "uninstall":
            if not name:
                raise ToolFailure("SKILL_NAME_REQUIRED", "卸载 Skill 必须提供 name。")
            try:
                ok = self.registry.uninstall(name)
            except (OSError, ValueError) as error:
                raise ToolFailure("SKILL_UNINSTALL_FAILED", str(error)[:400]) from error
            if not ok:
                raise ToolFailure("SKILL_NOT_FOUND", f"未找到 Skill：{name}")
            return f"已卸载 Skill：{name}。"

        raise ToolFailure("INVALID_ACTION", f"不支持的操作：{action}")


class LoadSkillTool(BaseTool):
    name = "load_skill"
    description = (
        "Load the full instructions for a skill from the available skills catalog. "
        "Use file_path to read a referenced text file inside that skill package when needed."
    )
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "description": "Exact skill name from the available skills catalog."},
            "file_path": {"type": "string", "minLength": 1, "description": "Optional relative path inside the skill package."},
        },
        "required": ["name"],
        "additionalProperties": False,
    }

    def __init__(self, registry: SkillRegistry) -> None:
        self.registry = registry

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        checkpoint()
        try:
            skill = self.registry.load(arguments["name"], resource_path=arguments.get("file_path"))
        except (OSError, RuntimeError, ValueError) as error:
            raise ToolFailure("SKILL_RESOURCE_DENIED", str(error)) from error
        checkpoint()
        if skill is None or skill.content is None:
            raise ToolFailure("SKILL_NOT_AVAILABLE", "Skill does not exist, is disabled, or cannot be invoked by the model.")
        if file_path := arguments.get("file_path"):
            body = skill.content
            if len(body) > _MAX_SKILL_RESOURCE_CHARS:
                body = body[:_MAX_SKILL_RESOURCE_CHARS] + "\n[...Skill 资源内容已按预算截断...]"
            return f'<skill_resource name="{skill.name}" path="{file_path}">\n{body}\n</skill_resource>'

        body = skill.content
        if len(body) > _MAX_SKILL_BODY_CHARS:
            body = body[:_MAX_SKILL_BODY_CHARS] + "\n[Instruction text truncated. Load a referenced resource by file_path if needed.]"
        resources = self.registry.list_resources(skill.name)
        if resources:
            res_lines = "\n".join(f"- {rel}" for rel in resources[:64])
            res_block = (
                f"{res_lines}\n"
                "Load any readable text file above with load_skill(name, file_path='relative/path')."
            )
        else:
            res_block = (
                "If these instructions reference files under references/, assets/, or scripts/, "
                "load readable text with load_skill(name, file_path='relative/path')."
            )
        return (
            f'<skill_content name="{skill.name}" dir="{skill.path.parent}">\n<skill_instructions>\n{body}\n</skill_instructions>\n'
            f"<skill_resources>\n{res_block}\n</skill_resources>\n</skill_content>"
        )
