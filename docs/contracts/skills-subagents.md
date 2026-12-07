# 技能系统（Skills）与子智能体编排（SubAgents）契约

关联决策：[核心 Harness 统一重构记录](../decisions/implemented/architecture/2026-11-24-core-harness-refactor.md) · 总索引：[契约目录](README.md)

## 一、行为规格与安全边界（Spec）

### 1. 核心职责

本契约定义 MiniCC 运行时私有技能库（`~/.minicc/skills/`）的本地发现、安全 Frontmatter 解析、按需正文/资源加载、受审批保护的在线技能安装，以及面向高噪子任务的上下文隔离 SubAgent 委派机制：

1. **规模化两层发现的私有 Skill 库（`Skill`、`SkillRegistry`）**：扫描 `~/.minicc/skills/<name>/SKILL.md` 并**预建词法索引缓存**（避免查询时全量重分词）；支持按 `agent_id`（权限 `allowed_agents`）、`category`、`tags` **先过滤再检索**，结合 BM25 + 向量混合打分与 `skills.json` 轻量化历史使用率加权粗筛 Top-K，维护有界 **LRU 查询缓存**（变更自动失效）；仅将 Top-K 技能摘要注入 Context，由模型通过 `load_skill` 第二层精选激活正文或包内资源。
2. **在线技能目录搜索与受控安装（`SkillsCatalogClient`、`SearchSkillsTool`、`InstallSkillTool`、`LoadSkillTool`）**：支持从公开目录检索候选技能，并在获得用户 HITL 批准后校验并原子安装到本地私有库。
3. **上下文隔离的 SubAgent 编排（`SubAgentRunner`、`DelegateSubAgentTool`）**：通过 `delegate_subagent` 将局部代码探索、方案设计、受控修改或测试验证委派给独立 `TurnRecord` 的短生命周期子 Agent，避免中间海量文件读取与检索输出污染父会话窗口。

### 2. 输入输出与状态流转契约

- **Skill 工具链与状态持久化**：
  - `search_skills(query, limit?)`（`read_only=True`，免审批）：只读查询在线目录并返回结构化候选 JSON。
  - `install_skill(skill_id)`（`requires_approval=True`，`read_only=False`）：通过 `ApprovalSpec` 展示待安装的 `skill_id` 与目标目录 `~/.minicc/skills`，经用户批准后拉取包文件并原子安装注册；`--chat-only` 模式下不注册该工具。
  - `load_skill(name, file_path?)`（`read_only=True`，免审批）：返回包裹在 `<skill_content>` 或 `<skill_resource>` 标签内的指令正文或包内相对路径资源；内部在 `ToolExecutor` 截断上限前完成预算裁剪（正文 `7,000` 字符、资源 `7,200` 字符），确保 XML 闭合标签始终完整。
  - 技能总开关、单项启停状态与轻量化调用统计（`usage: {name: {count, last_used}}`）通过 `~/.minicc/skills.json` 持久化；Frontmatter 支持可选 `category` 与 `allowed-agents`（或 `allowed_agents`）前置过滤字段；标记 `disable-model-invocation: true` 的技能对模型 `load_skill` 隐藏，标记 `user-invocable: false` 的技能不在用户手动调用列表中触发。
- **SubAgent 四角色权限矩阵与预算回收**：
  - 角色枚举（`SUBAGENT_ROLES`）：
    - `explorer` / `planner`（只读角色）：仅暴露 `read_only=True` 工具，并以 `mode="plan"` 运行；父会话处于 `plan` 模式时**仅允许委派这两个只读角色**（委派 `coder` / `verifier` 立即返回 `[SUBAGENT_ROLE_DENIED]`）。
    - `coder`：在父会话非 `plan` 模式下暴露读写与命令工具，继承父会话动态 `approval_policy`。
    - `verifier`：暴露只读工具与 `bash`，专用于执行测试套件与核验产物状态。
  - 隔离与汇总：子 Agent 默认 `TurnLimits(requests=12, tool_attempts=24, seconds=180)`，不复制父会话消息历史；完成后返回 `[SubAgent <role> 完成 · 模型请求=... · 工具调用=... · Tokens=... in / ... out]` 结构化摘要。

### 3. 安全与异常边界（不变量）

- **防 YAML Alias 膨胀攻击（`_NoAliasSafeLoader`）**：`SKILL.md` 的 YAML Frontmatter 必须通过继承 `yaml.SafeLoader` 且在 `compose_node` 中显式拦截 `yaml.events.AliasEvent` 的 `_NoAliasSafeLoader` 解析，拒绝一切 YAML 锚点引用展开与嵌套非标量字段。
- **技能包路径与资源读取隔离**：`SkillRegistry` 发现、安装与 `_read_resource()` 全程拒绝符号链接（`is_symlink()`）、绝对路径、`..` 路径穿越、超过 `1 MB` 或非 UTF-8 编码的资源文件，以及 `.env`、`*.pem`、`*.key` 等敏感文件；`SkillsCatalogClient` 强制校验合法 `skill_id`、HTTPS 受信任重定向主机与包文件 SHA-256 摘要。
- **禁止子智能体递归与静默提权**：`SubAgentRunner` 构造子 `ToolRegistry` 时强制剔除 `delegate_subagent`、`ask_user`、`update_plan` 与 `install_skill`（最大委派深度恒为 1）；子 Agent 内部若触发 `ApprovalRequest(elevated=True)`，即使父会话开启 `Auto` 模式也一律拒绝自动放行（`decision = False`），防止子 Agent 静默逃逸沙箱。

## 二、真实源码映射与验证命令（Implementation Map）

### 1. 归属源码文件映射（5 个文件）

| 源码路径 | 所属层 | 核心类 / 函数与真实职责 |
| --- | --- | --- |
| [`src/harness/skills/__init__.py`](../../src/harness/skills/__init__.py) | `harness` | 导出 `InstallSkillTool`、`LoadSkillTool`、`SearchSkillsTool`、`Skill`、`SkillProvider`、`SkillRegistry`、`SkillSearchResult`、`SkillsCatalogClient`。 |
| [`src/harness/skills/registry.py`](../../src/harness/skills/registry.py) | `harness` | `Skill`、`SkillProvider`、`SkillRegistry`、`_NoAliasSafeLoader`、`_parse_skill()`：`SKILL.md` 安全 Frontmatter 解析（含 `category` 与 `allowed-agents`/`allowed_agents`）、预建词法索引缓存、前置过滤（`agent_id`/`category`/`tags`）、BM25+向量混合检索、`skills.json` 启停与 `usage` 调用统计持久化加权、有界 LRU 查询缓存与自动失效、包内资源安全读取与原子安装。 |
| [`src/harness/skills/marketplace.py`](../../src/harness/skills/marketplace.py) | `harness` | `SkillSearchResult`、`SkillsCatalogClient`：在线技能目录 HTTPS 搜索、重定向白名单控制、退避重试与 SHA-256 包校验拉取。 |
| [`src/harness/skills/tool.py`](../../src/harness/skills/tool.py) | `harness` | `SearchSkillsTool`（`search_skills`）、`InstallSkillTool`（`install_skill`，绑定 `ApprovalSpec`）与 `LoadSkillTool`（`load_skill`，保闭合标签裁剪）。 |
| [`src/harness/orchestration/subagents/runner.py`](../../src/harness/orchestration/subagents/runner.py) | `harness` | `SUBAGENT_ROLES`、`SubAgentResult`、`SubAgentRunner`、`DelegateSubAgentTool`（`delegate_subagent`）：四角色工具集收敛、独立 `TurnRecord` 执行与防递归隔离。 |

### 2. 验证与评测命令

```bash
# Skill 安全 YAML 解析、规模化索引/前置过滤/LRU 缓存、审批安装、按需加载与 SubAgent 角色隔离单测
.venv/bin/python -B -m unittest tests/test_memory_context_skills_qa.py tests/test_skills.py tests/test_refactor_harness.py -v
```
