# Release 打包与版本治理规范

本规范定义 MiniCC 的标准化编译导出流程、固定发布目录与版本收敛约束，所有本地试跑与正式发版均须遵循。

## 一、固定发布目录与全局入口

所有导出产物统一沉淀到仓库内 `releases/`（已在 `.gitignore` 中忽略，不污染 Git），严禁散落到随机或临时目录：

```text
releases/
├── v<semver>/
│   ├── minicc_harness-<semver>-py3-none-any.whl  # 标准 Wheel（内嵌 models.default.json）
│   ├── manifest.json                             # version / git_commit / git_dirty / built_at / sha256
│   ├── venv/                                     # 该版本独立隔离运行环境
│   └── minicc                                    # 追迹软链的独立启动包装脚本
└── current -> v<semver>                          # 永远指向当前激活版本
```

- 全局入口固定为 `~/.local/bin/minicc -> <repo>/releases/current/minicc`。
- 切换 `releases/current` 即自动切换全局 `minicc` 版本，支持在任意工作目录直接运行。

## 二、版本收敛硬约束（防版本泛滥）

1. **未验收 / 未 `git commit` 前，原地覆盖当前版本**：
   - 处于本地开发、实测、修 Bug 迭代阶段时，直接运行 `.venv/bin/python scripts/release.py build`（不递增 `--version`），**原地覆盖**当前 `releases/v<version>/`。
   - 严禁每修一个小缺陷就递增一次版本号，导致 `releases/` 中堆积大量中间废包。
2. **仅在验收通过并准备 `git commit` 时，正式定格版本**：
   - 确认功能与回归测试全部通过后，再以最终版本号重新构建一次 `v<version>` 并提交 Git；此版本才视为正式保存的历史版本。
   - 若对应 `git tag v<version>` 已存在，`release.py build` 默认拒绝覆盖（必须递增 `--version`），防止误改已封版历史。
3. **进入下一开发周期才递增版本号**：
   - 只有在上一版本已 `git commit` 定格后，开启新需求或新一轮修复时，才通过 `--version <next>` 切到新版本号。

## 三、常用命令

```bash
# 本地迭代：原地覆盖构建并激活 pyproject.toml 当前版本
.venv/bin/python scripts/release.py build

# 开启新版本周期：更新 pyproject.toml 版本并构建新版本目录
.venv/bin/python scripts/release.py build --version 0.1.2

# 查看所有已导出版本、对应 Git Commit 与当前激活状态
.venv/bin/python scripts/release.py list

# 一键切换或回退全局 minicc 到指定历史版本
.venv/bin/python scripts/release.py use 0.1.1
```
