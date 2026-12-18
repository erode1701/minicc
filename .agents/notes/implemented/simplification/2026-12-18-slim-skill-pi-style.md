---
date: 2026-12-18
title: Skill 模块 Pi 风格瘦身与多生态二进制资源支持
type: decision
modules: [skills, app, context, agent_loop, client]
status: verified
---

Status: implemented

# Skill 模块 Pi 风格瘦身与多生态二进制资源支持

> 取代已归档记录：[2026-12-08-skill-platform-v2.md](../../archived/architecture/2026-12-08-skill-platform-v2.md)

## 1. 现象与背景
- 原 Skill 平台化 V2（6 个文件约 2,520 行，占全仓近 1/4 代码量）为千级企业平台提前引入了四级漏斗检索、向量缓存、SemVer 快照回滚、Lockfile、RBAC 权限矩阵、审计日志与启发式入库，导致项目认知负担过重、难以掌控。
- 同时存在两个真实体验缺口：
  1. 无法通过自然语言让 Agent 卸载、打开或关闭 Skill；
  2. 无法识别市面上通过 `npx skills add -g` 安装到 `~/.agents/skills/` 的全局 Skill，且 GitHub 拉取遇到图片/模板等二进制文件会因强制 UTF-8 解码直接报错失败。

## 2. 真实链路与排查思路
- **调用链路**：`app/chat.py` 装配 `SkillRegistry` + `SkillsCatalogClient` 并注册 4 个工具 → `ContextAssembler._skills()` 按轮次调用 `select(query, limit)` 注入摘要 → 模型按需调用 `load_skill` / `search_skills` / `install_skill` / `manage_skill`。
- **走过的弯路**：旧版 `registry.py` 维护了倒排索引 + 向量缓存 + `_query_cache`，但每次 `load()` 写使用统计都会清空缓存，且热重载只看 `SKILL.md` mtime，复杂度高但实际收益低。
- **分界证据**：在 10–150 个 Skill 的个人/中小库规模下，模型本身配合精确名称 + `jieba` BM25（小库 ≤ `limit` 直接全量暴露）即可精准路由；实测 `v0.1.2` 已成功自动发现并驱动 `~/.agents/skills/ppt-master` 完整流程。

## 3. 决策与边界取舍
- **最终方案**：
  - 删除 `versioning.py` 与 `ingestion.py`；将 `src/harness/skills/` 从 6 文件 ~2,520 行精简至 4 文件 1,047 行（`registry.py` 从 1,472 行压至 472 行，降幅 68%）。
  - `skills.json` 收敛为最小结构 `{"enabled": true, "disabled": [...]}`。
  - 新增 `ManageSkillTool`（`manage_skill`）：支持自然语言 `list` / `enable` / `disable` / `uninstall`（卸载通过 `approval()` 触发宿主审批；仅允许卸载 `~/.minicc/skills/` 下的 `installed` Skill，保护工作区与共享目录）。
  - 扫描优先级定为 `shared (~/.agents/skills) < installed (~/.minicc/skills) < workspace (.minicc/skills & .agents/skills)`。
  - `marketplace.py` 与 `registry.py` 全面改为按原始 `bytes` 传输落盘（单文件上限 5 MB、整包 20 MB、最多 256 文件），仅要求 `SKILL.md` 为 UTF-8；`load_skill` 返回 `dir="..."` 属性，读取二进制资源时明确返回大小与磁盘绝对路径。
- **权衡与放弃**：放弃内置版本快照/回滚（建议用 Git 管理 `~/.minicc/skills`）、放弃企业 RBAC 与向量漏斗；换取核心清晰可控与开箱兼容主流 `SKILL.md` 生态。

## 4. 下次排障锚点（我的判断）
- ⚠️ 待补齐（快速归档，建议后续回填）

## 5. 遗留缺口
- [ ] GitHub 多 Skill 合集仓库根目录目前仍需传入子目录路径（`github:owner/repo/skills/xxx`），暂未支持交互式子目录发现。
