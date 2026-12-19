# Agent Note: 仓库门禁解耦、通用 Skill 拆分与文档强同步

Status: implemented

## Problem（问题与动机）

1. 原有 `scripts/verify_repo.py` 把 5 项检查和已弃用函数耦合在单个文件里，缺少密钥/隐私/死代码检测，且门禁代码与文档容易失步。
2. 原有 `.agents/skills/minicc-code-review/` 将通用代码评审流程与 MiniCC 特有约束写死在一起，项目演进时难以维护，也无法跨项目复用。

## Decision（已落地决策）

1. **通用 Skill 与项目 Rules 分离**：
   - `.agents/skills/` 保留可跨项目复用的通用 Skill：`code-review`、`code-simplifier`、`tdd`、`unslop`、`whylog`（以及本仓库笔记归档专用的 `minicc-archive-agent-notes`）。
   - MiniCC 特有的评审防线迁入 `docs/rules/defensive-patterns.md`；门禁清单集中落在 `docs/rules/repo-gates.md`。
2. **门禁解耦与文档强同步**：
   - `scripts/verify_repo.py` 改为薄 CLI 入口（支持 `--list`、`--skip-suites`、`--staged-only`、`--strict-dead-code`、`--json`）。
   - 各项检查拆入 `scripts/gates/`（`markdown_links`、`architecture`、`eval_spec_refs`、`staged_secrets`、`docs_gate_sync`、`dead_code`、`suites`），由 `scripts/gates/__init__.py` 的 `GATES` 注册表统一声明。
   - `docs_gate_sync` 强校验注册表里的 `gate_id` 集合与 `docs/rules/repo-gates.md` 表格完全一致，任何增删改名未同步文档时直接阻断。
3. **分级阻断与提交前 Hook**：
   - `staged_secrets`（拦截 `.env`、私钥、API Key、本机绝对路径、正式文档与源码引用临时任务目录）和 `docs_gate_sync` 设为 **blocking**。
   - `dead_code`（调用 `.venv` 中的 `ruff` 检查 `F401`/`F841`/`UP`、`vulture` 检查 >=80% 置信度死代码）默认设为 **advisory**，仅在显式传入 `--strict-dead-code` 时阻断。
   - `.agents/hooks.json` 挂载 `PreToolUse` 钩子（`scripts/hooks/pre_commit_check.py`），仅在命令包含 `git commit` 时触发 `verify_repo.py --skip-suites`。

## Alternatives considered（曾考虑的备选方案及落选原因）

- **继续在单个 `verify_repo.py` 内堆叠检查函数**：代码难以阅读，容易遗留无调用死代码，且无法机械校验文档同步。
- **保留项目绑定的 `minicc-code-review`**：通用流程与项目规则耦合，跨项目无法复用。
- **在每次 commit 的 Hook 中自动调用外部 LLM 审查文档**：耗时高且容易误报阻断；文档去水与大 diff 语义审查更适合按需使用 `unslop` / `code-review` 或分流给外部 Web LLM。
- **将 `dead_code` 默认设为强阻断**：可能因清理节奏打断日常提交；使用者选择定期让 AI 统一检查并清理死代码。

## Consequences / Risks（收益、代价、排障锚点与遗留缺口）

- **已验证收益**：
  - `.venv/bin/python scripts/verify_repo.py --strict-dead-code` 全项通过（`offline_evals` 当前按仓库现状 SKIP）。
  - 负例验证覆盖 `staged_secrets`（拦截临时目录引用、API Key、`.env`，放行 `models.example.json`）与 `docs_gate_sync`（文档缺失 gate_id 时报 FAIL）。
  - `ruff` 首次扫描自动修复 21 处问题（含未使用导入 `state_root` 与过期 `timezone.utc` 写法），并修复了 `dead_code.py` 在 `ruff` 全绿时误把 `All checks passed!` 计为 1 条告警的 bug。
- **下次排障与调整锚点（作者判断）**：
  - 日常提交允许 `dead_code` 放行，仅定期让 AI 集中清理死代码与过期写法。
  - 若未来门禁异常放行或误拦，先跑 `.venv/bin/python scripts/verify_repo.py --list` 与 `--json` 核对注册表与具体失败项；当发现密钥/隐私泄露或 `dead_code` 长期堆积影响维护时，再调整阻断策略。
- **遗留缺口**：
  - [ ] 终端手动执行 `git commit` 尚未挂载本地 `.git/hooks/pre-commit`（当前仅覆盖 Antigravity `PreToolUse`）。
  - [ ] 仓库当前无 `evals/run_eval_suite.py`，`offline_evals` 为 `SKIP`。
