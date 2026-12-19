# Agent Notes（MiniCC 决策记录规范）

本目录存放 MiniCC 的设计决策记录（**Agent Note**），用于记录代码与常规文档无法承载的**为什么这么选**以及**放弃了哪些备选方案**。

## 一、目录布局与命名

每份决策记录通过路径编码其**生命周期**与**类别**：`{lifecycle}/{class}/YYYY-MM-DD-topic.md`。

- **生命周期（顶层目录）**：
  - `proposed/`：实施前讨论中的提案，尚未完全落地。
  - `implemented/`：已交付的决策，须以现在时态描述现状并与真实代码路径保持同步；详见 [implemented/AGENTS.md](implemented/AGENTS.md)。
  - `rejected/`：讨论后否决的提案；仅当其理由仍能防止未来踩入同一个诱人误区时保留，否则直接删除。
  - `archived/`：已完整落地、不太可能再指导后续改动，但值得保留历史脉络的冻结快照；详见 [archived/AGENTS.md](archived/AGENTS.md)。
- **类别（二级目录）**：
  - `architecture`：交付源码的结构性决策（五层边界、模块拆分、运行时核心模型）。
  - `feature`：面向用户或模型的新能力设计。
  - `bug-fix`：非显而易见缺陷的根因分析与长期护栏。
  - `simplification`：在不增加能力前提下删减代码、概念或复杂度。
  - `process`：围绕仓库的工具、门禁与开发工作流。
  - `testing`：测试与离线评测策略。

文件名中的日期为该主题首次提出日期；记录之间互链一律使用相对 Markdown 链接，不额外维护集中式 `INDEX.md`。

## 二、何时需要写一份

仅当**代码、测试和现有文档无法解释的决策理由具有长期价值**时，才新增或更新 Agent Note：
- 机械改动、纯格式调整或局部小修无需记录。
- 同一主题优先更新已有记录，不重复建档；若推翻旧决策，须新建记录并互链。
- 归档或清理时，可按需显式调用 [minicc-archive-agent-notes](../skills/minicc-archive-agent-notes/SKILL.md)。

## 三、推荐文件结构

每份活跃记录建议以统一头部与核心章节组织（中文编写，技术术语保留英文）：

```markdown
# Agent Note: <主题标题>

Status: proposed | implemented | rejected — <一句否决原因>

## Problem（问题与动机）
## Proposal / Decision（提案或已落地决策）
## Alternatives considered（曾考虑的备选方案及落选原因）
## Consequences / Risks（收益、代价与验证方式）
```

- 从 `proposed/` 迁入 `implemented/` 时，须将 `Status:` 更新为 `implemented`，并将计划/将来时态改写为已落地的现在时态。
- 从 `proposed/` 迁入 `rejected/` 时，在 `Status:` 写明否决原因并保留原提案内容。
