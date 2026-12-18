# 决策记录 · Skill 平台化 V2 加固与去除源码行数硬门禁

Status: implemented
Archived: 2026-12-18

关联契约：[技能系统与子智能体编排契约](../../../contracts/skills-subagents.md) · [仓库机械门禁与双轨评测体系契约](../../../contracts/repo-verification-evals.md)

## 背景

MiniCC 原有 Skill 子系统已具备基础的本地发现、防 YAML Alias 解析、简单 BM25+向量检索和单一 `skillmd.com` 安装能力，但面向 1,000+ Skill 规模与多开源生态接入时存在五大结构性瓶颈：
1. `load()` 入口缺少权限与依赖二次校验，存在猜名越权风险，且缺乏命名空间优先级仲裁与审计追踪；
2. 线性全量扫描与一次性全量 Embedding 在千级 Skill 规模下性能与 Token 开销不可控，缺乏 L0→L1→L2→L3 四级漏斗与高频任务缓存；
3. 外部开源 Skill（Claude Code / Codex / GitHub）遵循极简 Frontmatter（仅 `name` 与 `description`），无 `tags`/`category` 元数据，无法依赖作者或用户手工补全；
4. 缺少不可变版本快照、SemVer、Channel 指针回滚、`skills.lock.json` 与会话粘性（Session Pinning），升级后极易发生静默退化或破坏进行中的会话上下文；
5. 原 `scripts/verify_repo.py` 中的 `src/` 8,000 行硬上限已逼近（7,902 行），继续保留该硬门禁会倒逼逻辑过度压缩、损害模块清晰度。

## 决定与理由

1. **SkillRegistry 集中治理与双层强鉴权**：在 `~/.minicc/skills.json` 中集中登记版本、Channel 指针、来源作用域（`enterprise > personal > project`）、依赖声明、Sidecar 元数据、权限策略与审计日志；`select()`/`match()` 与 `load()` 双层强制校验 RBAC/Agent 权限与工具依赖。
2. **千级 Skill 四级漏斗（L0→L1→L2→L3）+ 高频任务缓存**：
   - 先查归一化任务签名缓存（绑定 `registry_epoch` 与上下文指纹），命中直接短路跳过 LLM 精排；
   - L0 基于权限、工具/MCP 依赖与工作区技术栈硬过滤；
   - L1 基于倒排索引 BM25 粗排（覆盖 Sidecar 合成问句与黄金例句）+ 仅对 Top-M 做向量融合；
   - L2 通过可插拔轻量 LLM Selector 精排（离线/未配置自动降级回 L1）；
   - L3 按需装载正文并附包内安全资源清单，支持 mtime 热感知。
3. **零侵入 Sidecar 入库流水线**：对开源/本地导入 Skill 绝不改写原始 `SKILL.md`；入库时自动执行静态结构解析（提取脚本 CLI/工具特征与路径域）+ 可选离线 LLM 蒸馏（生成 `domain`/`tags`/`synthetic_queries` HyDE 问句，离线回退规则提取）+ 线上行为反哺 `golden_queries`，并允许注册表外挂覆写。
4. **SemVer 不可变快照 + Channel 指针 + Session Pinning + Lock + Trigger 门禁**：快照存于 `.versions/<semver>/`，通过 `stable` 指针原子升级/回滚，支持会话级版本锁定与 `skills.lock.json` 校验，升级前检测触发冲突。
5. **去除源码行数硬门禁**：经用户明确拍板，移除 `scripts/verify_repo.py` 中 `total_src_lines <= MAX_SRC_LINES` 阻断条件，仅保留 `total_src_lines` 统计字段；五层 AST 依赖方向红线与 100% 契约映射保持不变。

## 证据与后续

- 验收证据：新增 [`evals/skills/`](../../../../evals/skills/) 专项离线评测套件（1,000 Skill 规模压测、Recall@K/MRR、双层鉴权、版本回滚与会话粘性、开源无 Meta 导入）及全仓 `scripts/verify_repo.py --check-diff` 全绿报告。
- 后续演进：分布式远端 Registry HTTP 服务端与跨节点 Canary 5%~10% 灰度放量留待企业 SaaS 阶段，当前数据结构已预留 `channels` 与 `audit_log` 扩展位。
