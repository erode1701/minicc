"""Model-facing discovery, installer, and loader tools for Skill instructions and package resources."""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path

from src.harness.skills.marketplace import SkillsCatalogClient, parse_github_spec
from src.harness.skills.registry import SkillRegistry
from src.harness.tools.base import ApprovalAction, ApprovalSpec, BaseTool, ToolFailure

_MAX_SKILL_BODY_CHARS = 7_000
_MAX_SKILL_RESOURCE_CHARS = 7_200


class SearchSkillsTool(BaseTool):
    name = "search_skills"
    description = (
        "Search Skills either in the online Skills catalog (source='catalog') "
        "or in MiniCC's local installed Skills library (source='local')."
    )
    read_only = True
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 300},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            "source": {"type": "string", "enum": ["catalog", "local"]},
            "category": {"type": "string", "maxLength": 64},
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
        category = arguments.get("category")

        if source == "local":
            if self.registry is None:
                raise ToolFailure("SKILL_SEARCH_FAILED", "Local Skill registry is not configured.")
            try:
                local_hits = self.registry.discover_local(query, category=category, limit=limit)
            except (OSError, RuntimeError, ValueError) as error:
                raise ToolFailure("SKILL_SEARCH_FAILED", str(error)[:400]) from error
            checkpoint()
            if not local_hits:
                return "[]"
            return json.dumps(
                [
                    {
                        "id": s.id,
                        "name": s.name,
                        "description": s.description,
                        "source": s.source,
                        "category": s.category,
                        "tags": list(s.tags),
                        "version": s.version,
                    }
                    for s in local_hits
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
                    "compatible_agents": r.agents,
                    "category": r.category,
                    "average_rating": r.avg_rating,
                    "rating_count": r.rating_count,
                    "url": r.url,
                }
                for r in results
            ],
            ensure_ascii=False,
        )


def _is_local_skill_source(skill_id: str) -> bool:
    return skill_id.startswith(("local:", "/", "./", "../", "~/"))


class InstallSkillTool(BaseTool):
    name = "install_skill"
    description = (
        "Download or import a Skill (skillmd.com ID, github:owner/repo/path[@ref], GitHub URL, "
        "or local directory path) into MiniCC's private Skill library and register it."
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
        self.catalog, self.registry = catalog, registry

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
                source_kind = "github" if parse_github_spec(skill_id) is not None else "catalog"
                skill = self.registry.install_package(skill_id, files, source_kind=source_kind)
        except FileExistsError as error:
            raise ToolFailure("SKILL_ALREADY_INSTALLED", str(error)) from error
        except (OSError, RuntimeError, ValueError) as error:
            raise ToolFailure("SKILL_INSTALL_FAILED", str(error)[:400]) from error
        checkpoint()
        return f"已安装 {skill.name}（来源：{skill.source}）并注册到 MiniCC。现在可以调用 load_skill 读取它的指令。"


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

    def __init__(
        self,
        registry: SkillRegistry,
        *,
        agent_id: str | None = None,
        user_role: str | None = None,
        session_id: str | None = None,
    ) -> None:
        self.registry = registry
        self.agent_id = agent_id
        self.user_role = user_role
        self.session_id = session_id

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        checkpoint()
        try:
            skill = self.registry.load(
                arguments["name"],
                resource_path=arguments.get("file_path"),
                agent_id=self.agent_id,
                user_role=self.user_role,
                session_id=self.session_id,
            )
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
        resources = self.registry.list_resources(skill.name, session_id=self.session_id)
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
            f'<skill_content name="{skill.name}">\n<skill_instructions>\n{body}\n</skill_instructions>\n'
            f"<skill_resources>\n{res_block}\n</skill_resources>\n</skill_content>"
        )
