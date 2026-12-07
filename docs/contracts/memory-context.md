# 长期记忆（Memory）、上下文装配（Context）与混合检索契约

关联决策：[Memory 与 Context 首版存储决策](../decisions/implemented/architecture/2026-11-22-memory-context-storage.md) · [核心 Harness 统一重构记录](../decisions/implemented/architecture/2026-11-24-core-harness-refactor.md) · 总索引：[契约目录](README.md)

## 一、行为规格与安全边界（Spec）

### 1. 核心职责

本契约定义跨会话长期记忆的分类存储、纠错演进、中英文词法与本地语义向量混合检索，以及单次模型请求前受 Token 预算严格约束的可审计上下文装配：

1. **双层隔离长期记忆（`MemoryStore`、`MemoryManager`、`RememberMemoryTool`、`SearchMemoryTool`、`ForgetMemoryTool`）**：
   - `global` 范围（`~/.minicc/memories.json`）：仅允许保存跨项目通用的 `user_preference` 与 `user_correction`。
   - `project` 范围（`~/.minicc/projects/<project_id>/memories.json`）：按 Git 仓库根目录（非 Git 目录取工作区规范化绝对路径）的 SHA-256（`project_identity()`）严格隔离，支持全部 6 类记忆（`user_preference`、`user_correction`、`project_fact`、`decision`、`procedure`、`reference`）。
   - 支持可遗忘机制（`memory_forget` 工具与 `valid_until` 过期自动过滤）及三要素冲突裁决。
2. **统一无状态混合检索内核（`retrieval/lexical.py`）**：为 Memory 与 Skill 共用提供静默 `jieba` 中文搜索分词、语料 DF 统计、BM25 打分（`bm25 / (bm25 + 1.8)` 归一化）、向量余弦相似度与 `0.62 * lexical + 0.38 * semantic` 混合融合。
3. **角色提示词与有界上下文装配（`PromptCatalog`、`ContextBudget`、`ContextAssembler`、`KnowledgeProvider`）**：按固定优先级将 System Prompt、`MINICC.md`、`TaskState`、Skill 摘要、RAG 知识（`KnowledgeProvider`）、Memory 候选与历史压缩摘要合并为**单条前导 `system` 消息**，通过分项 Token 预算与空余动态调度/优先级减载严格控制窗口，并落盘逐次可追溯的 `context-traces.jsonl`。

### 2. 输入输出与状态流转契约

- **Memory 关系状态机、三要素冲突裁决与防污染**：
  - 支持关系：`new`、`duplicate`、`supplement`、`supersede`、`time_update`、`conflict`、`uncertain`。
  - **兼容取代组**：`{"user_preference", "user_correction"}` 互为兼容类别，`{"project_fact", "decision", "procedure"}` 互为兼容类别，允许用户纠错（`user_correction`）合法 `supersede` 旧的 `user_preference`，并把旧内容归入历史版本链。
  - **三要素冲突裁决**：`Memory` 维护 `confidence`（按 `source_type` 赋初值并在 `duplicate` 印证时小幅提升）与来源优先级 `SOURCE_PRIORITY`（`user_edit > user_correction > confirmed_decision > user_instruction > agent_extraction`）；同冲突组按 `(source_priority, confidence, effective_at)` 三要素裁决排序并返回供核对。
  - **来源可信度门禁与可遗忘**：`RememberMemoryTool.set_source_ref()` 支持中英文双语识别明确用户记忆/纠错/遗忘意图；不可信来源尝试 `supersede` 时**自动降级为 `conflict`**（不静默覆盖也不丢弃）；`MemoryStore.list()` 与检索强制过滤已过期（`valid_until <= now_utc()`）记录；`ForgetMemoryTool`（`memory_forget`）支持按 ID 清除错误记忆。
- **`ContextAssembler.assemble()` 单前导 `system` 消息、四手段压缩与动态 Token Budget**：
  1. `AgentProfile` 系统提示词（注入当前运行模式 `normal`/`plan`/`goal` 行为指引、工具审批策略与当前暴露工具概览）；
  2. 指令文件：依次读取 `~/.minicc/MINICC.md` 与 `<workspace>/MINICC.md`（单文件上限 `12,000` 字符，合计上限 `24,000` 字符）；
  3. 当前任务状态 `TaskState`（Goal、带状态的 `plan_steps`、验证命令、已确认要求/决定/进展/未决问题）；
  4. Top-K 相关 Skill 元数据摘要（仅含名称、描述、标签，不展开正文）；
  5. 可选 RAG 知识块（由注入的 `KnowledgeProvider` 召回）；
  6. Top-K 召回的长期记忆（标注来源与置信度，显式包裹为不可信历史参考数据，并指示模型采纳时引用 `[mem:<id[:8]>]`）；
  7. 会话历史与四手段压缩：历史超长工具结果在配置 `artifact_dir` 时外置落盘并返回「头尾摘录 + 外置路径引用」；当估算总输入超过 `compression_limit` 时，按**完整用户轮次**做**结构化提炼**（目标/决策/文件/错误）写入单条前导 `system` 消息的 `## 历史会话压缩摘要` 区块（不插入多条分散 `system` 消息，原始 `session.json` 无损）；
  8. **分项 Token Budget 与动态减载**：空闲区块预算自动流转给历史消息，超限前按 `RAG -> Skills -> Memories -> 历史压缩` 顺序优雅减载，支持 `models.json` 按模型覆盖 `context_budget`，并写入 `context-traces.jsonl`。

### 3. 安全与异常边界（不变量）

- **敏感凭证零落盘**：`MemoryStore` 在写入与编辑时强制扫描常见凭证特征（API Key、`sk-...`、Bearer Token、私钥块、密码赋值等），命中即抛出校验错误拒绝落盘。
- **消息序列协议合法性**：历史压缩必须以完整轮次为单位整体移除或保留，严禁拆散配对的 `assistant(tool_calls)` 与 `tool(call_id)` 消息，确保送入模型的消息序列始终满足 `system -> user -> assistant (-> tool -> assistant)*` 规范。
- **检索静默与优雅降级**：导入 `jieba` 时强制将日志级别设为 `logging.ERROR`，消除终端分词初始化噪声；当本地 FastEmbed 未启用、未安装或推理报错时，`MemoryManager` 与 `SkillRegistry` 自动无感退回纯 BM25 词法排序。

## 二、真实源码映射与验证命令（Implementation Map）

### 1. 归属源码文件映射（8 个文件）

| 源码路径 | 所属层 | 核心类 / 函数与真实职责 |
| --- | --- | --- |
| [`src/harness/context/__init__.py`](../../src/harness/context/__init__.py) | `harness` | 导出 `AgentProfile`、`ContextAssembler`、`ContextBudget`、`ContextResult`、`ContextTrace`、`KnowledgeChunk`、`KnowledgeProvider`、`PromptCatalog`、`SystemPromptProvider`、`project_identity`。 |
| [`src/harness/context/assembler.py`](../../src/harness/context/assembler.py) | `harness` | `KnowledgeChunk`、`KnowledgeProvider`、`ContextTrace`、`ContextResult`、`ContextBudget`（含 `for_model()` 模型级覆盖）、`project_identity()`、`ContextAssembler`：单条前导 `system` 消息装配、RAG 知识槽位、超长工具结果外置落盘、完整轮次结构化提炼摘要（支持自定义 `history_summarizer`）、分项预算动态减载（`shed_sections`/`section_tokens`）与 `context-traces.jsonl` 审计写入。 |
| [`src/harness/context/prompt.py`](../../src/harness/context/prompt.py) | `harness` | `AgentProfile`、`SystemPromptProvider`、`PromptCatalog`：系统提示词模板加载、配置校验与工具审批策略拼接。 |
| [`src/harness/memory/__init__.py`](../../src/harness/memory/__init__.py) | `harness` | 导出 `Memory`、`MemoryStore`、`SOURCE_PRIORITY`、`arbitrate_conflict`、`state_root`。 |
| [`src/harness/memory/store.py`](../../src/harness/memory/store.py) | `harness` | `Memory`、`MemoryStore`、`SOURCE_PRIORITY`、`SOURCE_DEFAULT_CONFIDENCE`、`arbitrate_conflict()`：单命名空间带锁 JSON 存储、7 种关系演化、兼容跨类别取代、三要素冲突裁决、`confidence` 印证提升、`agent_extraction` 尝试 `supersede` 自动降级 `conflict`、`valid_until` 过期过滤与敏感信息拦截。 |
| [`src/harness/memory/manager.py`](../../src/harness/memory/manager.py) | `harness` | `MemoryHit`、`rank_memories()`、`MemoryManager`：`global`/`project` 双库路由、BM25 + 可选本地向量混合排序、冲突组三要素裁决排序与跨库 `forget()` 遗忘。 |
| [`src/harness/memory/remember_tool.py`](../../src/harness/memory/remember_tool.py) | `harness` | `RememberMemoryTool`（`memory_remember`）、`SearchMemoryTool`（`memory_search`）与 `ForgetMemoryTool`（`memory_forget`）：模型读写/遗忘记忆接口及中英文双语用户可信来源识别。 |
| [`src/harness/retrieval/lexical.py`](../../src/harness/retrieval/lexical.py) | `harness` | `tokenize()`、`corpus_stats()`、`bm25_score()`、`cosine_similarity()`、`blend_hybrid_score()`、`embed_batch()`、`normalize_whitespace()`。 |

### 2. 验证与评测命令

```bash
# 长期记忆隔离/纠错/遗忘、本地向量降级、上下文预算压缩与动态减载单测
.venv/bin/python -B -m unittest tests/test_memory_context_skills_qa.py tests/test_memory.py tests/test_memory_embedder.py tests/test_context.py -v
```
