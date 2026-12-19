"""Application entry point wiring models, tools, memory, skills, MCP, subagents, and session."""

from __future__ import annotations

import argparse
from importlib import metadata as importlib_metadata
import os
from pathlib import Path
import sys

from src.adapters.mcp.client import McpManager
from src.adapters.models.litellm_model import create_memory_embedder, create_model, load_model_config, model_labels, sync_model_context_budgets
from src.adapters.storage.json_file import state_root
from src.client.terminal_chat import run_terminal_chat
from src.harness.context.assembler import ContextAssembler, ContextBudget, project_identity
from src.harness.context.prompt import PromptCatalog
from src.harness.memory.manager import MemoryManager
from src.harness.memory.remember_tool import ForgetMemoryTool, RememberMemoryTool, SearchMemoryTool
from src.harness.orchestration.subagents.runner import DelegateSubAgentTool, SubAgentRunner
from src.harness.skills import InstallSkillTool, LoadSkillTool, ManageSkillTool, SearchSkillsTool, SkillRegistry, SkillsCatalogClient
from src.harness.tools.builtins import create_builtin_registry
from src.harness.tools.builtins.web import WebFetchTool, WebSearchTool
from src.harness.tools.registry import ToolRegistry
from src.runtime.hitl.contracts import AskUserTool, UpdatePlanTool
from src.runtime.session.chat_session import ChatSession
from src.runtime.task.state import TaskStateStore


def _package_version() -> str:
    try:
        version = importlib_metadata.version("minicc-harness")
    except importlib_metadata.PackageNotFoundError:
        version = "dev"
    commit = os.environ.get("MINICC_BUILD_COMMIT", "").strip()
    return f"minicc {version} ({commit})" if commit else f"minicc {version}"


def _resolve_models_config() -> Path:
    env_path = os.environ.get("MINICC_MODELS_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    candidates = (
        Path.home() / ".minicc" / "models.json",
        Path(__file__).resolve().parents[2] / "models.json",
        Path(__file__).resolve().parents[2] / "models.example.json",
        Path(__file__).resolve().parent / "models.default.json",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def _build_history_summarizer(config: dict, get_active_model):
    compaction_alias = config.get("compaction_model")
    compaction_ref: list[object] = []

    def _get_summarizer_model():
        if compaction_ref:
            return compaction_ref[0]
        if isinstance(compaction_alias, str) and compaction_alias.strip():
            try:
                model = create_model(config, compaction_alias.strip())
            except (ValueError, RuntimeError):
                return get_active_model()
            compaction_ref.append(model)
            return model
        return get_active_model()

    def summarize(omitted, max_chars: int) -> str:
        complete = _get_summarizer_model()
        transcript_lines: list[str] = []
        for msg in omitted:
            role = str(msg.get("role") or "unknown")
            content = str(msg.get("content") or "").strip()
            if content:
                transcript_lines.append(f"[{role}] {content[:2000]}")
        transcript = "\n\n".join(transcript_lines)
        if not transcript:
            return ""
        prompt = [
            {
                "role": "system",
                "content": (
                    "你是会话历史压缩器。请将下面旧对话压缩为简洁、高密度的中文结构化摘要，"
                    "严格控制在指定字符上限内。只保留事实，不要编造。"
                    "请包含以下小节（无内容可省略）：\n"
                    "- 当前目标\n- 已完成修改与关键文件\n- 已确认约束与决策\n- 报错与未解决待办\n- 验证状态"
                ),
            },
            {
                "role": "user",
                "content": f"字符上限：{max_chars}\n\n旧对话记录：\n{transcript[:24000]}",
            },
        ]
        reply = complete(prompt, (), 45.0)
        return str(reply.content or "").strip()

    return summarize


def main() -> int:
    parser = argparse.ArgumentParser(description="MiniCC 终端对话")
    parser.add_argument("--version", action="version", version=_package_version())
    parser.add_argument("--chat-only", action="store_true", help="禁用工作区工具；保留长期记忆")
    parser.add_argument("--mode", choices=("normal", "plan", "goal"), default="normal", help="初始运行模式")
    parser.add_argument("--resume", metavar="SESSION_ID", default="", help="恢复指定会话（支持完整 ID 或唯一前缀）")
    parser.add_argument("--sync-budgets", action="store_true", help="根据 LiteLLM 本地模型表自动回填 models.json 缺失的上下文窗口")
    args = parser.parse_args()

    config_path = _resolve_models_config()
    if args.sync_budgets:
        try:
            report = sync_model_context_budgets(config_path)
        except (OSError, RuntimeError, ValueError) as error:
            print(error, file=sys.stderr)
            return 1
        print(f"已检查配置：{config_path}")
        for item in report:
            alias = item["alias"]
            status = item["status"]
            if status == "updated":
                print(f"  [已回填] {alias}: context_window_tokens={item['window']}, output_tokens={item['output']}（匹配 {item['matched']}）")
            elif status == "kept":
                print(f"  [已保留] {alias}: context_window_tokens={item['window']}")
            else:
                print(f"  [未命中] {alias}: 本地模型表无记录（{item['matched']}），请在 models.json 手动填写 context_budget")
        return 0
    mcp_manager: McpManager | None = None
    try:
        config = load_model_config(config_path)
        model_name = os.environ.get("MINICC_MODEL", "").strip() or config.get("default")
        if not isinstance(model_name, str) or not model_name.strip():
            raise ValueError("请设置默认模型或通过 MINICC_MODEL 选择模型。")
        agent_id = config.get("agent_id", "default")
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ValueError("agent_id 必须是非空字符串。")

        workspace = Path.cwd().resolve()
        root = state_root()
        project_id = project_identity(workspace)
        project_dir = root / "projects" / project_id
        task_store = TaskStateStore(project_dir / "task.json")
        memory = MemoryManager(root, project_id, create_memory_embedder(config))

        skill_cfg = config.get("skills", {})
        if not isinstance(skill_cfg, dict) or not isinstance(skill_cfg.get("enabled", True), bool):
            raise ValueError("skills 配置无效。")
        skills = SkillRegistry(
            workspace,
            skills_root=root / "skills",
            state_path=root / "skills.json",
            feature_enabled=skill_cfg.get("enabled", True),
        )
        catalog = SkillsCatalogClient()
        readonly_roots = (
            project_dir / "tool-outputs",
            root / "skills",
            Path.home() / ".agents" / "skills",
        )
        tools = ToolRegistry() if args.chat_only else create_builtin_registry(workspace, readonly_roots=readonly_roots)
        tools.bind_state_path(root / "tools.json")
        if args.chat_only:
            tools.register(WebSearchTool())
            tools.register(WebFetchTool())
        for tool in (RememberMemoryTool(memory), SearchMemoryTool(memory), ForgetMemoryTool(memory), SearchSkillsTool(catalog, skills), ManageSkillTool(skills), LoadSkillTool(skills), AskUserTool(), UpdatePlanTool(task_store)):
            tools.register(tool)
        if not args.chat_only:
            tools.register(InstallSkillTool(catalog, skills))
            mcp_manager = McpManager.from_config(config.get("mcp_servers"), workspace=workspace, state_path=root / "mcp.json")
            mcp_manager.register_tools(tools)

        labels = model_labels(config)
        active_model_ref = [model_name]
        session_ref: list[ChatSession] = []
        session = ChatSession(
            create_model(config, model_name),
            registry=tools,
            context=ContextAssembler(
                workspace,
                memory=memory,
                budget=ContextBudget.for_model(config, model_name),
                prompt_catalog=PromptCatalog.from_config(config.get("agent_profiles")),
                skill_provider=skills,
                artifact_dir=project_dir / "tool-outputs",
                history_summarizer=_build_history_summarizer(config, lambda: session_ref[0].get_model()),
                agent_id=agent_id,
                task_store=task_store,
                model_name_getter=lambda: labels.get(active_model_ref[0], active_model_ref[0]),
            ),
            history_path=project_dir / "session.json",
            checkpoint_path=project_dir / "checkpoint.json",
            mode=args.mode,
            artifact_dir=project_dir / "tool-outputs",
            start_fresh=not bool(args.resume.strip()),
        )
        session_ref.append(session)
        if args.resume.strip():
            session.restore_session_by_id(args.resume.strip())
        if not args.chat_only:
            tools.register(DelegateSubAgentTool(SubAgentRunner(
                complete_getter=session.get_model,
                registry=tools,
                approval_policy_getter=session.get_approval_policy,
                mode_getter=lambda: session.mode,
            )))
    except (OSError, RuntimeError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1

    try:
        run_terminal_chat(
            session,
            active_model=model_name,
            models=labels,
            select_model=lambda alias: (
                session.set_model(create_model(config, alias)),
                session.set_context_budget(ContextBudget.for_model(config, alias)),
                active_model_ref.__setitem__(0, alias),
            ),
            memory=memory,
            skill_registry=skills,
            tool_registry=tools,
            mcp_manager=mcp_manager,
            models_config_path=config_path,
        )
    finally:
        if mcp_manager is not None:
            mcp_manager.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
