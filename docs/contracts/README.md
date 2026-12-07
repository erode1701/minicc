# MiniCC 模块契约总索引（Single Source of Truth）

`docs/contracts/` 是 MiniCC 全部核心子系统的**唯一权威契约目录**，替代早期分离维护的 `docs/specs/` 与 `docs/modules/`，从根源消除“需求规格”与“真实源码”两张皮的问题。长期产品范围见 [项目目标](../goal.md)，五层代码拓扑见 [系统架构](../architecture.md)，重大方案取舍见 [项目决策记录](../decisions/README.md)。

## 一、二合一结构与四岗分权维护规则

除本索引外，每份契约文档均强制采用统一的上下半区二合一结构，并绑定 [`.agents/skills/minicc-dev-team/SKILL.md`](../../.agents/skills/minicc-dev-team/SKILL.md) 的物理读写权限：

| 区域 | 固定章节标题 | 权威职责 | 维护岗位与时机 |
| --- | --- | --- | --- |
| **上半区（Spec）** | `## 一、行为规格与安全边界（Spec）` | 定义核心职责、输入输出与状态流转契约、安全与异常不变量。作为 2 号岗出测试考卷、3 号岗写业务代码的唯一标尺。 | **1 号岗 `sdd-architect`**：在人类批准 **Gate 1** 后、启动编码前**先行落盘**。 |
| **下半区（Map）** | `## 二、真实源码映射与验证命令（Implementation Map）` | 精确映射归属本契约的每一个 `src/**/*.py` 真实路径、核心类/函数职责，以及可复现的单测与评测命令。 | **4 号岗 `eval-doc-gatekeeper`**：在代码审查通过后**原地同步**，并通过机械门禁核验。 |

### 机械门禁硬约束（`scripts/verify_repo.py`）

1. **零死链（`markdown_links`）**：全仓协作与契约文档中的相对路径链接必须 100% 真实存在。
2. **源码 100% 映射（`source_contract_mapping`）**：`src/**/*.py` 下的全部 37 个 Python 模块（含 `__init__.py`）必须在本目录的契约文档中显式映射，新增或重命名源码未入表即阻断交付。
3. **变更同步卡口（`diff_contract_sync`）**：任何包含 `src/**/*.py` 修改的变更集，必须同步更新至少一份 `docs/contracts/*.md` 契约文档。
4. **分层与体量红线（`architecture_and_budget`）**：静态校验五层 `import` 方向零违规，且 `src/**/*.py` 总行数严格 `<= 6020` 行。

## 二、全仓契约索引表（37 / 37 源码全覆盖）

| 契约文档 | 覆盖子系统与核心边界 | 覆盖层级 | 映射源码数 |
| --- | --- | --- | --- |
| [agent-loop-session.md](agent-loop-session.md) | `run_turn` 生成器状态机、`normal`/`plan`/`goal` 三模式、HITL 暂停与跨进程 `checkpoint.json` 续跑、`TaskState`、LiteLLM 模型适配与原子文件锁 JSON 存储底座 | `harness` / `runtime` / `adapters` | 6 |
| [tools-workspace-sandbox.md](tools-workspace-sandbox.md) | `BaseTool` 与 `ApprovalSpec`、`ToolRegistry`、`ToolExecutor` Schema 预算校验、7 个内置工具、`Workspace` 目录 fd 隔离与原子交换、macOS Seatbelt 沙箱与 `stdio` MCP 客户端 | `harness` / `adapters` | 15 |
| [memory-context.md](memory-context.md) | 全局/项目双层长期记忆、跨类别纠错取代、静默 `jieba` + BM25 + 向量混合检索、`PromptCatalog` 与 `ContextAssembler` 有界预算压缩与审计轨迹 | `harness` | 8 |
| [skills-subagents.md](skills-subagents.md) | `~/.minicc/skills/` 发现、禁用 Alias 的安全 YAML 解析、在线目录搜索与审批安装、按需正文/资源加载，以及四角色上下文隔离 `SubAgentRunner` | `harness` | 5 |
| [terminal-client.md](terminal-client.md) | `src.app.chat` 依赖装配入口、终端交互主循环、斜杠命令面板、非 TTY 安全降级与 `prompt_toolkit` 键鼠 TUI 选择器 | `app` / `client` | 3 |
| [repo-verification-evals.md](repo-verification-evals.md) | `scripts/verify_repo.py` 七项机械门禁接口、`evals/run_eval_suite.py` 六大离线黄金场景契约、L1–L4 Tool 专项评测体系与 GitHub Actions CI | `scripts` / `evals` / `.github` | 评测与门禁 |
