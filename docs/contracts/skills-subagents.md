# 技能系统（Skills）与子智能体编排（SubAgents）契约

系统架构：[架构与拓扑](../architecture.md) · 总索引：[契约目录](README.md)

## 一、行为规格与安全边界（Spec）

### 1. 核心职责

本契约定义 MiniCC 企业级私有技能注册表（`~/.minicc/skills/`）的集中登记与治理、千级 Skill 四级漏斗发现、零侵入 Sidecar 元数据入库流水线、SemVer 不可变快照与回滚、多源开源安装，以及上下文隔离 SubAgent 委派机制：

1. **集中治理与双层鉴权（`Skill`、`SkillRegistry`）**：
   - 在 `~/.minicc/skills.json`（`flock` 原子持久化）集中托管每个 Skill 的作用域优先级（`enterprise > personal > project`）、权限策略（`allowed_agents`、`denied_agents`、`allowed_roles`）、依赖声明（`requires_tools`、`requires_mcp`、`requires_tech_stack`）、Channel 版本指针（`channels.stable`）、Sidecar 元数据与覆写、调用可观测指标（`count`、`success_count`、`failure_count`、`last_used`、`golden_queries`）以及结构化变更 `audit_log`。
   - **双层强鉴权**：`select()`/`match()` 与 `load()` 均强制校验 `agent_id`、`user_role` 与依赖工具/MCP，杜绝绕过发现阶段猜名越权加载。
2. **千级 Skill 四级漏斗发现与高频任务缓存**：
   - **Cache 短路**：将自然语言 query 归一化为核心词项任务签名 + `(agent_id, user_role, category, tags, env_sig, registry_epoch)`，命中 Task-Intent 激活缓存时直接返回 L2 结果并跳过 LLM 精排；注册表发生安装/升级/回滚/启停/权限或元数据变更时递增 `registry_epoch` 自动失效。
   - **L0 规则硬预过滤**：按 RBAC/Agent 权限、`category`/`tags`、当前可用工具/MCP（`available_tools` / `available_mcp`）及工作区技术栈探测结果剪枝候选集。
   - **L1 倒排混合粗排与主动域检索**：维护词项与域/标签倒排索引（覆盖 `name`、`description`、`tags`、`synthetic_queries`、`golden_queries`），BM25 + 历史成功率与时间衰减使用率粗排 Top-M（默认 25），**仅对 Top-M 计算向量语义融合**（避免千级全量 Embedding，1,000 Skill 场景 L0+L1 目标 P95 `< 30ms`）；支持 `discover_local(query?, category?, domain?, limit?)` 主动目录路由。
   - **L2 可插拔小模型精排（`SkillSelector`）**：接收 `(query, stage1_candidates, limit)` 返回精排激活名称列表；未配置、超时或返回非法结构时优雅降级回 L1 Top-K。
   - **L3 渐进式动态加载与热感知**：记录 `skills_root` 与 `skills.json` 的轻量签名，外部文件变更时自动热刷新；`load_skill(name)` 读取当前激活版本（或会话锁定版本）正文，并在 `<skill_resources>` 中自动列出包内安全可读的相对路径文件清单（屏蔽 `.versions/` 与敏感文件），支持 `load_skill(name, file_path)` 按需二跳读取。
3. **零侵入开源 Skill 入库流水线（Sidecar Ingestion）与多源安装**：
   - 支持 **本地目录 / 本机 Claude Code（`.claude/skills`）与 Codex（`.codex/skills`、`.agents/skills`）导入**、**GitHub HTTPS 仓库/子目录直装**（`github:owner/repo/path[@ref]` 或标准 GitHub URL，受主机白名单保护、严禁执行安装脚本）以及 **`skillmd.com` 公开目录**。
   - **零侵入 Sidecar 元数据**：绝不篡改原始 `SKILL.md`；入库时通过静态结构解析（提取脚本/正文中的 CLI 与工具依赖、路径域线索）+ 可选离线 LLM 蒸馏（生成 `domain`/`tags`/`preconditions` 与 HyDE 反向触发问句 `synthetic_queries`，离线回退确定性规则提取器）生成 Sidecar 索引，并支持注册表外挂覆写（优先级：`用户/管理员覆写 > Frontmatter 原生 > Sidecar 自动提取`）与线上成功调用反哺 `golden_queries`（有界队列）。
4. **SemVer 不可变快照、Channel 指针回滚、会话粘性与锁定文件**：
   - 每次安装或升级在 `~/.minicc/skills/<name>/.versions/<semver>/` 生成不可变快照与 `.version-meta.json`（含 `version`、`sha256`、`source`、`installed_at`），并原子同步根目录激活副本；无版本声明的开源 Skill 自动单调递增 SemVer（`0.1.0` -> `0.1.1`）。
   - `rollback(name, target_version=None)` 保留全部历史快照，将 `stable` 指针原子切回目标/上一版本并递增 `registry_epoch`；支持 `pin_session(session_id)` / `load(..., session_id=...)` 实现**会话粘性（Session Pinning）**，确保进行中的多轮会话不受后台升级/回滚破坏；支持 `export_lock()` / `verify_lock()` 读写 `skills.lock.json` 校验版本与 SHA-256；升级时提供轻量 `check_trigger_conflicts()` 检测触发抢占与黄金例句回归。
5. **上下文隔离的 SubAgent 编排（`SubAgentRunner`、`DelegateSubAgentTool`）**：通过 `delegate_subagent` 将局部代码探索、方案设计、受控修改或测试验证委派给独立 `TurnRecord` 的短生命周期子 Agent，避免中间海量文件读取与检索输出污染父会话窗口。

### 2. 输入输出与状态流转契约

- **Skill 核心接口与工具链**：
  - `SkillRegistry` 核心方法：
    - `select(query, *, agent_id=None, user_role=None, category=None, tags=None, available_tools=None, available_mcp=None, limit=5, use_selector=True) -> tuple[Skill, ...]`
    - `load(name, *, resource_path=None, user_initiated=False, agent_id=None, user_role=None, available_tools=None, available_mcp=None, session_id=None) -> Skill | None`
    - `install_package(source_id, files, *, allow_upgrade=True, version=None, scope="personal", source_kind="local", enricher=None) -> Skill`
    - `import_local(path, *, scope="personal", allow_upgrade=True, enricher=None) -> Skill`
    - `list_versions(name) -> list[dict]`、`rollback(name, target_version=None) -> dict`
    - `set_meta_override(name, *, tags=None, category=None) -> bool`、`set_permissions(name, *, allowed_agents=None, denied_agents=None, allowed_roles=None) -> bool`
    - `record_outcome(name, *, success=True, query=None) -> None`、`export_lock(lock_path=None) -> dict`、`verify_lock(lock_path=None) -> dict`、`check_trigger_conflicts(name, candidate_description) -> dict`、`list_resources(name, *, session_id=None) -> list[str]`、`discover_local(query="", *, category=None, limit=20) -> list[Skill]`
  - `search_skills(query, limit?, source?, category?)`（`read_only=True`，免审批）：支持在线目录（`source="catalog"`）与本地千级技能目录（`source="local"`）检索，返回结构化 JSON。
  - `install_skill(skill_id)`（`requires_approval=True`，`read_only=False`）：支持 `skillmd.com` ID、`github:owner/repo/path[@ref]`（或 GitHub URL）及本地路径导入，经 `ApprovalSpec` 展示来源与目标目录并获用户批准后校验并原子安装/升级；`--chat-only` 模式下不注册该工具。
  - `load_skill(name, file_path?)`（`read_only=True`，免审批）：绑定当前上下文 `agent_id`/`user_role`/`session_id` 执行强鉴权加载，返回包裹在 `<skill_content>`（附包内安全文件清单）或 `<skill_resource>` 标签内的指令正文或资源；内部在 `ToolExecutor` 截断上限前完成预算裁剪（正文 `7,000` 字符、资源 `7,200` 字符），确保 XML 闭合标签始终完整。
  - 终端 `/skill` 支持：`list`、`on`/`off`、`reload`、`import <path>`、`versions <name>`、`rollback <name> [ver]`、`lock`、`tag <name> <t1,t2>`、`perm <name> ...`、`use <name> [task]`。
- **SubAgent 四角色权限矩阵与预算回收**：
  - 角色枚举（`SUBAGENT_ROLES`）：
    - `explorer` / `planner`（只读角色）：仅暴露 `read_only=True` 工具，并以 `mode="plan"` 运行；父会话处于 `plan` 模式时**仅允许委派这两个只读角色**（委派 `coder` / `verifier` 立即返回 `[SUBAGENT_ROLE_DENIED]`）。
    - `coder`：在父会话非 `plan` 模式下暴露读写与命令工具，继承父会话动态 `approval_policy`。
    - `verifier`：暴露只读工具与 `bash`，专用于执行测试套件与核验产物状态。
  - 隔离与汇总：子 Agent 默认 `TurnLimits(requests=12, tool_attempts=24, seconds=180)`，不复制父会话消息历史；完成后返回 `[SubAgent <role> 完成 · 模型请求=... · 工具调用=... · Tokens=... in / ... out]` 结构化摘要。

### 3. 安全与异常边界（不变量）

- **防 YAML Alias 膨胀攻击（`_NoAliasSafeLoader`）**：`SKILL.md` 的 YAML Frontmatter 必须通过继承 `yaml.SafeLoader` 且在 `compose_node` 中显式拦截 `yaml.events.AliasEvent` 的 `_NoAliasSafeLoader` 解析，拒绝一切 YAML 锚点引用展开与嵌套非标量字段。
- **技能包路径、快照与资源读取隔离**：`SkillRegistry` 发现、安装、导入与 `_read_resource()` 全程拒绝符号链接（`is_symlink()`）、绝对路径、`..` 路径穿越、`.versions/` 内部路径、超过 `1 MB` 或非 UTF-8 编码的资源文件，以及 `.env`、`*.pem`、`*.key` 等敏感文件；`SkillsCatalogClient` 与 GitHub 拉取器强制校验 HTTPS 受信任主机白名单（`api.skillmd.com`、`api.github.com`、`raw.githubusercontent.com`）、响应体积上限与 SHA-256 摘要，且**严禁执行任何外部安装脚本**。
- **双层权限与会话粘性不变量**：无权 `agent_id`、`user_role` 或处于 `denied_agents` 的调用方在 `select()` 与 `load()` 均返回空/拒绝；已锁定版本的 `session_id` 在后台发生版本升级或回滚时必须继续读取锁定快照，直至会话结束。
- **禁止子智能体递归与静默提权**：`SubAgentRunner` 构造子 `ToolRegistry` 时强制剔除 `delegate_subagent`、`ask_user`、`update_plan` 与 `install_skill`（最大委派深度恒为 1）；子 Agent 内部若触发 `ApprovalRequest(elevated=True)`，即使父会话开启 `Auto` 模式也一律拒绝自动放行（`decision = False`），防止子 Agent 静默逃逸沙箱。

## 二、真实源码映射与验证命令（Implementation Map）

### 1. 归属源码文件映射（7 个文件）

| 源码路径 | 所属层 | 核心类 / 函数与真实职责 |
| --- | --- | --- |
| [`src/harness/skills/__init__.py`](../../src/harness/skills/__init__.py) | `harness` | 导出 `InstallSkillTool`、`LoadSkillTool`、`SearchSkillsTool`、`Skill`、`SkillEnricher`、`SkillProvider`、`SkillRegistry`、`SkillSearchResult`、`SkillSelector`、`SkillsCatalogClient`、`extract_sidecar_metadata`。 |
| [`src/harness/skills/registry.py`](../../src/harness/skills/registry.py) | `harness` | `Skill`、`SkillProvider`、`SkillRegistry`、`SkillSelector`、`_NoAliasSafeLoader`、`_parse_skill()`：安全 YAML 解析、集中治理（`skills.json` 权限/覆写/Sidecar/Channel/调用统计与 `audit_log`）、双层 RBAC/依赖强鉴权、千级四级漏斗检索（Task-Intent 归一化缓存 + L0 硬过滤 + L1 倒排 BM25/Top-M 语义融合 + L2 可插拔精排降级）、热感知刷新、`discover_local()`、会话粘性锁定、SemVer 升级/回滚、`export_lock()`/`verify_lock()`、`check_trigger_conflicts()` 与安全资源枚举读取。 |
| [`src/harness/skills/ingestion.py`](../../src/harness/skills/ingestion.py) | `harness` | `SkillEnricher`、`validate_rel_path()`、`is_safe_resource_rel_path()`、`collect_local_package_files()`、`detect_workspace_tech_stack()`、`extract_sidecar_metadata()`：零侵入本地 Skill 目录安全采集（禁符号链接/敏感路径/超限文件）、工作区技术栈探测及确定性静态 + 可选 LLM 蒸馏 Sidecar 元数据提取。 |
| [`src/harness/skills/versioning.py`](../../src/harness/skills/versioning.py) | `harness` | `parse_semver()`、`compute_package_sha256()`、`compute_dir_sha256()`、`list_versions_on_disk()`、`resolve_install_version()`、`write_version_snapshot()`、`activate_files()`、`read_snapshot_files()`：SemVer 解析与无版本自动递增、`.versions/<semver>/` 不可变快照与 `.version-meta.json` 写入、根目录原子激活同步及快照读取。 |
| [`src/harness/skills/marketplace.py`](../../src/harness/skills/marketplace.py) | `harness` | `SkillSearchResult`、`SkillsCatalogClient`、`parse_github_spec()`：在线技能目录（`skillmd.com`）搜索与 SHA-256 校验拉取，以及 GitHub HTTPS 仓库/子目录直装（受主机白名单与重定向拦截保护，禁 symlink 与安装脚本）。 |
| [`src/harness/skills/tool.py`](../../src/harness/skills/tool.py) | `harness` | `SearchSkillsTool`（`search_skills`，支持 `source="catalog"|"local"` 与 `category`）、`InstallSkillTool`（`install_skill`，支持 `skillmd.com`/GitHub/本地路径并绑定 `ApprovalSpec`）与 `LoadSkillTool`（`load_skill`，绑定上下文强鉴权与保闭合标签裁剪、附 `<skill_resources>` 清单）。 |
| [`src/harness/orchestration/subagents/runner.py`](../../src/harness/orchestration/subagents/runner.py) | `harness` | `SUBAGENT_ROLES`、`SubAgentResult`、`SubAgentRunner`、`DelegateSubAgentTool`（`delegate_subagent`）：四角色工具集收敛、独立 `TurnRecord` 执行与防递归隔离。 |

### 2. 验证与评测命令

```bash
# 1. Skill 平台化 V2、安全 YAML 解析、规模化索引/鉴权/版本回滚/入库与 SubAgent 角色隔离单测
.venv/bin/python -B -m unittest tests/test_skills_v2.py tests/test_skills.py tests/test_memory_context_skills_qa.py tests/test_refactor_harness.py -v

# 2. Skill 平台化 V2 五维离线专项评测（1,000 Skill 延迟 / Recall@5 / MRR / 安全 / 版本 / 开源兼容）
.venv/bin/python -B -m evals.skills.run_skill_eval --json
```
