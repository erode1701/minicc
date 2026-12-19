# 仓库机械门禁清单（Repo Gates）

本文件与 `scripts/gates/__init__.py` 里的 `GATES` 注册表由 `docs_gate_sync` 强同步：任何门禁增删改名都必须同步更新下表，否则门禁直接失败。

一键查看：`.venv/bin/python scripts/verify_repo.py --list`

| gate_id | 触发时机 | 阻断策略 | 检查内容 |
| --- | --- | --- | --- |
| `markdown_links` | `fast` | blocking | 检查 `README.md`、`docs/`、`evals/` 里的本地链接，防死链与越界链接。 |
| `architecture` | `fast` | blocking | 用 AST 强制检查 `src/` 五层单向依赖（`app -> client -> runtime -> harness -> adapters`）。 |
| `eval_spec_refs` | `fast` | blocking | 检查 `evals/tools/cases.py` 声明的所有 `spec_ref` 文件真实存在。 |
| `staged_secrets` | `pre-commit` | blocking | 拦截暂存区 `.env` / 私钥 / API Key / 本机绝对路径，以及正式文档与源码引用临时任务目录。 |
| `docs_gate_sync` | `fast` | blocking | 校验 `scripts/gates/__init__.py` 注册的 `gate_id` 集合与本表完全一致。 |
| `dead_code` | `fast` | advisory | 用 `ruff`（`F401`/`F841`/`UP`）和 `vulture`（>=80% 置信度）报告未使用导入、过期语法与死代码；加 `--strict-dead-code` 可转为阻断。 |
| `unit_tests` | `full` | blocking | 运行 `tests/` 下的 `unittest` 单元测试套件。 |
| `offline_evals` | `full` | blocking | 运行 `evals/run_eval_suite.py` 离线黄金评测套件。 |

## 常用命令

- 查看全部门禁：`.venv/bin/python scripts/verify_repo.py --list`
- 快速静态门禁（提交前）：`.venv/bin/python scripts/verify_repo.py --skip-suites`
- 仅查暂存区敏感信息：`.venv/bin/python scripts/verify_repo.py --staged-only`
- 全量门禁（交付前）：`.venv/bin/python scripts/verify_repo.py`
- 严格死代码模式：`.venv/bin/python scripts/verify_repo.py --skip-suites --strict-dead-code`
