# MiniCC 评测体系导航（Evals）

权威契约与验收口径见 [仓库机械门禁与双轨评测体系契约](../docs/contracts/repo-verification-evals.md)，长期质量目标见 [项目目标](../docs/goal.md)。

MiniCC 采用**双轨评测体系**：一方面提供零外部 API Key 依赖的**离线六大核心黄金评测套件**作为每次交付的机械硬门禁，另一方面提供 **L1–L4 Tool 系统专项评测**覆盖确定性安全边界与真实模型（DeepSeek API）端到端工程闭环。

## 一、离线六大核心黄金评测套件（零 API Key）

入口：[`evals/run_eval_suite.py`](run_eval_suite.py)

所有场景在隔离临时目录中组装真实 MiniCC Harness 组件，仅使用确定性脚本化模型桩替代远端网络请求，毫秒级验证核心不变量：

| 序号 | `scenario_id` | 绑定契约 | 核心验证闭环 |
| --- | --- | --- | --- |
| 1 | `workspace_atomic_io` | [tools-workspace-sandbox.md](../docs/contracts/tools-workspace-sandbox.md) | `read`/`write`（含嵌套新子目录）/`edit`/`glob`/`grep`；`.env` 与 `../` 越界拦截；审批期间并发外部修改原子保护 |
| 2 | `plan_hitl_goal_loop` | [agent-loop-session.md](../docs/contracts/agent-loop-session.md) | `Plan` 模式物理隐藏 `write`/`edit`/`bash`；`ask_user` 澄清与审批暂停恢复；`Goal` 模式自动多轮续跑至完成 |
| 3 | `checkpoint_cross_process_resume` | [agent-loop-session.md](../docs/contracts/agent-loop-session.md) | 审批挂起持久化 `checkpoint.json`；跨 `ChatSession` 实例恢复执行；前序工具副作用零重放 |
| 4 | `memory_and_context_compression` | [memory-context.md](../docs/contracts/memory-context.md) | `MemoryManager` 写入、跨类别 `supersede` 纠错与词法召回；`ContextAssembler` 整轮压缩摘要与消息序列合法性 |
| 5 | `skills_and_mcp_stdio` | [skills-subagents.md](../docs/contracts/skills-subagents.md) | `SkillRegistry` 拦截 YAML Alias 炸弹、双层 RBAC 鉴权与 SemVer 升级回滚；本地 `stdio` `McpManager` 握手、`tools/list` 与 `tools/call` |
| 6 | `subagent_and_sandbox_guard` | [skills-subagents.md](../docs/contracts/skills-subagents.md) | `SubAgentRunner` 独立上下文与递归委派屏蔽；`BashTool`/沙箱包装执行与 `Auto` 模式下 `allow_unsandboxed=True` 强制提权审批 |

运行命令：

```bash
# 运行离线六大黄金评测套件（文本摘要 / JSON 明细）
.venv/bin/python -B -m evals.run_eval_suite
.venv/bin/python -B -m evals.run_eval_suite --json

# 运行全仓七合一硬门禁（包含单测与离线黄金评测）
.venv/bin/python -B scripts/verify_repo.py --check-diff
```

## 二、L1–L4 Tool 系统专项评测与 CI

核心文件：
- [`evals/tools/cases.py`](tools/cases.py)：7 条 L3/L4 自文档化评测用例与代码判分器
- [`evals/tools/runner.py`](tools/runner.py)：L1–L4 统一调度器与层级化 Span 采集
- [`evals/tools/reporter.py`](tools/reporter.py)：三格式报告渲染（`latest.html` / `latest.md` / `latest.json`，输出至 `evals/tools/reports/`，已入 `.gitignore`）
- [`evals/tools/run_tool_eval.py`](tools/run_tool_eval.py)：L1–L4 CLI 入口
- [`evals/tools/run_refactor_benchmark.py`](tools/run_refactor_benchmark.py)：L2 多阶段状态机与跨实例断点续跑基准
- [`.github/workflows/tool-eval.yml`](../.github/workflows/tool-eval.yml)：GitHub Actions 双阶段（离线 L1–L2 + DeepSeek API L1–L4）自动化流水线

运行命令：

```bash
# 离线确定性 Tool 评测（L1 + L2，无需 API Key）
.venv/bin/python -B -m evals.tools.run_tool_eval --layers l1,l2

# 真实 DeepSeek API 全量 L1–L4 评测（需配置 DEEPSEEK_API_KEY）
.venv/bin/python -B -m evals.tools.run_tool_eval --layers all --model deepseek-flash
.venv/bin/python -B -m evals.tools.run_tool_eval --layers l3,l4 --model deepseek-v4-pro --cases l3_edit_disambiguation,l4_bugfix_and_test
```

## 三、Skill 平台化 V2 专项评测（零 API Key）

入口：[`evals/skills/run_skill_eval.py`](skills/run_skill_eval.py)

离线确定性验证五大维度并输出结构化量化指标（1,000 Skill P50/P95 延迟、`Recall@5`、`MRR`、缓存命中率、安全拦截与版本回滚断言）：
1. `scale_1000_discovery`：1,000 Skill 建索引耗时、L0+L1 P50/P95 延迟（`< 50ms`）、避免全量 Embedding、高频归一化缓存命中率 `100%` 并跳过 L2 Selector。
2. `retrieval_quality_and_hyde`：L1 与 L1+L2 `Recall@5`/`MRR`，以及 Sidecar HyDE `synthetic_queries` 与 `record_outcome` 反哺 `golden_queries` 召回增益。
3. `rbac_and_security_guards`：`select()`/`load()` 双层鉴权拦截越权角色/Agent 与缺依赖工具；YAML Alias 炸弹、符号链接、`.versions/` 与敏感路径 100% 拦截。
4. `versioning_rollback_and_pinning`：SemVer 升级 → 会话粘性锁定旧版 → 原子回滚 → `skills.lock.json` 篡改校验 → `check_trigger_conflicts()` 冲突与回归检测。
5. `opensource_ingestion_compat`：Claude Code / Codex 裸 `SKILL.md` 零侵入导入（原文件字节不变）、确定性 Sidecar 元数据提取与自然语言召回。

运行命令：

```bash
# 运行 Skill 平台化 V2 五维离线专项评测（文本摘要 / JSON 量化指标）
.venv/bin/python -B -m evals.skills.run_skill_eval
.venv/bin/python -B -m evals.skills.run_skill_eval --json
```
