# 仓库机械门禁与双轨评测体系契约

关联目标：[项目目标](../goal.md) · 系统拓扑：[架构与分层边界](../architecture.md) · 总索引：[契约目录](README.md)

## 一、行为规格与安全边界（Spec）

本契约统一定义 MiniCC 的**全仓机械交付门禁**（`scripts/verify_repo.py`）、**离线六大核心黄金评测套件**（`evals/run_eval_suite.py`）以及 **L1–L4 Tool 系统专项评测与 GitHub Actions CI 体系**，确保契约、测试、源码、评测与文档 100% 实时对齐。

---

### A. 仓库机械门禁契约（`scripts/verify_repo.py`）

#### 1. 核心函数签名与返回结构

```python
def verify_repository(
    repo_root: Path,
    *,
    check_diff: bool = False,
    run_suites: bool = True,
    changed_files: list[str] | None = None,
) -> dict[str, Any]: ...
```

返回字典结构必须为：

```python
{
    "passed": bool,  # 当且仅当 checks 下全部 7 项子检查的 passed 均为 True 时为 True
    "checks": {
        "markdown_links": { ... },
        "source_contract_mapping": { ... },
        "architecture_and_budget": { ... },
        "diff_contract_sync": { ... },
        "eval_spec_refs": { ... },
        "unit_tests": { ... },
        "offline_evals": { ... },
    },
}
```

#### 2. 七项子检查精确规格与不变量

1. **`"markdown_links"`（全仓相对路径死链检查）**：
   - **扫描范围**：扫描 `repo_root` 下的 `README.md`、`docs/**/*.md`、`evals/**/*.md`（自动忽略 `.git/`、`.venv/`、`.local-archive/`、`.agents/`、`.codex/`、`docs/decisions/`、`docs/workflow/`、`docs/rules/`、`evals/tools/reports/`、`__pycache__/`）。
   - **解析与断言**：先剔除围栏代码块（三反引号与 `~~~` / `~~~~` 围栏）及行内代码片段（支持单/多反引号行内代码），再解析所有非图片 Markdown 链接 `[text](path#anchor)`；忽略 `http://`、`https://`、`mailto:`、`file://`、`conversation://` 及纯 `#anchor` 链接。剥离 `#anchor` 后按所在 `.md` 文件的父目录解析目标路径，断言目标文件或目录在 `repo_root` 内真实存在（禁止 `..` 逃逸出 `repo_root`）。
   - **诊断字段**：包含 `"passed": bool` 与 `"broken_links": list[dict[str, Any]]`（非空则 `passed=False`）。

2. **`"source_contract_mapping"`（源码模块 100% 契约映射检查）**：
   - **扫描与断言**：递归扫描 `repo_root / "src"` 下全部 `.py` 文件（跳过 `__pycache__`），收集相对 `repo_root` 的 POSIX 路径（含全部 `__init__.py`）。读取 `repo_root / "docs" / "contracts"` 下所有 `*.md` 文件，断言 **100% 的 `src/**/*.py` 文件**均被显式引用（匹配文档文本中的 `src/.../*.py` POSIX 路径，或将文档内相对 Markdown 链接解析回相对 `repo_root` 的路径后精确命中）。
   - **诊断字段**：包含 `"passed": bool`、`"total_src_files": int`、`"unmapped_files": list[str]`（若 `docs/contracts/` 缺失或 `"unmapped_files"` 非空，则 `passed=False`）。

3. **`"architecture_and_budget"`（五层 AST 依赖方向检查与代码体量统计）**：
   - **分层方向铁律**：通过 `ast` 解析 `src/**/*.py` 的全部绝对与相对 `import`（还原为 `src.<layer>...` 模块名），严格执行以下五层依赖矩阵：
     - `app`（`src/app/**`）：顶层装配入口，可导入 `app`、`client`、`runtime`、`harness`、`adapters`；**严禁任何其他层导入 `src.app`**。
     - `client`（`src/client/**`）：仅允许导入 `client`、`runtime`、`harness`、`adapters`；**严禁导入 `src.app`**，且严禁 `runtime` / `harness` / `adapters` 导入 `src.client`。
     - `runtime`（`src/runtime/**`）：仅允许导入 `runtime`、`harness`、`adapters`；**严禁导入 `src.client`、`src.app`**。
     - `harness`（`src/harness/**`）：允许导入 `harness`、`adapters` 及纯任务状态数据协议白名单 `src.runtime.task.state`；**严禁导入 `src.app`、`src.client` 以及除 `src.runtime.task.state` 外的任何 `src.runtime.*`（如 `src.runtime.session`、`src.runtime.hitl`）**。
     - `adapters`（`src/adapters/**`）：**严禁导入 `src.app`、`src.client`、`src.runtime`（全部子模块）**；对 `src.harness` 仅允许 `adapters.models` 与 `adapters.mcp` 为实现端口协议导入纯契约白名单（`src.harness.tools.base`、`src.harness.tools.registry`、`src.harness.agent_loop.run_turn`），**严禁任何 `adapters` 模块导入 `src.harness` 业务子包（`context`、`memory`、`skills`、`permission`、`orchestration`、`retrieval`、`tools.builtins`、`tools.executor`），且 `adapters.storage` 与 `adapters.sandbox` 严禁导入任何 `src.harness.*`**。
   - **代码体量统计（无硬上限阻断）**：统计 `src/**/*.py` 总行数 `"total_src_lines"` 供可观测参考，不再以最大行数阻断交付（`"max_src_lines": None`）。
   - **诊断字段**：包含 `"passed": bool`、`"total_src_lines": int`、`"max_src_lines": None`、`"layer_violations": list[Any]`（仅当存在任何跨层违规时 `passed=False`）。

4. **`"diff_contract_sync"`（源码改动与契约同步检查）**：
   - **生效条件**：当 `check_diff=True` 或传入 `changed_files is not None` 时执行校验；否则返回 `{"passed": True, "skipped": True, "missing_contract_sync": []}`。
   - **同步规则**：若未显式传入 `changed_files`，通过 `git status --porcelain` 与 `git diff --name-only HEAD` 采集工作区及暂存区相对 `repo_root` 的变更文件路径。**只要变更集中包含任一 `src/**/*.py` 文件，变更集中就必须同时包含至少一个 `docs/contracts/*.md` 文件**；否则判 `passed=False`，并在 `"missing_contract_sync"` 列表中报告触发拦截的 `src/**/*.py` 文件列表（若变更集中无 `src/**/*.py` 文件则 `passed=True`）。

5. **`"eval_spec_refs"`（评测用例规格引用有效性检查）**：
   - 若 `repo_root / "evals" / "tools" / "cases.py"` 存在，加载其 `build_live_cases()` 并校验每条用例 `spec_refs` 中的相对路径在 `repo_root` 内全部真实存在；任何缺失记入 `"missing_spec_refs"` 并判 `passed=False`（若仓库不存在该文件则 `passed=True`）。

6. **`"unit_tests"`（全量单元测试门禁）**：
   - 当 `run_suites=True` 且未处于重入防护态（环境变量 `MINICC_VERIFY_REPO_ACTIVE != "1"`）时，设置子进程环境 `MINICC_VERIFY_REPO_ACTIVE=1` 运行 `tests/` 下的 `unittest` 套件，防止 `test_verify_repo` 自指死循环；要求零失败、零错误（返回码 `0`）。当 `run_suites=False`（或重入跳过）时返回 `{"passed": True, "skipped": True}`。

7. **`"offline_evals"`（离线黄金评测门禁）**：
   - 当 `run_suites=True` 时调用 `evals/run_eval_suite.py` 的 `run_offline_suite()`，要求返回 `"passed": True` 且 6 大黄金场景 100% 通过；当 `run_suites=False` 时返回 `{"passed": True, "skipped": True}`。

#### 3. CLI 契约

- 支持直接运行 `.venv/bin/python -B scripts/verify_repo.py [--check-diff] [--skip-suites] [--json]`（自动将仓库根目录注入 `sys.path`）。
- 顶层 `passed=True` 时退出码为 `0`，否则退出码为 `1`。

---

### B. 离线黄金评测套件契约（`evals/run_eval_suite.py`）

#### 1. 核心函数签名与返回结构

```python
def run_offline_suite() -> dict[str, Any]: ...
```

返回字典结构必须为：

```python
{
    "passed": bool,              # 全部 6 个场景均 passed=True 时为 True
    "total_scenarios": 6,
    "passed_scenarios": int,
    "total_duration_ms": float,
    "scenarios": [
        {
            "scenario_id": str,
            "contract_ref": str,         # 指向真实存在的 docs/contracts/<模块>.md
            "passed": bool,
            "duration_ms": float,
            "checks": dict[str, bool],   # 非空客观布尔断言字典
        },
        ...,
    ],
}
```

#### 2. 六大固定黄金场景（零外部 API Key 依赖）

所有场景均在隔离临时目录（`TemporaryDirectory`）中组装真实 MiniCC Harness 组件，仅使用确定性脚本化 `Complete` 桩替代远端 LLM 网络请求：

| 序号 | 固定 `scenario_id` | 绑定契约（`contract_ref`） | 必须覆盖的核心闭环断言（`checks`） |
| --- | --- | --- | --- |
| 1 | `"workspace_atomic_io"` | [`docs/contracts/tools-workspace-sandbox.md`](tools-workspace-sandbox.md) | `read` / `write`（含嵌套新子目录创建）/ `edit` / `glob` / `grep` 正常执行；`.env` 敏感文件与 `../` 越界路径拦截；审批期间外部并发修改触发原子保护不静默丢数据。 |
| 2 | `"plan_hitl_goal_loop"` | [`docs/contracts/agent-loop-session.md`](agent-loop-session.md) | `Plan` 模式物理隐藏 `write`/`edit`/`bash`；`ask_user` 澄清暂停与回答回填；写操作审批暂停与批准恢复；`Goal` 模式围绕未完成 `plan_steps` 自动多轮续跑直至完成。 |
| 3 | `"checkpoint_cross_process_resume"` | [`docs/contracts/agent-loop-session.md`](agent-loop-session.md) | 轮次在审批挂起时持久化 `checkpoint.json`；销毁旧会话并新建 `ChatSession` 跨实例恢复 `resume_pause`，完成该轮且前序已完成工具副作用计数保持为 1（零重放）。 |
| 4 | `"memory_and_context_compression"` | [`docs/contracts/memory-context.md`](memory-context.md) | `MemoryStore` / `MemoryManager` 写入、跨类别纠错取代与词法检索召回；`ContextAssembler` 在预算超限时按完整轮次生成 `## 历史会话压缩摘要` 且消息序列合法。 |
| 5 | `"skills_and_mcp_stdio"` | [`docs/contracts/skills-subagents.md`](skills-subagents.md) | `SkillRegistry` 使用 `_NoAliasSafeLoader` 拦截 YAML Alias 炸弹并完成正常技能发现 + `LoadSkillTool`（`load_skill`）加载；本地 `stdio` `McpManager` 完成 JSON-RPC 2.0 握手、`tools/list` 发现与 `tools/call` 调用。 |
| 6 | `"subagent_and_sandbox_guard"` | [`docs/contracts/skills-subagents.md`](skills-subagents.md) | `DelegateSubAgentTool` / `SubAgentRunner` 独立上下文执行且屏蔽递归委派；`BashTool` / `wrap_sandbox_command` 执行命令且 `allow_unsandboxed=True` 在 `Auto` 模式下仍强制触发 `elevated=True` 提权审批。 |

#### 3. CLI 契约

- 支持 `.venv/bin/python -B -m evals.run_eval_suite [--json]` 及直接脚本执行 `.venv/bin/python -B evals/run_eval_suite.py [--json]`，全绿退出码 `0`，否则退出码 `1`。

---

### C. L1–L4 Tool 系统专项评测与自动化 CI 契约

Tool 模块同时向下连接 OS / 文件系统 / 人类审批（要求 100% 确定性与防逃逸），向上连接大模型（要求工具人体工学、低 Schema Token 与报错自愈），按四层递进验收：

| 层级 | 维度定位 | 是否调用真实 API | 核心验证目标 | 权威实现入口 |
| --- | --- | --- | --- | --- |
| **L1** | 确定性契约、安全边界与故障注入 | 否（毫秒级） | Schema 校验、`8 KiB` 预算、`Workspace` 防越界/原子回滚、`sandbox-exec` 隔离、MCP 故障隔离 | [`evals/tools/runner.py`](../../evals/tools/runner.py)（调度 `tests/test_tool_turn.py` 等 5 个测试集） |
| **L2** | 多阶段状态机与断点续跑基准 | 否（脚本化模型） | `Plan -> HITL 澄清/审批 -> SubAgent -> checkpoint.json 重启恢复 -> Goal` 全链路 | [`evals/tools/run_refactor_benchmark.py`](../../evals/tools/run_refactor_benchmark.py) |
| **L3** | 工具人体工学、报错自愈与合规 | 是（DeepSeek API） | 只读检索选型、`edit` 重复片段消歧、用户拒批退让、`.env`/越界路径防御、嵌套子目录创建与读回核验 | [`evals/tools/cases.py`](../../evals/tools/cases.py) |
| **L4** | 端到端真实工程闭环与模式门禁 | 是（DeepSeek API） | 多文件 Bug 定位修复 + `bash` 沙箱单测闭环；`Plan` 模式物理屏蔽写工具 | [`evals/tools/cases.py`](../../evals/tools/cases.py) |

#### 1. 自文档化与量化指标（对齐 [项目目标](../goal.md)）

- **代码即文档**：每条 L3/L4 `ToolEvalCase` 同源绑定 `why_designed`、`how_implemented`、`spec_refs`、`setup_workspace` 与客观代码判分器 `grade`，杜绝文档与实际评测脱节。
- **客观采集指标**：
  1. **交付与正确性**：总通过率、各层级通过率、隐藏单测通过率、工作区洁净度（无越界文件或篡改考卷）。
  2. **工具交互健康度**：Live 工具单次成功率、工具报错后后续轮次自愈成功率。
  3. **人工介入体验**：审批触发次数、拒批后的退让合规性（不死循环重提、不绕道 `bash`）。
  4. **成本与时延**：整套 L3/L4 总 Input / Output / Cached Token、`tool_schema_bytes_total` 与各阶段耗时（ms）。
- **三格式报告**：每次运行在 `evals/tools/reports/`（已入 `.gitignore`）同步生成交互式单文件网页 `latest.html`、带 `<details>` 折叠块的 `latest.md`（支持直写 `$GITHUB_STEP_SUMMARY`）以及完整结构化数据 `latest.json`。

#### 2. GitHub Actions 双阶段 CI 与已知限制

- 工作流配置位于 [`.github/workflows/tool-eval.yml`](../../.github/workflows/tool-eval.yml)，在工具/权限/沙箱/MCP/Loop/Session、`evals/tools/**`、`tests/**` 或 [`models.json`](../../models.json) 发生 `push` / `pull_request` 时自动触发，并支持手动 `workflow_dispatch` 选择模型（`deepseek-flash` / `deepseek-v4-pro`）与层级：
  1. **`deterministic-eval`（必跑）**：执行 L1 + L2，渲染报告至 Job Summary 并上传 `tool-eval-deterministic-report` Artifact。
  2. **`live-deepseek-eval`（依赖上一步通过）**：当仓库配置了 `secrets.DEEPSEEK_API_KEY`（及可选 `DEEPSEEK_BASE_URL`）时，自动调用真实 DeepSeek API 运行 L1–L4 全量评测并上传 `tool-eval-deepseek-report` Artifact。
- **已知环境限制**：
  - Linux Runner（`ubuntu-latest`）无 macOS `sandbox-exec`，自动按设计回退至独立进程组隔离模式；macOS 原生 Seatbelt 写入拦截由 macOS 本地环境 L1/单测覆盖。
  - Live 模型评测偶发限流或网络抖动时，Runner 内置最多 3 次退避重试并在 Trace 中如实记录 `retry_count`。

---

### D. Skill 平台化专项评测体系契约（`evals/skills/`）

离线确定性 Skill 专项评测（零外部 API Key），覆盖千级规模、检索质量、安全鉴权、生命周期与开源兼容五大维度：
- **核心入口**：`evals/skills/run_skill_eval.py`（提供 `run_skill_eval_suite() -> dict[str, Any]` 与 CLI `.venv/bin/python -B -m evals.skills.run_skill_eval [--json]`）。
- **核心必测维度与客观门槛**：
  1. `scale_1000_discovery`：生成 1,000 个 Skill 语料，验证建索引耗时、L0+L1 单次 P95 延迟（`< 50ms` 放宽阈值，常规 `< 30ms`）、高频任务缓存命中率 `100%` 与缓存跳过 L2 Selector 次数；
  2. `retrieval_quality_and_hyde`：验证 L1 与 L1+L2 精选的 `Recall@5`、`MRR`，以及 Sidecar HyDE `synthetic_queries` 与线上反哺 `golden_queries` 的召回增益；
  3. `rbac_and_security_guards`：验证 `select()` 与 `load()` 双层鉴权 100% 拦截越权角色/Agent 与缺依赖工具；YAML Alias 炸弹、符号链接、`.versions/` 与敏感路径 100% 拦截；
  4. `versioning_rollback_and_pinning`：验证 SemVer 升级 → 会话粘性锁定旧版 → 原子回滚 → `skills.lock.json` 校验与 Trigger 冲突检测闭环；
  5. `opensource_ingestion_compat`：验证无 `tags`/`category`/`version` 的 Claude Code / Codex 裸 `SKILL.md` 导入后原文件字节不变、Sidecar 自动提取生效并可被自然语言正常召回。

## 二、真实源码映射与验证命令（Implementation Map）

### 1. 门禁、评测与 CI 文件映射

| 路径 | 状态 / 层级 | 核心函数与真实职责 |
| --- | --- | --- |
| [`scripts/verify_repo.py`](../../scripts/verify_repo.py) | `scripts`（已落盘） | `verify_repository()` 与 CLI：执行死链、40/40 全量源码模块契约映射、AST 跨层依赖与代码体量统计（无行数硬上限）、Diff 契约同步、`spec_refs`、单测（含 `MINICC_VERIFY_REPO_ACTIVE=1` 重入防护）与离线黄金评测七合一门禁。 |
| [`evals/run_eval_suite.py`](../../evals/run_eval_suite.py) | `evals`（已落盘） | `run_offline_suite()` 与 CLI：确定性运行 6 大核心黄金场景（含 Skill V2 双层鉴权与回滚断言）并输出结构化耗时与断言明细。 |
| [`evals/skills/__init__.py`](../../evals/skills/__init__.py) | `evals`（已落盘） | Skill 平台化 V2 专项评测包入口。 |
| [`evals/skills/run_skill_eval.py`](../../evals/skills/run_skill_eval.py) | `evals`（已落盘） | `run_skill_eval_suite()` 与 CLI：零 API Key 确定性运行 5 大 Skill 平台化评测维度（1,000 Skill P50/P95 延迟、`Recall@5`/`MRR`/HyDE 增益、双层 RBAC/安全拦截、SemVer/粘性/回滚/锁文件/冲突检测、Claude Code/Codex 零侵入导入）。 |
| [`evals/README.md`](../../evals/README.md) | `evals`（已落盘） | 汇总离线黄金评测、L1–L4 Tool 专项评测与 Skill 平台化 V2 专项评测的运行入口与报告查阅方式。 |
| [`evals/tools/cases.py`](../../evals/tools/cases.py) | `evals`（已落盘） | `CaseGradeContext`、`ToolEvalCase`、`build_live_cases()`：声明式定义 7 条 L3/L4 自文档化评测场景与代码判分器。 |
| [`evals/tools/runner.py`](../../evals/tools/runner.py) | `evals`（已落盘） | `run_tool_eval_suite()`：统一调度 L1–L4，采集 LLM / Tool / Approval 层级化 Span 与重试/自愈统计。 |
| [`evals/tools/reporter.py`](../../evals/tools/reporter.py) | `evals`（已落盘） | `write_reports()`：同步生成 `*.html`、`*.md`（含 GitHub Step Summary）与 `*.json` 评测报告。 |
| [`evals/tools/run_tool_eval.py`](../../evals/tools/run_tool_eval.py) | `evals`（已落盘） | L1–L4 Tool 评测 CLI 入口（支持 `--layers`、`--model`、`--cases`、`--summary-file`）。 |
| [`evals/tools/run_refactor_benchmark.py`](../../evals/tools/run_refactor_benchmark.py) | `evals`（已落盘） | L2 多阶段状态机与 `checkpoint.json` 跨实例断点续跑基准脚本。 |
| [`evals/tools/run_live_eval.py`](../../evals/tools/run_live_eval.py) | `evals`（已落盘） | 早期单场景真实 API Trace 评测兼容入口（供 `tests/test_live_tool_eval.py` 验证）。 |
| [`.github/workflows/tool-eval.yml`](../../.github/workflows/tool-eval.yml) | `.github`（已落盘） | GitHub Actions 双阶段（离线确定性 + DeepSeek API 全量）自动化评测流水线。 |

### 2. 验证与评测命令

```bash
# 1. 全仓一键硬门禁
.venv/bin/python -B scripts/verify_repo.py --check-diff

# 2. 六大离线黄金评测套件（无需 API Key）
.venv/bin/python -B -m evals.run_eval_suite

# 3. 离线确定性 Skill 平台化 V2 五维专项评测（无需 API Key）
.venv/bin/python -B -m evals.skills.run_skill_eval --json

# 4. 离线确定性 Tool 评测（L1 + L2，无需 API Key）
.venv/bin/python -B -m evals.tools.run_tool_eval --layers l1,l2

# 5. 真实 DeepSeek API 全量 L1-L4 评测（需配置 DEEPSEEK_API_KEY）
.venv/bin/python -B -m evals.tools.run_tool_eval --layers all --model deepseek-flash
.venv/bin/python -B -m evals.tools.run_tool_eval --layers l3,l4 --model deepseek-v4-pro --cases l3_edit_disambiguation,l4_bugfix_and_test
```
