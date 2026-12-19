# MiniCC Harness

基于 Python 五层单向架构（`app -> client -> runtime -> harness -> adapters`）的轻量 CLI Agent Harness，聚焦真实研发任务下的交付质量、安全边界与 Token 效率。

![MiniCC 常驻全屏主界面与折叠工具流](docs/assets/overview-chat.png)

## 特性

- **常驻全屏 TUI**：圆角输入区、底栏实时状态（审批策略、模式、模型、`ctx` 占比）、默认单行折叠工具流（`Ctrl+O` 展开），以及不污染对话的 `/` 交互面板。
- **可控的 Agent 循环**：支持 `normal` / `plan` / `goal` 三种模式与原子检查点跨进程续跑（`/resume`）。
- **静动分离 Context 与记忆**：稳定前缀与动态区分离装配以提升 Prompt Cache 命中率；超水位自动摘要持久化，支持 `/compact` 手动压缩；跨会话长期记忆基于 `jieba` + BM25 + 本地向量混合检索。
- **安全边界与内联审批**：目录 `fd + O_NOFOLLOW` 隔离文件读写、macOS `sandbox-exec` Seatbelt 沙箱执行；沙箱外提权（`allow_unsandboxed=True`）即使在 `auto` 模式下也强制人工审批。
- **可扩展生态**：支持 `SKILL.md` 技能包按需加载、`stdio` MCP Server 接入、多模型热切换与上下文隔离的 SubAgent 委派。

<details>
<summary>查看更多界面（沙箱提权审批 · 命令菜单与预算面板）</summary>

#### Goal 模式与内联沙箱提权审批

![MiniCC Goal 模式与内联沙箱提权审批](docs/assets/hitl-sandbox-approval.png)

#### 全屏 `/` 命令菜单与 `/context` 静动分离预算面板

![MiniCC 斜杠命令菜单与 Context 预算面板](docs/assets/slash-tui-menus.png)

</details>

## 快速开始

需要 Python 3.11+（已在 macOS + Python 3.14 验证）：

```bash
# 1. 安装依赖
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. 复制模型配置模板并导出 API Key（本地 models.json 不纳入 Git）
cp models.example.json models.json
export DEEPSEEK_API_KEY="your-api-key"

# 3. 启动
.venv/bin/python -B -m src.app.chat
```

常用入口：

- `Shift+Tab` 切换审批策略（`default` / `auto`） · `Ctrl+O` 展开或折叠工具详情 · `/` 呼出命令菜单（完整列表见 `/help`）
- 启动选项（`--mode`、`--chat-only`、`--resume`、`--sync-budgets`）见 `--help`

## 验证与打包

```bash
# 全项仓库门禁
.venv/bin/python scripts/verify_repo.py

# 本地打包并激活当前版本
.venv/bin/python scripts/release.py build
```

## 文档导航

- [系统架构与代码拓扑](docs/architecture.md)
- [工程规范（编码 / Review 防线 / Git / 门禁 / 发版）](docs/rules/README.md)
- [架构决策记录（Agent Notes）](.agents/notes/README.md)
- [模型与 MCP 配置模板](models.example.json) · [Python 依赖](requirements.txt)
