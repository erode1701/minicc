# MiniCC 系统架构、代码拓扑与依赖边界

文档分层归属见 [docs/AGENTS.md](AGENTS.md)，工程规范与 Review 防线见 [docs/rules/](rules/README.md)。

## 一、运行形态与五层单向架构

MiniCC 采用本地五层单向架构（`app` -> `client` -> `runtime` -> `harness` -> `adapters`），共 **41 个核心 Python 源码模块**（由 `scripts/verify_repo.py` AST 静态门禁保证零跨层违规）：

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

- **数据与控制流**：`app/chat.py` 读取本地 `models.json`（模板见 [`models.example.json`](../models.example.json)）并完成全栈依赖注入；`client` 接收终端输入与斜杠命令，驱动 `runtime/session/chat_session.py`；`ChatSession` 维护运行模式（`normal` / `plan` / `goal`）与跨进程断点（`checkpoint.json`），调用 `harness/agent_loop/run_turn.py` 生成器状态机；每次模型请求前由 `ContextAssembler` 按预算组装 `MINICC.md`、`TaskState`、Skill 摘要、Memory 与压缩历史，经 `adapters/models/litellm_model.py` 请求模型；工具调用统一经 `ToolExecutor`、`Workspace`、`sandbox/executor.py` 与 `mcp/client.py` 受控执行。

## 二、真实代码目录拓扑（100% 对齐当前仓库）

```text
MiniCC/
├── README.md                        # 项目简介与文档入口
├── models.example.json              # 模型别名、Context 预算、Profile 与 MCP Server 配置模板（本地复制为 models.json）
├── src/                             # 产品核心源码（5 层共 41 个 .py 文件）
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
│   │   ├── skills/                  # Slim Skill 模块：扫描/BM25 精准检索/启停/安装卸载/按需加载 (4 文件)
│   │   ├── tools/                   # BaseTool/ApprovalSpec、ToolRegistry、ToolExecutor 与 9 内置工具 (12 文件)
│   │   ├── permission/              # Workspace dir_fd 隔离、敏感路径拦截与原子交换 (2 文件)
│   │   └── orchestration/subagents/ # 四角色上下文隔离 SubAgentRunner 与委派工具 (1 文件)
│   └── adapters/
│       ├── models/litellm_model.py  # LiteLLM 模型补全适配与懒加载本地 FastEmbed 工厂
│       ├── mcp/client.py            # 标准库 subprocess + JSON-RPC 2.0 over stdio MCP 客户端
│       ├── sandbox/executor.py      # macOS sandbox-exec Seatbelt 策略生成与进程包装
│       └── storage/                 # json_file.py（state_root/flock/原子 JSON）与 trace_log.py（JSONL Trace 日志） (2 文件)
├── tests/                           # 单元测试与逆风边界回归套件（unittest）
├── evals/                           # 离线黄金评测套件、Skill V2 专项评测与 L1-L4 Tool 专项评测体系
│   ├── README.md                    # 评测导航入口（离线六大黄金场景 + L1-L4 Tool + Skill V2 专项）
│   ├── run_eval_suite.py            # 离线六大核心黄金评测套件（零外部 API Key）
│   ├── skills/                      # Skill 平台化 V2 五维离线专项评测（规模/检索/安全/版本/开源兼容）
│   └── tools/                       # L1-L4 用例定义、Runner、三格式报告渲染器与 CLI
├── scripts/
│   └── verify_repo.py               # 五合一仓库机械门禁（死链/AST依赖/评测引用/单测/离线评测）
├── docs/
│   ├── AGENTS.md                    # docs/ 分层归属总纲与写作红线
│   ├── architecture.md              # 本文件：五层拓扑、跨层依赖矩阵与仓库门禁说明
│   ├── rules/                       # 编码规范、Review 防线与 Git/文档卫生
│   └── subsystems/                  # 子系统详细设计目录（预留留空）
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

## 四、仓库机械门禁与测试闭环

每次核心改动均通过一键硬门禁 `.venv/bin/python scripts/verify_repo.py` 自动校验：全仓零死链、五层 AST 跨层依赖零违规、`evals` 规格引用有效、全量单测与 6 大离线黄金评测 100% 通过。
