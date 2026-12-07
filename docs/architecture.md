# MiniCC 系统架构、代码拓扑与依赖边界

长期产品目标与验收标准见 [项目目标](goal.md)，各子系统二合一权威规格与源码映射见 [模块契约总索引](contracts/README.md)，重大方案取舍见 [项目决策记录](decisions/README.md)。

## 一、运行形态与五层单向架构

MiniCC 采用本地五层单向架构（`app` -> `client` -> `runtime` -> `harness` -> `adapters`），共 **37 个核心 Python 源码模块**（总行数严格受控于 `<= 8,000` 行红线内）：

```mermaid
flowchart TD
    APP["app · 顶层启动与依赖装配 (chat.py)"] --> CLIENT["client · 终端交互与 TUI 面板"]
    APP --> RUNTIME["runtime · 会话、任务状态与 HITL 契约"]
    APP --> HARNESS["harness · Agent Loop / Context / Tools / Memory / Skills / SubAgents"]
    APP --> ADAPTERS["adapters · LiteLLM / MCP stdio / Seatbelt Sandbox / Atomic JSON"]
    CLIENT --> RUNTIME
    CLIENT --> HARNESS
    CLIENT --> ADAPTERS
    RUNTIME --> HARNESS
    RUNTIME --> ADAPTERS
    HARNESS --> ADAPTERS
```

- **数据与控制流**：`app/chat.py` 读取 [`models.json`](../models.json) 并完成全栈依赖注入；`client` 接收终端输入与斜杠命令，驱动 `runtime/session/chat_session.py`；`ChatSession` 维护运行模式（`normal` / `plan` / `goal`）与跨进程断点（`checkpoint.json`），调用 `harness/agent_loop/run_turn.py` 生成器状态机；每次模型请求前由 `ContextAssembler` 按预算组装 `MINICC.md`、`TaskState`、Skill 摘要、Memory 与压缩历史，经 `adapters/models/litellm_model.py` 请求模型；工具调用统一经 `ToolExecutor`、`Workspace`、`sandbox/executor.py` 与 `mcp/client.py` 受控执行。

## 二、真实代码目录拓扑（100% 对齐当前仓库）

```text
MiniCC/
├── AGENTS.md                        # 项目协作宪章（两道人工关卡 + 四岗分权闭环）
├── models.json                      # 模型别名、Context 预算、Profile 与 MCP Server 配置
├── src/                             # 产品核心源码（5 层共 37 个 .py 文件，<= 8,000 行）
│   ├── app/
│   │   └── chat.py                  # CLI 入口、参数解析与全栈组件依赖注入装配
│   ├── client/
│   │   ├── terminal_chat.py         # 终端多轮主循环、HITL 交互框与免 ID 斜杠命令管理
│   │   └── tui_selector.py          # prompt_toolkit 键鼠 TUI 选择器与 / 命令补全
│   ├── runtime/
│   │   ├── session/chat_session.py  # Normal/Plan/Goal 模式、Goal 续跑与 session/checkpoint 持久化
│   │   ├── task/state.py            # TaskState / PlanStep 模型与带锁存储 TaskStateStore
│   │   └── hitl/contracts.py        # ask_user 澄清提问与 update_plan 计划审批工具
│   ├── harness/
│   │   ├── agent_loop/run_turn.py   # Generator 状态机、预算检查点、去重与 resume_pause 恢复
│   │   ├── context/                 # ContextBudget、ContextAssembler 与 PromptCatalog (3 文件)
│   │   ├── memory/                  # MemoryStore、MemoryManager 与 remember/search 工具 (4 文件)
│   │   ├── retrieval/lexical.py     # Memory 与 Skill 共享静默 jieba 分词、BM25 与向量融合
│   │   ├── skills/                  # 安全 YAML 解析 SkillRegistry、在线目录与加载/安装工具 (4 文件)
│   │   ├── tools/                   # BaseTool/ApprovalSpec、ToolRegistry、ToolExecutor 与 7 内置工具 (11 文件)
│   │   ├── permission/              # Workspace dir_fd 隔离、敏感路径拦截与原子交换 (2 文件)
│   │   └── orchestration/subagents/ # 四角色上下文隔离 SubAgentRunner 与委派工具 (1 文件)
│   └── adapters/
│       ├── models/litellm_model.py  # LiteLLM 模型补全适配与懒加载本地 FastEmbed 工厂
│       ├── mcp/client.py            # 标准库 subprocess + JSON-RPC 2.0 over stdio MCP 客户端
│       ├── sandbox/executor.py      # macOS sandbox-exec Seatbelt 策略生成与进程包装
│       └── storage/json_file.py     # state_root (~/.minicc)、flock 排他锁与原子 JSON 读写底座
├── tests/                           # 单元测试与逆风边界回归套件（unittest）
├── evals/                           # 离线黄金评测套件与 L1-L4 Tool 专项评测体系
│   ├── README.md                    # 评测导航入口（离线六大黄金场景 + L1-L4 Tool 专项）
│   ├── run_eval_suite.py            # 离线六大核心黄金评测套件（零外部 API Key）
│   └── tools/                       # L1-L4 用例定义、Runner、三格式报告渲染器与 CLI
├── scripts/
│   └── verify_repo.py               # 七合一仓库机械门禁（死链/映射/AST依赖/行数/Diff/单测/评测）
├── docs/
│   ├── goal.md                      # 长期目标与用户体验验收标准
│   ├── architecture.md              # 本文件：五层拓扑、跨层依赖矩阵与研发门禁闭环
│   ├── contracts/                   # 单一事实源：二合一模块契约（上半区 Spec + 下半区源码映射）
│   ├── rules/                       # 跨任务持续有效的文档与 Git 规则
│   ├── workflow/                    # 四岗研发协作规范与环境配置说明
│   └── decisions/                   # 重大方案取舍、避坑记忆与历史归档
├── .agents/skills/minicc-dev-team/  # 四岗物理分权子智能体工作流与角色作业手册
└── .github/workflows/tool-eval.yml  # GitHub Actions 双阶段（离线 L1-L2 + DeepSeek L1-L4）CI
```

## 三、跨层依赖矩阵（由 `scripts/verify_repo.py` AST 静态卡口）

接口定义靠近消费方，具体基础设施实现由 `app/chat.py` 注入。各层 `import` 规则如下：

| 源码层级 | 允许导入的目标层 / 白名单 | 严禁导入的反向依赖红线 |
| --- | --- | --- |
| **`app`** (`src/app/**`) | `app`、`client`、`runtime`、`harness`、`adapters` | 无（自身禁止被任何下层反向导入） |
| **`client`** (`src/client/**`) | `client`、`runtime`、`harness`、`adapters` | 严禁导入 `src.app` |
| **`runtime`** (`src/runtime/**`) | `runtime`、`harness`、`adapters` | 严禁导入 `src.client`、`src.app` |
| **`harness`** (`src/harness/**`) | `harness`、`adapters` 及纯任务状态数据协议白名单 `src.runtime.task.state` | 严禁导入 `src.app`、`src.client` 及 `src.runtime.session`、`src.runtime.hitl` |
| **`adapters`** (`src/adapters/**`) | `adapters`；仅 `models` 与 `mcp` 可引用端口协议白名单（`src.harness.tools.base`、`src.harness.tools.registry`、`src.harness.agent_loop.run_turn`） | 严禁导入 `src.app`、`src.client`、`src.runtime`（全部）及 `src.harness` 其余业务子包；`storage` 与 `sandbox` 零跨层依赖 |

## 四、四岗物理分权与机械门禁闭环

本仓库遵循 [AGENTS.md](../AGENTS.md) 与 [`.agents/skills/minicc-dev-team/SKILL.md`](../.agents/skills/minicc-dev-team/SKILL.md) 定义的 **SDD -> TDD -> Code -> Eval & Doc** 四岗隔离流水线：

1. **1 号岗 `sdd-architect`**：只读调研现状与 [决策记录](decisions/README.md)，提交 `ExecPlan`；经人类 **Gate 1** 拍板后，将规格变更先行写入 `docs/contracts/<模块>.md` 上半区。
2. **2 号岗 `tdd-test-author`**：仅修改 `tests/`，依据契约编写正常与逆风边界测试并跑出真实红灯证据。
3. **3 号岗 `code-implementer`**：仅修改获批实现路径，严禁触碰 `tests/` 考卷，以最小实现令全量测试变绿。
4. **4 号岗 `eval-doc-gatekeeper`**：审查差异、原地同步 `docs/contracts/<模块>.md` 下半区源码映射与本架构文档，并运行一键硬门禁 `scripts/verify_repo.py --check-diff`（校验零死链、37/37 源码契约映射、AST 分层与 `<= 8,000` 行预算、Diff 契约同步、`evals` 引用、全量单测与 6 大离线黄金评测 100% 通过），全绿后呈交 **Gate 2** 签收报告。

## 模块文档

原分离的 `docs/specs/` 与 `docs/modules/` 已统一合并升级为单一事实源 [模块契约目录（`docs/contracts/`）](contracts/README.md)：
- [Agent Loop、会话模式、HITL 与持久化存储契约](contracts/agent-loop-session.md)
- [工具系统、工作区边界、OS 沙箱与 MCP 契约](contracts/tools-workspace-sandbox.md)
- [长期记忆、上下文装配与混合检索契约](contracts/memory-context.md)
- [技能系统与子智能体编排契约](contracts/skills-subagents.md)
- [终端交互客户端与应用装配入口契约](contracts/terminal-client.md)
- [仓库机械门禁与双轨评测体系契约](contracts/repo-verification-evals.md)
