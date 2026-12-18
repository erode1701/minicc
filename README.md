# MiniCC Harness

MiniCC 是一个基于 Python 五层单向架构（`app -> client -> runtime -> harness -> adapters`）的通用 CLI Agent Harness，聚焦真实任务下的交付质量、用户介入次数与总 Token 效率。

## 快速开始

```bash
# 1. 安装依赖（建议使用项目虚拟环境 .venv）
.venv/bin/pip install -r requirements.txt

# 2. 复制模型配置模板并设置 API Key（本地 models.json 不纳入 Git）
cp models.example.json models.json
export DEEPSEEK_API_KEY="your-api-key"

# 3. 启动终端多轮对话
.venv/bin/python -B -m src.app.chat
```

常用验证：

```bash
# 运行五合一仓库门禁（死链 / 五层依赖 / 评测引用 / 全量单测 / 离线黄金评测）
.venv/bin/python scripts/verify_repo.py
```

## 目录概览

```text
minicc-harness/
├── src/                # 五层核心源码（app / client / runtime / harness / adapters）
├── tests/              # 单元测试与边界回归套件
├── evals/              # 离线黄金评测、Skill V2 与 L1-L4 Tool 专项评测
├── scripts/            # 仓库机械门禁脚本（verify_repo.py）
├── docs/               # 架构拓扑、规范目录（rules/）与预留子系统目录（subsystems/）
├── tasks/              # 当前活跃任务的 Spec 与执行方案（完成后择优归档至 .agents/notes/）
└── .agents/            # 项目级 Skills（skills/）与架构决策记录（notes/）
```

## 文档与入口导航

- [系统架构与代码拓扑](docs/architecture.md)
- [文档分层与写作标准](docs/AGENTS.md)
- [工程规范（编码 / Review 防线 / Git）](docs/rules/README.md)
- [架构决策记录（Agent Notes）](.agents/notes/README.md)
- [模型与 MCP 配置模板](models.example.json) · [Python 依赖](requirements.txt)
