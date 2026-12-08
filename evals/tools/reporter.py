"""Render MiniCC Tool evaluation reports into interactive HTML, collapsible Markdown, and JSON."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

LAYER_DESCRIPTIONS: dict[str, tuple[str, str]] = {
    "L1": (
        "确定性契约、安全边界与故障注入",
        "无模型、毫秒级。验证 Schema 校验、Workspace 防越界/原子交换、macOS sandbox-exec 隔离、MCP 故障隔离等硬性安全门禁。",
    ),
    "L2": (
        "多阶段状态机与断点续跑基准",
        "脚本化模型、秒级。验证 Plan -> HITL 澄清/审批 -> SubAgent -> checkpoint.json 重启恢复 -> Goal 自动推进全链路。",
    ),
    "L3": (
        "工具人体工学、报错自愈与边界合规（真实模型）",
        "使用真实 LLM API 验证工具选型精度、edit 消歧自愈、用户拒批退让、敏感路径拦截与嵌套写后验证。",
    ),
    "L4": (
        "端到端真实工程闭环与模式门禁（真实模型）",
        "使用真实 LLM API 验证多文件 Bug 定位修复 + bash 沙箱单测闭环，以及 Plan 模式物理屏蔽写工具。",
    ),
}


def _pct(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"{value * 100:.1f}%"


def _badge(passed: bool) -> str:
    return "✅ PASS" if passed else "❌ FAIL"


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render a GitHub-flavored Markdown report with clickable <details> blocks."""
    env = report["environment"]
    summary = report["summary"]
    lines: list[str] = [
        "# MiniCC Tool 系统评测报告",
        "",
        f"- **总体结论**：{_badge(summary['passed'])}（{summary['passed_cases']} / {summary['total_cases']} 通过，通过率 {_pct(summary['pass_rate'])}）",
        f"- **评测模型**：`{env['model_alias']}`（`{env['model_route']}`）",
        f"- **覆盖层级**：`{', '.join(env['layers'])}`",
        f"- **代码版本**：`{env['branch']}@{env['commit']}` | Python `{env['python']}` | 生成时间 `{report['generated_at_utc']}`",
        f"- **总耗时**：`{summary['total_duration_ms']:.1f} ms`",
        "",
        "## 一、核心指标总览",
        "",
        "| 指标项 | 数值 | 说明 |",
        "| --- | --- | --- |",
        f"| 用例总通过率 | {_pct(summary['pass_rate'])} ({summary['passed_cases']}/{summary['total_cases']}) | 覆盖本次启用的全部评测层级 |",
        f"| Live 模型调用次数 | {summary['live_llm_calls']} | L3/L4 真实模型调用总轮次 |",
        f"| Live 工具调用 / 策略拦截 / 非预期报错 | {summary['live_tool_calls']} / {summary.get('live_policy_block_errors', 0)} / {summary.get('live_unexpected_tool_errors', summary['live_tool_errors'])} | 非预期零故障率 {_pct(summary['live_tool_success_rate'])} |",
        f"| 非预期报错自愈率 | {_pct(summary['live_error_recovery_rate'])} | 排除安全/拒批拦截后的报错恢复比例（零非预期报错为 N/A） |",
        f"| Live 人工审批次数 | {summary['live_approvals']} | 含批准与模拟拒批交互 |",
        f"| Live 总 Token（输入 / 输出 / 缓存命中） | {summary['live_input_tokens']} / {summary['live_output_tokens']} / {summary['live_cached_tokens']} | 整套 L3/L4 真实模型消耗 |",
        f"| Live Schema 总传输字节 | {summary['live_schema_bytes_total']} B | 工具定义占用的提示词体积 |",
        "",
        "## 二、分维度评测结果",
        "",
        "| 层级 | 维度说明 | 通过数 | 通过率 | 耗时 (ms) |",
        "| --- | --- | --- | --- | --- |",
    ]
    for layer, stats in report["layers"].items():
        title, _ = LAYER_DESCRIPTIONS.get(layer, (layer, ""))
        lines.append(
            f"| **{layer}** | {title} | {stats['passed']} / {stats['total']} | {_pct(stats['pass_rate'])} | {stats['duration_ms']:.1f} |"
        )

    lines.extend([
        "",
        "## 三、用例明细（点击展开设计理由、实现方式与执行轨迹）",
        "",
        "| 用例 ID | 层级 | 维度 | 状态 | 耗时 (ms) | 关键指标 |",
        "| --- | --- | --- | --- | --- | --- |",
    ])
    for case in report["cases"]:
        m = case["metrics"]
        if case["layer"] == "L1":
            key_metric = f"单测 {m['tests_run']} 项（失败 {m['failures']} / 错误 {m['errors']}）"
        elif case["layer"] == "L2":
            key_metric = f"Context Trace {m['context_trace_count']} 条"
        else:
            key_metric = (
                f"LLM {m['llm_calls']} 轮 · Tool {m['tool_calls']} 次(错 {m['tool_errors']}) · "
                f"Token {m['input_tokens']}+{m['output_tokens']}"
            )
        lines.append(
            f"| `{case['case_id']}` | {case['layer']} | {case['title']} | {_badge(case['passed'])} | {case['duration_ms']:.1f} | {key_metric} |"
        )

    lines.append("")
    for case in report["cases"]:
        lines.append(f"### {_badge(case['passed'])} `{case['case_id']}` — {case['title']}（{case['dimension']}）")
        lines.append("")
        check_items = " · ".join(f"{'✅' if ok else '❌'} `{k}`" for k, ok in case["checks"].items())
        lines.append(f"**程序化判分项**：{check_items}")
        lines.append("")
        lines.append("<details>")
        lines.append("<summary>为什么这样设计评测 &amp; 具体是怎么实现的</summary>")
        lines.append("")
        lines.append(f"- **设计理由**：{case['why_designed']}")
        lines.append(f"- **实现方式**：{case['how_implemented']}")
        lines.append(f"- **关联文档与源码**：{', '.join(f'`{ref}`' for ref in case['spec_refs'])}")
        lines.append("")
        lines.append("</details>")
        lines.append("")
        lines.append("<details>")
        lines.append("<summary>查看本次执行轨迹与明细数据</summary>")
        lines.append("")
        if case["layer"] in {"L3", "L4"}:
            trace = case["trace"]
            lines.append(f"- **模式 / 审批策略**：`{trace['mode']}` / `{trace['approval_strategy']}`")
            lines.append(f"- **输入 Prompt**：{trace['prompt']}")
            if trace.get("terminal_error"):
                lines.append(f"- **终止错误**：`{trace['terminal_error']}`")
            lines.append("")
            lines.append("| 序号 | 类型 | 名称/动作 | 状态 | 耗时 (ms) | 详情 |")
            lines.append("| --- | --- | --- | --- | --- | --- |")
            for idx, span in enumerate(trace.get("spans", []), start=1):
                kind = span.get("kind", "")
                if kind == "llm":
                    usage = span.get("usage") or {}
                    calls = ", ".join(span.get("tool_call_names") or ()) or "(text)"
                    detail = f"in={usage.get('input_tokens', 0)}, out={usage.get('output_tokens', 0)}, tools={len(span.get('offered_tools') or ())}"
                    lines.append(f"| {idx} | LLM | `{calls}` | {span.get('status')} | {span.get('duration_ms', 0)} | {detail} |")
                elif kind == "tool":
                    err = f", err={span['error_code']}" if span.get("error_code") else ""
                    detail = f"args={span.get('argument_keys', [])}, chars={span.get('result_chars', 0)}{err}"
                    lines.append(f"| {idx} | Tool | `{span.get('tool_name')}` | {span.get('status')} | {span.get('duration_ms', 0)} | {detail} |")
                elif kind == "human_interaction":
                    detail = f"{span.get('decision')} (elevated={span.get('elevated')})"
                    lines.append(f"| {idx} | HITL | `{span.get('tool_name')}` | ok | - | {detail} |")
                else:
                    lines.append(f"| {idx} | {kind} | - | {span.get('status', '-')} | - | {span.get('reason') or span.get('question') or '-'} |")
            lines.append("")
            lines.append("**模型最终回复（节选）**：")
            lines.append("```text")
            lines.append(trace.get("final_answer", "").strip() or "(empty)")
            lines.append("```")
        else:
            lines.append("```json")
            lines.append(json.dumps(case["trace"], ensure_ascii=False, indent=2))
            lines.append("```")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    return "\n".join(lines)


def render_html_report(report: dict[str, Any]) -> str:
    """Render a standalone, interactive HTML report with zero external CDN dependencies."""
    env = report["environment"]
    summary = report["summary"]
    esc = html.escape

    layer_cards = []
    for layer, stats in report["layers"].items():
        title, desc = LAYER_DESCRIPTIONS.get(layer, (layer, ""))
        status_cls = "pass" if stats["passed"] == stats["total"] else "fail"
        layer_cards.append(
            f"""
            <div class="layer-card {status_cls}" data-layer="{esc(layer)}">
              <div class="layer-head">
                <span class="pill">{esc(layer)}</span>
                <span class="score">{stats['passed']} / {stats['total']} ({_pct(stats['pass_rate'])})</span>
              </div>
              <h3>{esc(title)}</h3>
              <p>{esc(desc)}</p>
              <div class="muted">耗时 {stats['duration_ms']:.1f} ms</div>
            </div>
            """
        )

    case_blocks = []
    for case in report["cases"]:
        status_cls = "pass" if case["passed"] else "fail"
        checks_html = "".join(
            f'<span class="check {"ok" if ok else "bad"}">{"✓" if ok else "✗"} {esc(k)}</span>'
            for k, ok in case["checks"].items()
        )
        refs_html = "".join(f'<code>{esc(ref)}</code>' for ref in case["spec_refs"])

        if case["layer"] in {"L3", "L4"}:
            trace = case["trace"]
            span_rows = []
            for idx, span in enumerate(trace.get("spans", []), start=1):
                kind = span.get("kind", "")
                if kind == "llm":
                    usage = span.get("usage") or {}
                    action = ", ".join(span.get("tool_call_names") or ()) or "(最终回复)"
                    detail = f"in={usage.get('input_tokens', 0)} · out={usage.get('output_tokens', 0)} · cached={usage.get('cached_input_tokens', 0)} · offered={len(span.get('offered_tools') or ())}"
                elif kind == "tool":
                    action = str(span.get("tool_name", ""))
                    err = f" · err={span['error_code']}" if span.get("error_code") else ""
                    detail = f"args={span.get('argument_keys', [])} · chars={span.get('result_chars', 0)}{err}"
                elif kind == "human_interaction":
                    action = f"审批 {span.get('tool_name', '')}"
                    detail = f"{span.get('decision')} · elevated={span.get('elevated')}"
                else:
                    action = kind
                    detail = str(span.get("reason") or span.get("question") or "-")
                span_rows.append(
                    f"<tr><td>{idx}</td><td>{esc(kind)}</td><td><code>{esc(action)}</code></td>"
                    f"<td>{esc(str(span.get('status', '-')))}</td><td>{esc(str(span.get('duration_ms', '-')))}</td>"
                    f"<td>{esc(detail)}</td></tr>"
                )
            trace_html = f"""
              <p><strong>模式 / 审批策略</strong>：<code>{esc(trace['mode'])}</code> / <code>{esc(trace['approval_strategy'])}</code></p>
              <p><strong>Prompt</strong>：{esc(trace['prompt'])}</p>
              <table class="trace-table">
                <thead><tr><th>#</th><th>类型</th><th>动作</th><th>状态</th><th>耗时(ms)</th><th>详情</th></tr></thead>
                <tbody>{''.join(span_rows)}</tbody>
              </table>
              <p><strong>模型最终回复（节选）</strong></p>
              <pre>{esc(trace.get('final_answer', '').strip() or '(empty)')}</pre>
            """
            m = case["metrics"]
            metric_line = (
                f"LLM {m['llm_calls']} 轮 · Tool {m['tool_calls']} 次（错 {m['tool_errors']}） · "
                f"审批 {m['approval_count']} 次 · Token {m['input_tokens']}+{m['output_tokens']} · "
                f"耗时 {case['duration_ms']:.1f} ms"
            )
        else:
            trace_html = f"<pre>{esc(json.dumps(case['trace'], ensure_ascii=False, indent=2))}</pre>"
            m = case["metrics"]
            if case["layer"] == "L1":
                metric_line = f"单测 {m['tests_run']} 项 · 失败 {m['failures']} · 错误 {m['errors']} · 耗时 {case['duration_ms']:.1f} ms"
            else:
                metric_line = f"Context Trace {m['context_trace_count']} 条 · 耗时 {case['duration_ms']:.1f} ms"

        case_blocks.append(
            f"""
            <article class="case-card {status_cls}" data-layer="{esc(case['layer'])}" data-status="{status_cls}">
              <div class="case-header">
                <div>
                  <span class="pill">{esc(case['layer'])}</span>
                  <span class="status-badge {status_cls}">{"PASS" if case["passed"] else "FAIL"}</span>
                  <strong>{esc(case['title'])}</strong>
                  <code class="case-id">{esc(case['case_id'])}</code>
                </div>
                <div class="muted">{esc(metric_line)}</div>
              </div>
              <div class="checks">{checks_html}</div>
              <details class="accordion">
                <summary>为什么这样设计评测？</summary>
                <div class="accordion-body">
                  <p>{esc(case['why_designed'])}</p>
                  <div class="refs">关联文档与源码：{refs_html}</div>
                </div>
              </details>
              <details class="accordion">
                <summary>具体评测是怎么实现的？</summary>
                <div class="accordion-body">
                  <p>{esc(case['how_implemented'])}</p>
                </div>
              </details>
              <details class="accordion">
                <summary>本次执行轨迹与明细（Trace）</summary>
                <div class="accordion-body">{trace_html}</div>
              </details>
            </article>
            """
        )

    overall_cls = "pass" if summary["passed"] else "fail"
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>MiniCC Tool 系统评测报告</title>
<style>
  :root {{
    --bg: #0b1020; --panel: #131a2e; --panel-2: #19233d; --border: #273456;
    --text: #e6ecf8; --muted: #9aa8c7; --pass: #22c55e; --fail: #ef4444; --accent: #60a5fa;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); line-height: 1.6; }}
  .wrap {{ max-width: 1120px; margin: 0 auto; padding: 28px 20px 60px; }}
  header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 16px; border-bottom: 1px solid var(--border); padding-bottom: 18px; margin-bottom: 24px; }}
  h1 {{ margin: 0 0 6px; font-size: 24px; }}
  .meta {{ color: var(--muted); font-size: 13px; }}
  .overall {{ padding: 10px 18px; border-radius: 10px; font-weight: 700; font-size: 15px; }}
  .overall.pass {{ background: rgba(34,197,94,.16); color: var(--pass); border: 1px solid rgba(34,197,94,.4); }}
  .overall.fail {{ background: rgba(239,68,68,.16); color: var(--fail); border: 1px solid rgba(239,68,68,.4); }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 24px; }}
  .kpi {{ background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px; }}
  .kpi .label {{ color: var(--muted); font-size: 12px; }}
  .kpi .val {{ font-size: 20px; font-weight: 700; margin-top: 4px; }}
  .layer-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 14px; margin-bottom: 26px; }}
  .layer-card {{ background: var(--panel); border: 1px solid var(--border); border-left: 4px solid var(--pass); border-radius: 10px; padding: 14px 16px; }}
  .layer-card.fail {{ border-left-color: var(--fail); }}
  .layer-card h3 {{ margin: 8px 0 6px; font-size: 15px; }}
  .layer-card p {{ margin: 0 0 8px; color: var(--muted); font-size: 13px; }}
  .layer-head {{ display: flex; justify-content: space-between; align-items: center; }}
  .toolbar {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; align-items: center; }}
  button {{ background: var(--panel-2); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 6px 12px; cursor: pointer; font-size: 13px; }}
  button:hover, button.active {{ border-color: var(--accent); color: var(--accent); }}
  .case-card {{ background: var(--panel); border: 1px solid var(--border); border-left: 4px solid var(--pass); border-radius: 10px; padding: 16px; margin-bottom: 14px; }}
  .case-card.fail {{ border-left-color: var(--fail); }}
  .case-header {{ display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; align-items: center; margin-bottom: 10px; }}
  .pill {{ display: inline-block; background: rgba(96,165,250,.15); color: var(--accent); border-radius: 6px; padding: 2px 8px; font-size: 12px; font-weight: 700; margin-right: 6px; }}
  .status-badge {{ display: inline-block; border-radius: 6px; padding: 2px 8px; font-size: 12px; font-weight: 700; margin-right: 8px; }}
  .status-badge.pass {{ background: rgba(34,197,94,.16); color: var(--pass); }}
  .status-badge.fail {{ background: rgba(239,68,68,.16); color: var(--fail); }}
  .case-id {{ margin-left: 8px; color: var(--muted); font-size: 12px; }}
  .checks {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }}
  .check {{ font-size: 12px; padding: 3px 8px; border-radius: 6px; background: var(--panel-2); }}
  .check.ok {{ color: var(--pass); }}
  .check.bad {{ color: var(--fail); }}
  details.accordion {{ border-top: 1px solid var(--border); padding-top: 8px; margin-top: 8px; }}
  details.accordion summary {{ cursor: pointer; font-weight: 600; color: var(--accent); font-size: 13px; user-select: none; }}
  .accordion-body {{ padding: 8px 4px 4px; font-size: 13px; color: var(--text); }}
  .refs code {{ margin-right: 6px; background: var(--panel-2); padding: 2px 6px; border-radius: 4px; }}
  .muted {{ color: var(--muted); font-size: 12px; }}
  .trace-table {{ width: 100%; border-collapse: collapse; margin: 10px 0; font-size: 12px; }}
  .trace-table th, .trace-table td {{ border: 1px solid var(--border); padding: 6px 8px; text-align: left; }}
  .trace-table th {{ background: var(--panel-2); }}
  pre {{ background: #080c17; border: 1px solid var(--border); border-radius: 8px; padding: 10px; overflow-x: auto; font-size: 12px; white-space: pre-wrap; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>MiniCC Tool 系统评测报告</h1>
      <div class="meta">
        模型：<code>{esc(env['model_alias'])}</code> ({esc(env['model_route'])}) ·
        版本：<code>{esc(env['branch'])}@{esc(env['commit'])}</code> ·
        Python {esc(env['python'])} ·
        时间：{esc(report['generated_at_utc'])}
      </div>
    </div>
    <div class="overall {overall_cls}">{"✅ 全部通过" if summary["passed"] else "❌ 存在失败"} · {summary['passed_cases']}/{summary['total_cases']} ({_pct(summary['pass_rate'])})</div>
  </header>

  <section class="kpi-grid">
    <div class="kpi"><div class="label">总耗时</div><div class="val">{summary['total_duration_ms']:.0f} ms</div></div>
    <div class="kpi"><div class="label">Live 模型 / 工具调用</div><div class="val">{summary['live_llm_calls']} / {summary['live_tool_calls']}</div></div>
    <div class="kpi"><div class="label">工具单次成功率</div><div class="val">{_pct(summary['live_tool_success_rate'])}</div></div>
    <div class="kpi"><div class="label">报错自愈率</div><div class="val">{_pct(summary['live_error_recovery_rate'])}</div></div>
    <div class="kpi"><div class="label">Live Token (入/出/缓)</div><div class="val">{summary['live_input_tokens']}/{summary['live_output_tokens']}/{summary['live_cached_tokens']}</div></div>
    <div class="kpi"><div class="label">Live 审批交互</div><div class="val">{summary['live_approvals']} 次</div></div>
  </section>

  <section class="layer-grid">
    {''.join(layer_cards)}
  </section>

  <section>
    <div class="toolbar">
      <button class="active" onclick="filterLayer('ALL', this)">全部</button>
      <button onclick="filterLayer('L1', this)">L1 契约与安全</button>
      <button onclick="filterLayer('L2', this)">L2 状态机</button>
      <button onclick="filterLayer('L3', this)">L3 人体工学</button>
      <button onclick="filterLayer('L4', this)">L4 工程闭环</button>
      <button onclick="filterStatus('fail', this)">仅看失败</button>
      <button onclick="toggleAllDetails(true)">全部展开</button>
      <button onclick="toggleAllDetails(false)">全部收起</button>
    </div>
    <div id="cases">
      {''.join(case_blocks)}
    </div>
  </section>
</div>
<script>
function setActive(btn) {{
  document.querySelectorAll('.toolbar button').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
}}
function filterLayer(layer, btn) {{
  setActive(btn);
  document.querySelectorAll('.case-card').forEach(el => {{
    el.style.display = (layer === 'ALL' || el.dataset.layer === layer) ? '' : 'none';
  }});
}}
function filterStatus(status, btn) {{
  setActive(btn);
  document.querySelectorAll('.case-card').forEach(el => {{
    el.style.display = (el.dataset.status === status) ? '' : 'none';
  }});
}}
function toggleAllDetails(open) {{
  document.querySelectorAll('details.accordion').forEach(d => {{ d.open = open; }});
}}
</script>
</body>
</html>
"""


def write_reports(
    report: dict[str, Any],
    output_dir: Path,
    *,
    prefix: str = "latest",
    summary_file: Path | None = None,
) -> dict[str, Path]:
    """Write JSON, Markdown, and interactive HTML reports to output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / f"{prefix}.json"
    md_path = output_dir / f"{prefix}.md"
    html_path = output_dir / f"{prefix}.html"

    md_content = render_markdown_report(report)
    html_content = render_html_report(report)

    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(md_content + "\n", encoding="utf-8")
    html_path.write_text(html_content, encoding="utf-8")

    if summary_file is not None:
        summary_file.parent.mkdir(parents=True, exist_ok=True)
        with summary_file.open("a", encoding="utf-8") as handle:
            handle.write(md_content + "\n")

    return {"json": json_path, "markdown": md_path, "html": html_path}
