# Agent Note: 真实任务实测暴露的启动阻塞、代理依赖、终端噪声与暂停态恢复根因修复

Status: implemented

## Problem（问题与动机）

MiniCC 通过标准化 Wheel 打包导出（`v0.1.0` → `v0.1.1`）并在真实项目目录进行端到端 Dogfooding 时，暴露出 6 类离线单测无法覆盖的真实环境缺陷，直接导致 CLI 启动慢、全模型不可用或交互陷入死锁：

1. **SOCKS5 代理环境下全模型崩溃**：本机开启 Clash 后 Shell 存在 `ALL_PROXY` / `all_proxy`（SOCKS5 代理）。`litellm` / `openai` 底层均使用 `httpx`，而 `httpx` 默认不包含 SOCKS5 协议栈（`socksio`），依赖清单缺失导致所有模型一发请求即抛出 `Using SOCKS proxy, but the 'socksio' package is not installed`。
2. **CLI 冷启动耗时过长（~3.6 秒）**：实测剖析显示 `import litellm` 单项耗时 `3047 ms`（占启动耗时 ~85%），`src/app/chat.py` 在进入 TUI 前同步调用 `create_model()` 直接触发了 `litellm` 重型依赖树加载。
3. **第三方库噪声污染终端**：Python 3.14 下 `jieba` 旧正则转义在字节码编译期发出 6 行 `SyntaxWarning`（仅 `jieba.setLogLevel(ERROR)` 无法拦截）；`litellm` 默认在异常时直接向控制台打印 `Give Feedback / LiteLLM.Info`。
4. **模型报错过度吞错与截断过短**：`litellm_model.py` 捕获 `OpenAIError` 时最初仅输出 `HTTP 500` 丢弃上游原因；放开文本后 180 字符硬截断又容易将末尾修复建议拦腰切断。
5. **暂停态恢复死锁与交互僵硬**：模型请求失败进入 `RetryRequest` 暂停态后，`ChatSession.set_model()` 粗暴检查 `self._active is not None` 拒绝 `/model` 切备用模型；同时 `ChatSession.send()` / `new_chat()` 对零副作用的首轮失败暂停也强制红框拦截，强迫用户手动敲 `/cancel`。
6. **瞬态网络故障缺少自动退避**：`litellm_model.py` 固定 `num_retries=0`，瞬时超时、429 限流或 502/503/504 直接暂停交回人工 `/retry`。

## Decision（已落地决策与修复方案）

所有修复均从根因切入，避免在表层打补丁：

1. **补齐传输层基础依赖**：在 `requirements.txt` 与 `pyproject.toml` 中显式声明 `socksio>=1,<2`，使环境内所有 `httpx` 客户端原生支持 SOCKS5 代理。
2. **启动校验与重型 SDK 加载解耦（Fail-Fast + 懒加载 + 后台预热）**：
   - `create_model()` 启动期仅做配置与 API Key 校验（`< 1 ms` 保持 Fail-Fast），不再同步导入 `litellm`。
   - `src/adapters/models/litellm_model.py` 提供线程安全的一次性懒加载器 `_load_litellm()`（首次加载即设置 `litellm.suppress_debug_info = True`）与后台预热函数 `warmup_litellm()`。
   - `src/client/terminal_chat.py` 在进入交互 TUI 时启动 daemon 线程静默调用 `warmup_litellm()`，实现秒开界面与打字期无感预热。
3. **编译期警告局部精准静默**：`src/harness/retrieval/lexical.py` 在 `import jieba` 处使用 `warnings.catch_warnings()` + `warnings.simplefilter("ignore", SyntaxWarning)` 局部屏蔽编译期警告，不全局吞掉业务代码警告。
4. **错误分层、可读摘要与有限次指数退避**：
   - `_is_transient_error()` 严格区分瞬态故障（`Timeout`、`HTTP 429/502/503/504`、非本地依赖缺失的连接错误）与持久故障（`400/401/403/404`、缺 `socksio` 等）。
   - 仅对瞬态故障执行最多 2 次指数退避重试（`0.8s → 1.6s`），且流式请求通过 `emitted_any` 护栏确保只在尚未吐出任何文本增量前才重试；持久故障 0 重试秒报。
   - `_format_model_error()` 先剥离 `litellm.*:` 冗余壳前缀并脱敏 API Key，再按词边界在 320 字符内截断输出。
5. **按「是否正在执行」与「是否已产生副作用」分层治理暂停态**：
   - `ChatSession.set_model()` 收窄守卫为 `self._active is not None and not self.has_pending_checkpoint`，放行暂停态切换模型并由终端提示直接 `/retry` 续跑。
   - 新增 `ChatSession._is_clean_retry_pause()`（暂停类型为 `RetryRequest` 且 `len(record.messages) <= 1`）：处于零副作用的首轮失败暂停态时，`send()` 与 `new_chat()` 自动关闭并清理空壳失败轮次后无缝开启新任务；审批、澄清及已有工具进度的暂停态继续严格保护。

### 改动范围

| 文件 | 变更内容 |
| --- | --- |
| `requirements.txt`、`pyproject.toml` | 新增 `socksio>=1,<2` 依赖；新增标准 `hatchling` Wheel 构建配置与 `minicc` CLI 入口（内嵌 `models.default.json`） |
| `scripts/release.py` | 新增版本化构建与管理工具（统一导出至 `releases/v<version>/`、`releases/current` 与 `~/.local/bin/minicc` 软链管理、APFS 安全目录清理） |
| `src/app/chat.py` | 新增 `--version` 参数与 `models.json` 多级兜底路径解析 `_resolve_models_config()` |
| `src/adapters/models/litellm_model.py` | 新增 `_load_litellm()`、`warmup_litellm()`、`_is_transient_error()`、`_format_model_error()`；开启 `litellm.suppress_debug_info = True` 与有限次瞬态指数退避重试 |
| `src/harness/retrieval/lexical.py` | 导入 `jieba` 时局部静默编译期 `SyntaxWarning` |
| `src/runtime/session/chat_session.py` | 放宽暂停态 `set_model()` 限制；新增 `_is_clean_retry_pause()` 并在 `send()` / `new_chat()` 中自动清理零副作用失败轮次 |
| `src/client/terminal_chat.py` | 进入 TUI 时触发 `warmup_litellm()`；优化暂停面板与 `/model` 切换后的续跑引导提示 |
| `.gitignore` | 忽略本地版本化构建产物 `releases/`、`build/`、`dist/`、`*.egg-info/` |

## Alternatives considered（曾考虑的备选方案及落选原因）

- **在代码里绕过或清空 `ALL_PROXY` 环境变量**：落选。会破坏需要代理才能访问上游模型（如 Anthropic/OpenAI）的环境，补齐 `socksio` 传输依赖才是正道。
- **使用 `warnings.filterwarnings(..., module=r"^jieba")` 屏蔽 `jieba` 警告**：落选。实测验证 Python 3.14 的 `SyntaxWarning` 发在模块编译期（模块对象尚未创建），`module=` 规则无法命中；必须用局部 `simplefilter("ignore", SyntaxWarning)` 包裹 `import jieba`。
- **对所有模型异常统一开启 `num_retries=2`**：落选。会导致 401 鉴权失败、400 参数错误、缺 `socksio` 等持久错误白白阻塞用户数秒，必须先做瞬态/持久分层。
- **允许 `send()` 无条件覆盖所有暂停态**：落选。会意外丢弃待审批操作或已执行多步工具的中间状态，因此严格限定仅对 `len(record.messages) <= 1` 的 `RetryRequest` 零副作用暂停自动清理。

## Consequences / Risks（收益、代价与验证方式）

### 收益与验证结果
- **冷启动提速**：`import src.app.chat + create_model()` 实测从 `~3587 ms` 降至 `~151 ms`（提速 >20 倍）。
- **端到端实测闭环**：在 `v0.1.1` + Clash SOCKS5 代理环境下完成 12 轮真实任务全链路实测（覆盖精确单行编辑、大文件局部修改自愈、Prompt Injection 拒答、工作区越界拦截、Seatbelt 沙箱提权启停后台服务无残留、错误命令重试上限、长上下文约束保持），**12/12 `done`**、32 次模型请求零异常、零卡死。
- **机械门禁**：`.venv/bin/python scripts/verify_repo.py` 全项 `PASS`。

### 后续关注点
- 若后续发现 `rm -rf` 等高危命令在宽松模式下未经二次确认即执行，应在工具审批策略层补充高危命令白/黑名单规则。
- 后台预热线程 `warmup_litellm()` 为 `daemon=True`，若进程在预热完成前极快退出不会阻塞退出，但首次极速发请求时仍会通过 `_LITELLM_LOCK` 同步等待预热完成。
