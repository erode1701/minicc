# MiniCC

MiniCC 是通用 Agent Harness。现阶段用学校和个人项目中的真实任务验证交付质量、用户介入次数和总 Token。详见[项目目标](docs/goal.md)与[架构和代码目录](docs/architecture.md)。

安装 [Python 依赖](requirements.txt) 并配置 `DEEPSEEK_API_KEY` 后，通过 `.venv/bin/python -B -m src.app.chat` 开始多轮对话。模型在 [models.json](models.json) 中注册，选用与会话恢复见 [Agent Loop 与会话契约](docs/contracts/agent-loop-session.md)；工作区工具、沙箱与审批边界见 [工具、工作区与沙箱契约](docs/contracts/tools-workspace-sandbox.md)。

## 文档与评测导航

仓库聚焦核心代码、模块契约与自动化评测：

- [系统架构与目录拓扑](docs/architecture.md)
- [项目目标](docs/goal.md)
- [模块契约总索引](docs/contracts/README.md)
- [仓库门禁与评测体系](docs/contracts/repo-verification-evals.md)
- [评测入口说明](evals/README.md)
