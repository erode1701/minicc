# MiniCC Harness

<p align="left">
  <strong>基于 Python 五层单向架构（<code>app -> client -> runtime -> harness -> adapters</code>）的通用 CLI Agent Harness</strong><br>
  聚焦真实研发任务下的交付质量、安全边界、用户介入次数与全链路 Token 效率
</p>

---

## 核心特性

- **单一常驻全屏 TUI 与零污染交互**：圆角分割线输入区、底栏实时状态（审批策略、运行模式、当前模型、`ctx` 占比与排队提示）、单行折叠工具流（`Ctrl+O` 一键展开），以及退出后不污染对话记录的 `/` 命令菜单与全屏管理面板。
- **可暂停 / 可恢复的 Agent Loop 状态机**：支持 `normal`（标准执行）、`plan`（只读规划）、`goal`（多轮自主推进与验证）三种模式，并通过原子检查点支持跨进程断点续跑（`/resume`）。
- **静动分离 Context 与持久化压缩**：稳定前缀（系统提示词、工具清单与 `MINICC.md`）与动态区（任务状态、Skill、长期记忆）分离装配以提高 Prompt Cache 命中率；超水位时按完整轮次自动摘要并持久化，同时支持 `/compact [重点]` 手动压缩与 `--sync-budgets` 自动回填缺失模型窗口。
- **跨会话长期记忆与 Skill 精简生态**：基于静默 `jieba` 分词 + BM25 + 本地向量混合检索（支持冲突消解与纠错取代）；支持 `SKILL.md` 技能包的自然语言管理、共享目录发现、按需加载与二进制资源。
- **纵深安全边界与内联 HITL 审批**：工作区文件操作通过目录 `fd + O_NOFOLLOW` 阻断符号链接越界并采用原子替换；命令默认运行于 macOS `sandbox-exec` Seatbelt 沙箱内，任何沙箱外提权（`allow_unsandboxed=True`）即使在 `Auto` 模式下也强制内联暂停并交由人工审批。
- **MCP 与 SubAgent 编排**：标准库 `stdio` JSON-RPC 2.0 MCP 客户端，支持多模型别名热切换（模板见 [`models.example.json`](models.example.json)）以及上下文隔离的 SubAgent 委派。
- **全链路 Trace 与工程门禁**：会话级 JSONL Trace 日志与离线 HTML 可视化报告；内建 8 项仓库机械门禁（[`docs/rules/repo-gates.md`](docs/rules/repo-gates.md)）与标准化版本打包脚本（[`scripts/release.py`](scripts/release.py)）。

---

## 界面展示

> 以下展示图对应当前 **v0.1.6** 单一常驻全屏 TUI 与内联交互设计。

### 1. 常驻全屏对话主界面与单行折叠工具流

启动 Banner 显示当前模型、运行模式、工作区与离线 Trace 路径；高频工具调用默认收敛为单行摘要（`Ctrl+O` 随时展开详情），底部状态栏实时同步 `ctx` 水位与审批策略：

![MiniCC 常驻全屏主界面与折叠工具流](docs/assets/overview-chat.png)

### 2. Goal 自主推进模式与内联沙箱提权 HITL 审批

在 `/goal` 模式下围绕任务步骤与验证命令自驱推进；当工具请求跨越 macOS Seatbelt 沙箱边界（`allow_unsandboxed=True`）时，即使在 `Auto` 模式下也直接在输入区上方弹出内联审批框（支持方向键、数字快捷键与 `Esc` 拒绝）：

![MiniCC Goal 模式与内联沙箱提权审批](docs/assets/hitl-sandbox-approval.png)

### 3. 全屏 `/` 命令补全菜单与 `/context` 静动分离预算面板

输入 `/` 即弹出命令补全列表；通过 `/context`、`/tools`、`/skill`、`/mcp`、`/memory`、`/model`、`/resume` 可查看预算分布与管理运行时状态，退出后不污染聊天记录：

![MiniCC 斜杠命令菜单与 Context 预算面板](docs/assets/slash-tui-menus.png)

---

## 快速开始

### 1. 安装依赖

要求 Python 3.11+（已在 macOS + Python 3.14 验证）：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. 配置模型与 API Key

复制模板生成本地配置（`models.json` 不纳入 Git 跟踪），按需导出对应环境变量：

```bash
cp models.example.json models.json
export DEEPSEEK_API_KEY="your-api-key"

# 可选：根据 LiteLLM 本地模型表自动回填缺失的上下文窗口预算
.venv/bin/python -B -m src.app.chat --sync-budgets
```

### 3. 启动 MiniCC

```bash
# 标准交互模式启动
.venv/bin/python -B -m src.app.chat

# 以只读规划模式 (plan) 或自主推进模式 (goal) 启动
.venv/bin/python -B -m src.app.chat --mode plan
.venv/bin/python -B -m src.app.chat --mode goal

# 纯对话 + 联网检索与长期记忆模式（禁用本地工作区读写与命令工具）
.venv/bin/python -B -m src.app.chat --chat-only

# 恢复指定会话（支持完整 ID 或唯一前缀）
.venv/bin/python -B -m src.app.chat --resume <session_id>
```

### 4. 常用快捷键与斜杠命令

| 快捷键 / 命令 | 功能说明 |
| --- | --- |
| `Shift+Tab` / `/hitl` | 在 `default`（副作用工具逐项审批）与 `auto`（沙箱内免审、提权必审）间切换 |
| `Ctrl+O` / `/expand` | 切换工具调用详情的全局展开/折叠 |
| `/mode` · `/plan` · `/goal` | 在 `normal`、`plan`（只读规划）、`goal`（自主推进）模式间切换 |
| `/context` | 查看最近一次请求的静动分离装配来源与 Token 用量 |
| `/compact [保留重点]` | 手动压缩历史对话并持久化摘要 |
| `/model` | 交互式切换当前会话模型（支持多模型别名与 Provider） |
| `/tools` · `/skill` · `/mcp` | 交互式管理内置/扩展工具、技能包与 MCP Server |
| `/memory` | 交互式查看、搜索、修改或删除跨会话长期记忆 |
| `/task` | 查看或维护当前项目任务目标、计划步骤与验证命令 |
| `/resume` · `/retry` · `/new` · `/cancel` | 恢复断点会话、重试请求、归档开新会话或中止当前轮次 |

---

## 本地打包与验证门禁

```bash
# 运行仓库机械门禁（死链 / 五层 AST 依赖 / 评测引用 / 敏感信息 / 门禁同步 / 死代码提示 / 单测 / 离线黄金评测）
.venv/bin/python scripts/verify_repo.py

# 仅运行快速静态门禁
.venv/bin/python scripts/verify_repo.py --skip-suites

# 打包并激活当前版本至 releases/current（详见 Release 规范）
.venv/bin/python scripts/release.py build
.venv/bin/python scripts/release.py list
```

---

## 目录概览

```text
minicc-harness/
├── src/                # 五层核心源码（app / client / runtime / harness / adapters）
├── tests/              # 单元测试与边界回归套件
├── evals/              # 离线黄金评测、Skill V2 与 L1-L4 Tool 专项评测
├── scripts/            # 仓库门禁（verify_repo.py、gates/）与版本打包脚本（release.py）
├── docs/               # 架构拓扑、工程规范（rules/）与展示资源（assets/）
└── .agents/            # 项目级 Skills（skills/）、Hooks 与架构决策记录（notes/）
```

---

## 文档与入口导航

- [系统架构与五层依赖矩阵](docs/architecture.md)
- [文档分层与写作标准](docs/AGENTS.md)
- [工程规范（编码 / Review 防线 / Git）](docs/rules/README.md)
- [仓库机械门禁清单](docs/rules/repo-gates.md)
- [Release 打包与版本治理规范](docs/rules/release-packaging.md)
- [架构决策记录（Agent Notes）](.agents/notes/README.md)
- [模型与 MCP 配置模板](models.example.json) · [Python 依赖](requirements.txt)
