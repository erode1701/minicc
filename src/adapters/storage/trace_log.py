"""Structured JSONL session trace logger and offline single-file HTML visualizer."""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
import html
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any

from src.adapters.storage.json_file import ensure_private_dir

logger = logging.getLogger(__name__)

_MAX_FIELD_CHARS = 32_768
_PREVIEW_CHARS = 180
_COLLAPSE_THRESHOLD = 320


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return _json_safe(asdict(value))
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    return str(value)


def _preview_text(text: Any, limit: int = _PREVIEW_CHARS) -> str:
    if text is None:
        return ""
    cleaned = " ".join(str(text).split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _pretty_json(value: Any) -> str:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return json.dumps(parsed, ensure_ascii=False, indent=2)
        except json.JSONDecodeError:
            return value
    return json.dumps(_json_safe(value), ensure_ascii=False, indent=2)


class SessionTraceLogger:
    """Append-only JSONL trace logger with private permissions, field truncation, and HTML visualization."""

    def __init__(self, trace_path: Path, *, session_id: str = "") -> None:
        self._trace_path = Path(trace_path)
        self._session_id = session_id

    @property
    def trace_path(self) -> Path:
        return self._trace_path

    @property
    def html_path(self) -> Path:
        return self._trace_path.with_suffix(".html")

    @property
    def session_id(self) -> str:
        return self._session_id

    def log(self, event: str, **fields: Any) -> None:
        try:
            record: dict[str, Any] = {
                "ts": _utc_now_iso(),
                "session_id": self._session_id,
                "event": event,
            }
            truncated = False
            max_original = 0
            for key, raw_val in fields.items():
                val = _json_safe(raw_val)
                if isinstance(val, str) and len(val) > _MAX_FIELD_CHARS:
                    original_len = len(val)
                    truncated = True
                    max_original = max(max_original, original_len)
                    omitted = original_len - _MAX_FIELD_CHARS
                    val = val[:_MAX_FIELD_CHARS] + f"\n...[truncated {omitted} chars]"
                record[key] = val
            if truncated:
                record["truncated"] = True
                record["original_chars"] = max_original

            line = json.dumps(record, ensure_ascii=False, default=str)
            ensure_private_dir(self._trace_path.parent)
            with self._trace_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
            try:
                os.chmod(self._trace_path, 0o600)
            except OSError:
                pass
        except Exception as exc:
            logger.warning("Failed to write trace event %s to %s: %s", event, self._trace_path, exc)

    def read_events(self, limit: int | None = None) -> list[dict[str, Any]]:
        if limit is not None and limit <= 0:
            return []
        if not self._trace_path.is_file():
            return []
        events: list[dict[str, Any]] = []
        try:
            with self._trace_path.open("r", encoding="utf-8") as handle:
                for raw_line in handle:
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        parsed = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        events.append(parsed)
        except OSError as exc:
            logger.warning("Failed to read trace events from %s: %s", self._trace_path, exc)
            return []
        if limit is not None:
            return events[-limit:]
        return events

    def write_html_report(self) -> Path | None:
        try:
            events = self.read_events()
            html_doc = render_trace_html(
                events,
                session_id=self._session_id,
                trace_path=self._trace_path,
            )
            target = self.html_path
            ensure_private_dir(target.parent)
            target.write_text(html_doc, encoding="utf-8")
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            return target
        except Exception as exc:
            logger.warning("Failed to write HTML trace report %s: %s", self.html_path, exc)
            return None

    def format_recent_summary(self, max_turns: int = 1) -> str:
        events = self.read_events()
        if not events:
            return "当前会话还没有 Trace 日志记录。"

        turns = _group_turns(events)
        selected = turns[-max(1, max_turns) :]
        lines: list[str] = []
        for idx, turn_events in enumerate(selected, 1):
            if len(selected) > 1:
                lines.append(f"=== 轮次 #{idx} ===")
            for ev in turn_events:
                lines.append(_format_event_line(ev))
        return "\n".join(lines)


def _group_turns(events: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    turns: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for ev in events:
        if ev.get("event") == "turn_start" and current:
            turns.append(current)
            current = [ev]
        else:
            current.append(ev)
    if current:
        turns.append(current)
    return turns


def _format_event_line(ev: dict[str, Any]) -> str:
    ev_type = str(ev.get("event", "unknown"))
    ts = str(ev.get("ts", ""))
    ts_short = ts[11:19] if len(ts) >= 19 else ts
    prefix = f"[{ts_short}] " if ts_short else ""

    if ev_type == "turn_start":
        mode = ev.get("mode")
        mode_tag = f" ({mode})" if mode else ""
        return f"{prefix}▶ turn_start{mode_tag}: {_preview_text(ev.get('user_input', ''))}"

    if ev_type == "llm_request":
        step = ev.get("request_index") or ev.get("step") or "?"
        msgs = ev.get("messages")
        msg_count = len(msgs) if isinstance(msgs, list) else 0
        tools = ev.get("tools")
        tool_count = len(tools) if isinstance(tools, list) else 0
        return f"{prefix}→ llm_request #{step}: {msg_count} 条消息, {tool_count} 个工具"

    if ev_type == "llm_response":
        step = ev.get("request_index") or ev.get("step") or "?"
        latency = ev.get("latency_ms")
        lat_str = f"{latency}ms" if latency is not None else "-"
        usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
        in_tok = usage.get("input_tokens")
        out_tok = usage.get("output_tokens")
        tok_str = f" in={in_tok}/out={out_tok}" if (in_tok is not None or out_tok is not None) else ""
        calls = ev.get("tool_calls") if isinstance(ev.get("tool_calls"), list) else []
        if calls:
            call_names = ", ".join(str(c.get("name", "?")) for c in calls if isinstance(c, dict))
            return f"{prefix}← llm_response #{step} ({lat_str}{tok_str}): 调用工具 [{call_names}]"
        return f"{prefix}← llm_response #{step} ({lat_str}{tok_str}): {_preview_text(ev.get('content', ''))}"

    if ev_type == "llm_error":
        return f"{prefix}✗ llm_error: {_preview_text(ev.get('error', ''))}"

    if ev_type == "tool_start":
        name = ev.get("name", "?")
        args = ev.get("arguments")
        args_str = _preview_text(json.dumps(args, ensure_ascii=False, default=str) if args is not None else "", 120)
        return f"{prefix}⚙ tool_start {name}: {args_str}"

    if ev_type == "tool_result":
        name = ev.get("name", "?")
        ok = ev.get("ok", True)
        status = "✓" if ok else f"✗ {ev.get('error_code') or 'ERR'}"
        latency = ev.get("latency_ms")
        lat_str = f" ({latency}ms)" if latency is not None else ""
        return f"{prefix}✓ tool_result {name} [{status}]{lat_str}: {_preview_text(ev.get('output', ''))}"

    if ev_type == "hitl_pause":
        kind = ev.get("kind", "unknown")
        return f"{prefix}⏸ hitl_pause [{kind}]: {_preview_text(ev.get('detail', ''))}"

    if ev_type == "turn_end":
        state = ev.get("state", "done")
        reply = ev.get("reply") if ev.get("reply") is not None else ev.get("reply_preview", "")
        return f"{prefix}■ turn_end [{state}]: {_preview_text(reply)}"

    return f"{prefix}{ev_type}: {_preview_text(json.dumps(ev, ensure_ascii=False, default=str))}"


def _render_collapsible_block(text: str, *, label: str = "内容", force_collapse: bool = False) -> str:
    escaped = _esc(text)
    if force_collapse or len(text) > _COLLAPSE_THRESHOLD:
        preview = _esc(_preview_text(text, 100))
        return (
            f'<details class="fold">'
            f'<summary>{_esc(label)}（{len(text)} 字符）· <span class="muted">{preview}</span></summary>'
            f'<pre class="code">{escaped}</pre>'
            f"</details>"
        )
    return f'<pre class="code">{escaped}</pre>'


def _render_message_item(msg: dict[str, Any], index: int) -> str:
    role = str(msg.get("role", "unknown"))
    role_cls = role if role in {"system", "user", "assistant", "tool"} else "other"
    call_id = msg.get("call_id")
    call_badge = f' <span class="chip">call_id: {_esc(call_id)}</span>' if call_id else ""
    parts: list[str] = [
        f'<div class="msg msg-{role_cls}">',
        f'<div class="msg-head"><span class="badge role-{role_cls}">{_esc(role)}</span>'
        f'<span class="muted">#{index}</span>{call_badge}</div>',
    ]
    content = msg.get("content")
    if content is not None and str(content) != "":
        parts.append(
            _render_collapsible_block(
                str(content),
                label=f"{role} 消息",
                force_collapse=(role == "system"),
            )
        )
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            tc_name = tc.get("name", "?")
            tc_id = tc.get("call_id", "")
            tc_args = _pretty_json(tc.get("arguments", ""))
            parts.append(
                f'<div class="tc-box"><div class="tc-head">⚙ <strong>{_esc(tc_name)}</strong>'
                f' <span class="muted">{_esc(tc_id)}</span></div>'
                f'{_render_collapsible_block(tc_args, label="参数 JSON")}</div>'
            )
    parts.append("</div>")
    return "".join(parts)


def _render_llm_pair(req: dict[str, Any], resp: dict[str, Any] | None, err: dict[str, Any] | None, pair_idx: int) -> str:
    step = req.get("request_index") or req.get("step") or pair_idx
    ts = str(req.get("ts", ""))
    ts_short = ts[11:19] if len(ts) >= 19 else ts
    messages = req.get("messages") if isinstance(req.get("messages"), list) else []
    tools = req.get("tools") if isinstance(req.get("tools"), list) else []

    msg_html = "".join(
        _render_message_item(m, idx) for idx, m in enumerate(messages, 1) if isinstance(m, dict)
    )
    tools_html = (
        '<div class="chips">'
        + "".join(f'<span class="chip">{_esc(t.get("name") if isinstance(t, dict) else t)}</span>' for t in tools)
        + "</div>"
        if tools
        else '<span class="muted">无挂载工具</span>'
    )

    kind_tag = "llm error" if err is not None else "llm"
    right_parts: list[str] = []
    meta_badges: list[str] = []

    if resp is not None:
        latency = resp.get("latency_ms")
        usage = resp.get("usage") if isinstance(resp.get("usage"), dict) else {}
        model_name = usage.get("model")
        if model_name:
            meta_badges.append(f'<span class="chip">{_esc(model_name)}</span>')
        if latency is not None:
            meta_badges.append(f'<span class="chip">{_esc(latency)} ms</span>')
        in_tok = usage.get("input_tokens")
        out_tok = usage.get("output_tokens")
        cached_tok = usage.get("cached_input_tokens")
        cost_usd = usage.get("cost_usd")
        if in_tok is not None or out_tok is not None:
            tok_txt = f"in {in_tok if in_tok is not None else '-'} / out {out_tok if out_tok is not None else '-'}"
            if cached_tok:
                tok_txt += f" (cache {cached_tok})"
            meta_badges.append(f'<span class="chip">{_esc(tok_txt)}</span>')
        if isinstance(cost_usd, (int, float)) and cost_usd > 0:
            meta_badges.append(f'<span class="chip">${cost_usd:.4f}</span>')

        content = resp.get("content")
        if content is not None and str(content) != "":
            right_parts.append(
                f'<div class="sub-label">模型回复文本</div>{_render_collapsible_block(str(content), label="回复内容")}'
            )
        calls = resp.get("tool_calls") if isinstance(resp.get("tool_calls"), list) else []
        if calls:
            right_parts.append(f'<div class="sub-label">发起工具调用（{len(calls)}）</div>')
            for tc in calls:
                if not isinstance(tc, dict):
                    continue
                tc_name = tc.get("name", "?")
                tc_id = tc.get("call_id", "")
                tc_args = _pretty_json(tc.get("arguments", ""))
                right_parts.append(
                    f'<div class="tc-box"><div class="tc-head">⚙ <strong>{_esc(tc_name)}</strong>'
                    f' <span class="muted">{_esc(tc_id)}</span></div>'
                    f'{_render_collapsible_block(tc_args, label="调用参数")}</div>'
                )
        if not right_parts:
            right_parts.append('<div class="muted">（空响应）</div>')
    elif err is not None:
        latency = err.get("latency_ms")
        if latency is not None:
            meta_badges.append(f'<span class="chip chip-err">{_esc(latency)} ms</span>')
        meta_badges.append('<span class="badge badge-err">LLM ERROR</span>')
        right_parts.append(f'<pre class="code code-err">{_esc(err.get("error", ""))}</pre>')
    else:
        right_parts.append('<div class="muted">等待模型响应...</div>')

    return (
        f'<article class="card card-llm" data-kind="{kind_tag}">'
        f'<header class="card-head">'
        f'<div class="card-title"><span class="badge badge-llm">LLM #{_esc(step)}</span>'
        f'<span class="muted">{_esc(ts_short)}</span></div>'
        f'<div class="chips">{"".join(meta_badges)}</div>'
        f"</header>"
        f'<div class="pair-grid">'
        f'<section class="pane">'
        f'<div class="pane-title">发送给大模型（{len(messages)} 条消息）</div>'
        f'<div class="tools-bar"><span class="muted">挂载工具：</span>{tools_html}</div>'
        f'<div class="msg-list">{msg_html or "<div class=muted>无消息</div>"}</div>'
        f"</section>"
        f'<section class="pane">'
        f'<div class="pane-title">大模型返回</div>'
        f'{"".join(right_parts)}'
        f"</section>"
        f"</div>"
        f"</article>"
    )


def _render_tool_card(start_ev: dict[str, Any] | None, res_ev: dict[str, Any] | None) -> str:
    ref = res_ev or start_ev or {}
    name = ref.get("name", "?")
    call_id = ref.get("call_id", "")
    ts = str(ref.get("ts", ""))
    ts_short = ts[11:19] if len(ts) >= 19 else ts
    ok = res_ev.get("ok", True) if res_ev is not None else True
    error_code = res_ev.get("error_code") if res_ev is not None else None
    latency = res_ev.get("latency_ms") if res_ev is not None else None
    kind_tag = "tool error" if not ok else "tool"

    status_badge = (
        '<span class="badge badge-ok">✓ OK</span>'
        if ok
        else f'<span class="badge badge-err">✗ {_esc(error_code or "ERROR")}</span>'
    )
    lat_badge = f'<span class="chip">{_esc(latency)} ms</span>' if latency is not None else ""
    body_parts: list[str] = []
    if start_ev is not None and start_ev.get("arguments") is not None:
        body_parts.append(
            f'<div class="sub-label">入参</div>'
            f'{_render_collapsible_block(_pretty_json(start_ev.get("arguments")), label="工具入参")}'
        )
    if res_ev is not None:
        trunc_note = (
            f' <span class="chip chip-warn">已截断（原 {res_ev.get("original_chars")} 字符）</span>'
            if res_ev.get("truncated")
            else ""
        )
        body_parts.append(
            f'<div class="sub-label">输出{trunc_note}</div>'
            f'{_render_collapsible_block(str(res_ev.get("output", "")), label="工具输出")}'
        )
    return (
        f'<article class="card card-tool{" card-error" if not ok else ""}" data-kind="{kind_tag}">'
        f'<header class="card-head">'
        f'<div class="card-title"><span class="badge badge-tool">⚙ {_esc(name)}</span>'
        f'{status_badge} <span class="muted">{_esc(call_id)} · {_esc(ts_short)}</span></div>'
        f'<div class="chips">{lat_badge}</div>'
        f"</header>"
        f'<div class="card-body">{"".join(body_parts)}</div>'
        f"</article>"
    )


def _render_turn_section(turn_events: list[dict[str, Any]], turn_idx: int) -> str:
    start_ev = next((e for e in turn_events if e.get("event") == "turn_start"), None)
    end_ev = next((e for e in reversed(turn_events) if e.get("event") == "turn_end"), None)
    mode = start_ev.get("mode", "") if start_ev else ""
    turn_id = (start_ev or end_ev or turn_events[0]).get("turn_id", "")
    state = end_ev.get("state", "running") if end_ev else "running"

    cards: list[str] = []
    if start_ev is not None:
        cards.append(
            f'<article class="card card-user" data-kind="turn">'
            f'<header class="card-head"><div class="card-title"><span class="badge role-user">用户输入</span>'
            f'{f" <span class=chip>{_esc(mode)}</span>" if mode else ""}</div></header>'
            f'<div class="card-body"><pre class="code">{_esc(start_ev.get("user_input", ""))}</pre></div>'
            f"</article>"
        )

    i = 0
    llm_count = 0
    pending_tool_starts: dict[str, dict[str, Any]] = {}
    while i < len(turn_events):
        ev = turn_events[i]
        ev_type = ev.get("event")
        if ev_type in {"turn_start", "turn_end"}:
            i += 1
            continue
        if ev_type == "llm_request":
            llm_count += 1
            resp_ev = None
            err_ev = None
            if i + 1 < len(turn_events):
                nxt = turn_events[i + 1]
                if nxt.get("event") == "llm_response":
                    resp_ev = nxt
                    i += 1
                elif nxt.get("event") == "llm_error":
                    err_ev = nxt
                    i += 1
            cards.append(_render_llm_pair(ev, resp_ev, err_ev, llm_count))
        elif ev_type == "llm_response":
            llm_count += 1
            cards.append(_render_llm_pair({}, ev, None, llm_count))
        elif ev_type == "llm_error":
            cards.append(
                f'<article class="card card-error" data-kind="llm error">'
                f'<header class="card-head"><div class="card-title">'
                f'<span class="badge badge-err">LLM ERROR</span></div></header>'
                f'<div class="card-body"><pre class="code code-err">{_esc(ev.get("error", ""))}</pre></div>'
                f"</article>"
            )
        elif ev_type == "tool_start":
            cid = str(ev.get("call_id", f"idx-{i}"))
            pending_tool_starts[cid] = ev
        elif ev_type == "tool_result":
            cid = str(ev.get("call_id", ""))
            matched_start = pending_tool_starts.pop(cid, None)
            cards.append(_render_tool_card(matched_start, ev))
        elif ev_type == "hitl_pause":
            kind = ev.get("kind", "pause")
            cards.append(
                f'<article class="card card-pause" data-kind="error pause">'
                f'<header class="card-head"><div class="card-title">'
                f'<span class="badge badge-warn">⏸ HITL PAUSE · {_esc(kind)}</span></div></header>'
                f'<div class="card-body"><pre class="code">{_esc(ev.get("detail", ""))}</pre></div>'
                f"</article>"
            )
        i += 1

    for leftover in pending_tool_starts.values():
        cards.append(_render_tool_card(leftover, None))

    if end_ev is not None:
        reply_text = end_ev.get("reply") if end_ev.get("reply") is not None else end_ev.get("reply_preview", "")
        dur = end_ev.get("duration_ms")
        dur_chip = f'<span class="chip">{_esc(dur)} ms</span>' if dur is not None else ""
        cards.append(
            f'<article class="card card-end" data-kind="turn">'
            f'<header class="card-head"><div class="card-title">'
            f'<span class="badge badge-ok">■ 最终回复 · {_esc(state)}</span></div>'
            f'<div class="chips">{dur_chip}</div></header>'
            f'<div class="card-body">{_render_collapsible_block(str(reply_text), label="最终回复")}</div>'
            f"</article>"
        )

    return (
        f'<section class="turn">'
        f'<div class="turn-head"><h2>Turn {turn_idx}</h2>'
        f'<span class="muted">turn_id: {_esc(turn_id or "-")} · state: {_esc(state)}</span></div>'
        f'<div class="timeline">{"".join(cards)}</div>'
        f"</section>"
    )


def render_trace_html(
    events: list[dict[str, Any]],
    *,
    session_id: str = "",
    trace_path: Path | str | None = None,
) -> str:
    """Render a strictly offline, XSS-safe single-file HTML trace visualization."""
    turns = _group_turns(events)
    llm_reqs = sum(1 for e in events if e.get("event") == "llm_request")
    tool_calls = sum(1 for e in events if e.get("event") == "tool_result")
    total_in = 0
    total_out = 0
    total_cached = 0
    total_cost = 0.0
    total_llm_ms = 0.0
    for ev in events:
        if ev.get("event") == "llm_response":
            usage = ev.get("usage")
            if isinstance(usage, dict):
                total_in += int(usage.get("input_tokens") or 0)
                total_out += int(usage.get("output_tokens") or 0)
                total_cached += int(usage.get("cached_input_tokens") or 0)
                total_cost += float(usage.get("cost_usd") or 0.0)
            lat = ev.get("latency_ms")
            if isinstance(lat, (int, float)):
                total_llm_ms += float(lat)

    effective_sid = session_id or (str(events[0].get("session_id", "")) if events else "")
    path_str = str(trace_path) if trace_path is not None else ""

    turns_html = (
        "".join(_render_turn_section(t, idx) for idx, t in enumerate(turns, 1))
        if turns
        else '<div class="empty">当前会话还没有 Trace 事件记录。</div>'
    )

    cost_item = f'<div class="stat"><span>Cost</span><strong>${total_cost:.4f}</strong></div>' if total_cost > 0 else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MiniCC Trace · {_esc(effective_sid[:12] or "Session")}</title>
<style>
:root {{
  --bg:#0b1020; --panel:#12192c; --panel2:#18223a; --border:#263354;
  --text:#e2e8f0; --muted:#94a3b8; --accent:#38bdf8; --ok:#22c55e;
  --warn:#f59e0b; --err:#ef4444; --purple:#a78bfa;
}}
* {{ box-sizing:border-box; }}
body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"PingFang SC","Microsoft YaHei",sans-serif; background:var(--bg); color:var(--text); line-height:1.5; }}
.wrap {{ max-width:1380px; margin:0 auto; padding:20px; }}
.topbar {{ background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:16px 20px; margin-bottom:16px; }}
.topbar h1 {{ margin:0 0 6px; font-size:18px; color:var(--accent); }}
.path-meta {{ font-size:12px; color:var(--muted); word-break:break-all; margin-bottom:12px; }}
.stats {{ display:flex; flex-wrap:wrap; gap:10px; }}
.stat {{ background:var(--panel2); border:1px solid var(--border); border-radius:8px; padding:8px 12px; min-width:110px; }}
.stat span {{ display:block; font-size:11px; color:var(--muted); text-transform:uppercase; }}
.stat strong {{ font-size:15px; color:#f8fafc; }}
.controls {{ display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-bottom:18px; }}
.controls input {{ flex:1; min-width:220px; background:var(--panel); border:1px solid var(--border); color:var(--text); border-radius:8px; padding:8px 12px; font-size:13px; }}
.btn {{ background:var(--panel2); border:1px solid var(--border); color:var(--text); border-radius:8px; padding:7px 12px; font-size:12px; cursor:pointer; }}
.btn.active {{ border-color:var(--accent); color:var(--accent); background:#0c233a; }}
.turn {{ margin-bottom:24px; }}
.turn-head {{ display:flex; align-items:baseline; gap:12px; margin-bottom:10px; padding-bottom:6px; border-bottom:1px solid var(--border); }}
.turn-head h2 {{ margin:0; font-size:16px; color:#f8fafc; }}
.timeline {{ display:flex; flex-direction:column; gap:12px; }}
.card {{ background:var(--panel); border:1px solid var(--border); border-radius:10px; overflow:hidden; }}
.card-error {{ border-color:#7f1d1d; }}
.card-pause {{ border-color:#78350f; }}
.card-head {{ display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; padding:10px 14px; background:var(--panel2); border-bottom:1px solid var(--border); }}
.card-title {{ display:flex; align-items:center; gap:8px; font-size:13px; }}
.card-body {{ padding:12px 14px; }}
.pair-grid {{ display:grid; grid-template-columns:1.15fr 0.85fr; gap:1px; background:var(--border); }}
@media (max-width:960px) {{ .pair-grid {{ grid-template-columns:1fr; }} }}
.pane {{ background:var(--panel); padding:12px 14px; min-width:0; }}
.pane-title {{ font-size:12px; font-weight:600; color:var(--accent); margin-bottom:8px; }}
.tools-bar {{ display:flex; flex-wrap:wrap; align-items:center; gap:6px; margin-bottom:10px; font-size:12px; }}
.msg-list {{ display:flex; flex-direction:column; gap:8px; }}
.msg {{ background:var(--panel2); border:1px solid var(--border); border-radius:8px; padding:8px 10px; }}
.msg-head {{ display:flex; align-items:center; gap:6px; margin-bottom:6px; font-size:12px; }}
.tc-box {{ background:#0d1526; border:1px solid #1e3a5f; border-radius:8px; padding:8px 10px; margin-top:6px; }}
.tc-head {{ font-size:12px; margin-bottom:6px; color:#7dd3fc; }}
.sub-label {{ font-size:12px; font-weight:600; color:var(--muted); margin:8px 0 4px; }}
.badge {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; }}
.role-system {{ background:#312e81; color:#c7d2fe; }}
.role-user {{ background:#075985; color:#bae6fd; }}
.role-assistant {{ background:#14532d; color:#bbf7d0; }}
.role-tool {{ background:#4c1d95; color:#ddd6fe; }}
.role-other {{ background:#334155; color:#e2e8f0; }}
.badge-llm {{ background:#0c4a6e; color:#7dd3fc; }}
.badge-tool {{ background:#3b0764; color:#e9d5ff; }}
.badge-ok {{ background:#14532d; color:#86efac; }}
.badge-err {{ background:#7f1d1d; color:#fecaca; }}
.badge-warn {{ background:#78350f; color:#fde68a; }}
.chips {{ display:flex; flex-wrap:wrap; gap:6px; }}
.chip {{ background:#0f172a; border:1px solid var(--border); color:#cbd5e1; border-radius:6px; padding:2px 7px; font-size:11px; }}
.chip-err {{ border-color:#991b1b; color:#fca5a5; }}
.chip-warn {{ border-color:#92400e; color:#fcd34d; }}
.muted {{ color:var(--muted); font-size:12px; }}
pre.code {{ margin:0; padding:8px 10px; background:#090e1a; border:1px solid #1e293b; border-radius:6px; font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace; font-size:12px; white-space:pre-wrap; word-break:break-word; max-height:420px; overflow:auto; color:#e2e8f0; }}
pre.code-err {{ border-color:#991b1b; color:#fecaca; }}
details.fold {{ margin-top:4px; }}
details.fold > summary {{ cursor:pointer; font-size:12px; color:#93c5fd; padding:4px 0; list-style-position:inside; }}
.empty {{ padding:32px; text-align:center; color:var(--muted); background:var(--panel); border:1px solid var(--border); border-radius:10px; }}
.hidden {{ display:none !important; }}
</style>
</head>
<body>
<div class="wrap">
  <header class="topbar">
    <h1>MiniCC Session Trace 可视化报告</h1>
    <div class="path-meta">Session: {_esc(effective_sid or "-")} · JSONL: {_esc(path_str or "-")}</div>
    <div class="stats">
      <div class="stat"><span>Turns</span><strong>{len(turns)}</strong></div>
      <div class="stat"><span>LLM Requests</span><strong>{llm_reqs}</strong></div>
      <div class="stat"><span>Tool Calls</span><strong>{tool_calls}</strong></div>
      <div class="stat"><span>Input Tokens</span><strong>{total_in}</strong></div>
      <div class="stat"><span>Output Tokens</span><strong>{total_out}</strong></div>
      <div class="stat"><span>Cached Tokens</span><strong>{total_cached}</strong></div>
      <div class="stat"><span>LLM Latency</span><strong>{round(total_llm_ms, 1)} ms</strong></div>
      {cost_item}
    </div>
  </header>
  <div class="controls">
    <input id="searchBox" type="search" placeholder="搜索消息、工具名、参数或输出关键词..." aria-label="搜索 Trace">
    <button class="btn active" data-filter="all">全部</button>
    <button class="btn" data-filter="llm">LLM</button>
    <button class="btn" data-filter="tool">工具</button>
    <button class="btn" data-filter="error">错误 / 暂停</button>
    <button class="btn" id="expandAll">全部展开</button>
    <button class="btn" id="collapseAll">全部折叠</button>
  </div>
  <main id="traceRoot">{turns_html}</main>
</div>
<script>
(function() {{
  let activeFilter = "all";
  const searchBox = document.getElementById("searchBox");
  const cards = Array.from(document.querySelectorAll(".card"));
  const filterBtns = Array.from(document.querySelectorAll("[data-filter]"));
  function applyFilters() {{
    const q = (searchBox.value || "").trim().toLowerCase();
    for (const card of cards) {{
      const kinds = (card.getAttribute("data-kind") || "").split(/\\s+/);
      const matchKind = activeFilter === "all" || kinds.includes(activeFilter);
      const matchText = !q || card.textContent.toLowerCase().includes(q);
      card.classList.toggle("hidden", !(matchKind && matchText));
    }}
  }}
  for (const btn of filterBtns) {{
    btn.addEventListener("click", () => {{
      activeFilter = btn.getAttribute("data-filter");
      filterBtns.forEach(b => b.classList.toggle("active", b === btn));
      applyFilters();
    }});
  }}
  searchBox.addEventListener("input", applyFilters);
  document.getElementById("expandAll").addEventListener("click", () => {{
    document.querySelectorAll("details.fold").forEach(d => d.open = true);
  }});
  document.getElementById("collapseAll").addEventListener("click", () => {{
    document.querySelectorAll("details.fold").forEach(d => d.open = false);
  }});
}})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("用法：python -m src.adapters.storage.trace_log <trace.jsonl>", file=sys.stderr)
        raise SystemExit(1)
    jsonl_path = Path(sys.argv[1]).expanduser()
    if not jsonl_path.is_file():
        print(f"未找到 Trace 文件：{jsonl_path}", file=sys.stderr)
        raise SystemExit(1)
    trace_logger = SessionTraceLogger(jsonl_path)
    out = trace_logger.write_html_report()
    if out is None:
        print(f"生成 HTML 报告失败：{jsonl_path}", file=sys.stderr)
        raise SystemExit(1)
    print(str(out))
