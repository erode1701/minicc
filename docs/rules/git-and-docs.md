# Git 提交与文档规范

## 一、Git 提交参考格式

采用 Conventional Commits 精简格式，标题描述使用中文：

```text
<type>(<scope>): <简明中文描述>
```

- **常用 `type`**：
  - `feat`：新功能或新能力
  - `fix`：缺陷修复
  - `refactor`：不改变外部行为的重构
  - `docs`：文档或注释更新
  - `test`：单测或评测补充
  - `chore`：脚本、依赖、配置等杂项
- **`scope`（可选）**：受影响模块，如 `loop`、`tools`、`memory`、`skills`、`docs`。
- **示例**：
  - `feat(tools): 支持 read_file 按行号分段读取`
  - `fix(session): 修复 checkpoint 恢复时重复执行已完成工具`
  - `docs: 精简 docs 目录结构并适配中文 AGENTS.md`
- **提交纪律**：`git commit` 与 `git push` 须先获用户明确授权。

## 二、文档卫生

> 后续按需沉淀（当前基线：相对链接保持零死链，改完运行 `.venv/bin/python scripts/verify_repo.py` 验证）。
