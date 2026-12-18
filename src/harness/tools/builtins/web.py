"""Built-in read-only web search and SSRF-safe web fetch tools (stdlib only)."""

from __future__ import annotations

from collections.abc import Callable
from html.parser import HTMLParser
import ipaddress
import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from src.harness.tools.base import BaseTool, ToolFailure

_USER_AGENT = "MiniCC/1.0 (+https://github.com/minicc)"
_HTTP_TIMEOUT = 15.0
_MAX_FETCH_BYTES = 512 * 1024
_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg"})
_BLOCK_TAGS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "main", "blockquote"})


def _read_http(req: urllib.request.Request, *, max_bytes: int, error_code: str) -> tuple[bytes, str, bool]:
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
            raw = resp.read(max_bytes + 1)
            headers = getattr(resp, "headers", None) or {}
            ctype = headers.get("Content-Type", "") if hasattr(headers, "get") else ""
            truncated = len(raw) > max_bytes
            return raw[:max_bytes], str(ctype), truncated
    except urllib.error.HTTPError as error:
        retryable = error.code >= 500 or error.code == 429
        raise ToolFailure(error_code, f"HTTP {error.code} 请求失败。", retryable=retryable) from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise ToolFailure(error_code, f"网络请求失败：{error}", retryable=True) from error


def _decode_bytes(data: bytes, content_type: str) -> str:
    match = re.search(r"charset=([^\s;]+)", content_type, re.IGNORECASE)
    encoding = match.group(1).strip("\"'") if match else "utf-8"
    try:
        return data.decode(encoding, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def _format_results(items: list[tuple[str, str, str]]) -> str:
    if not items:
        return "未找到与该查询相关的网页结果。"
    lines: list[str] = []
    for idx, (title, url, snippet) in enumerate(items, 1):
        lines.append(f"{idx}. {title or url}")
        lines.append(f"   URL: {url}")
        if snippet:
            lines.append(f"   摘要: {snippet}")
    return "\n".join(lines)


class _DDGResultParser(HTMLParser):
    """Minimal HTML parser extracting result title, URL, and snippet from DuckDuckGo HTML."""

    def __init__(self, limit: int) -> None:
        super().__init__()
        self._limit = limit
        self.items: list[tuple[str, str, str]] = []
        self._in_title = False
        self._in_snippet = False
        self._cur_url = ""
        self._cur_title: list[str] = []
        self._cur_snippet: list[str] = []

    def _flush(self) -> None:
        if self._cur_url and len(self.items) < self._limit:
            title = " ".join("".join(self._cur_title).split())
            snippet = " ".join("".join(self._cur_snippet).split())
            self.items.append((title, self._cur_url, snippet))
        self._cur_url, self._cur_title, self._cur_snippet = "", [], []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        cls = attr_map.get("class") or ""
        if tag == "a" and "result__a" in cls:
            self._flush()
            href = (attr_map.get("href") or "").strip()
            if "uddg=" in href:
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query)
                href = qs.get("uddg", [href])[0]
            self._cur_url = href
            self._in_title = True
        elif "result__snippet" in cls and self._cur_url:
            self._in_snippet = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_title:
            self._in_title = False
        elif self._in_snippet and tag in {"a", "div", "span"}:
            self._in_snippet = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._cur_title.append(data)
        elif self._in_snippet:
            self._cur_snippet.append(data)

    def finish(self) -> list[tuple[str, str, str]]:
        self._flush()
        return self.items


class _HTMLTextExtractor(HTMLParser):
    """Strips script/style/noscript/svg blocks and extracts clean readable text."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if name in _SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and name in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and name in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        if _is_blocked_ip(ip.ipv4_mapped):
            return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    )


def _validate_public_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ToolFailure("INVALID_URL", "仅支持 http 或 https 协议的公开 URL。", retryable=False)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ToolFailure("INVALID_URL", "URL 缺少有效主机名。", retryable=False)
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ToolFailure("SSRF_BLOCKED", f"禁止访问本地或内网主机：{host}", retryable=False)

    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        if _is_blocked_ip(ip_literal):
            raise ToolFailure("SSRF_BLOCKED", f"禁止访问非公网 IP 地址：{host}", retryable=False)
        return cleaned

    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise ToolFailure("WEB_FETCH_ERROR", f"域名解析失败（{host}）：{error}", retryable=True) from error
    if not infos:
        raise ToolFailure("WEB_FETCH_ERROR", f"无法解析主机地址：{host}", retryable=True)
    for info in infos:
        addr = info[4][0]
        try:
            resolved = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            continue
        if _is_blocked_ip(resolved):
            raise ToolFailure("SSRF_BLOCKED", f"域名 {host} 解析到非公网地址，已拦截。", retryable=False)
    return cleaned


class WebSearchTool(BaseTool):
    name = "web_search"
    description = "联网检索公开网页资料，返回标题、URL 与摘要（只读免审批）。"
    read_only = True
    requires_approval = False
    idempotent = True
    timeout_seconds = 20.0
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "搜索关键词。"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 10, "description": "最多返回结果条数（1-10，默认 5）。"},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 10, "description": "limit 的兼容别名（1-10，默认 5）。"},
        },
        "required": ["query"],
        "additionalProperties": False,
    }

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        checkpoint()
        query = str(arguments.get("query") or "").strip()
        if not query:
            raise ToolFailure("INVALID_QUERY", "搜索关键词不能为空。", retryable=False)
        raw_limit = arguments.get("limit", arguments.get("max_results", 5))
        limit = max(1, min(10, int(raw_limit)))

        if tavily_key := os.environ.get("TAVILY_API_KEY", "").strip():
            items = self._search_tavily(query, limit, tavily_key)
        elif bocha_key := os.environ.get("BOCHA_API_KEY", "").strip():
            items = self._search_bocha(query, limit, bocha_key)
        elif brave_key := os.environ.get("BRAVE_API_KEY", "").strip():
            items = self._search_brave(query, limit, brave_key)
        else:
            items = self._search_free(query, limit)
        checkpoint()
        return _format_results(items[:limit])

    def _search_tavily(self, query: str, limit: int, api_key: str) -> list[tuple[str, str, str]]:
        body = json.dumps({"api_key": api_key, "query": query, "max_results": limit, "search_depth": "basic"}).encode("utf-8")
        req = urllib.request.Request(
            "https://api.tavily.com/search",
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": _USER_AGENT},
            method="POST",
        )
        raw, ctype, _ = _read_http(req, max_bytes=_MAX_FETCH_BYTES, error_code="WEB_SEARCH_ERROR")
        data = json.loads(_decode_bytes(raw, ctype))
        return [
            (str(r.get("title") or "").strip(), str(r.get("url") or "").strip(), str(r.get("content") or "").strip())
            for r in data.get("results", [])
            if isinstance(r, dict) and r.get("url")
        ]

    def _search_bocha(self, query: str, limit: int, api_key: str) -> list[tuple[str, str, str]]:
        body = json.dumps({"query": query, "count": limit, "summary": True}).encode("utf-8")
        req = urllib.request.Request(
            "https://api.bochaai.com/v1/web-search",
            data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}", "User-Agent": _USER_AGENT},
            method="POST",
        )
        raw, ctype, _ = _read_http(req, max_bytes=_MAX_FETCH_BYTES, error_code="WEB_SEARCH_ERROR")
        data = json.loads(_decode_bytes(raw, ctype))
        pages = data.get("data", {}).get("webPages", {}).get("value", []) if isinstance(data, dict) else []
        return [
            (str(r.get("name") or "").strip(), str(r.get("url") or "").strip(), str(r.get("summary") or r.get("snippet") or "").strip())
            for r in pages
            if isinstance(r, dict) and r.get("url")
        ]

    def _search_brave(self, query: str, limit: int, api_key: str) -> list[tuple[str, str, str]]:
        url = f"https://api.search.brave.com/res/v1/web/search?q={urllib.parse.quote_plus(query)}&count={limit}"
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "X-Subscription-Token": api_key, "User-Agent": _USER_AGENT},
        )
        raw, ctype, _ = _read_http(req, max_bytes=_MAX_FETCH_BYTES, error_code="WEB_SEARCH_ERROR")
        data = json.loads(_decode_bytes(raw, ctype))
        results = data.get("web", {}).get("results", []) if isinstance(data, dict) else []
        return [
            (str(r.get("title") or "").strip(), str(r.get("url") or "").strip(), str(r.get("description") or "").strip())
            for r in results
            if isinstance(r, dict) and r.get("url")
        ]

    def _search_free(self, query: str, limit: int) -> list[tuple[str, str, str]]:
        bing_url = f"https://cn.bing.com/search?format=rss&q={urllib.parse.quote_plus(query)}"
        bing_err: ToolFailure | None = None
        try:
            req = urllib.request.Request(bing_url, headers={"User-Agent": _USER_AGENT})
            raw, ctype, _ = _read_http(req, max_bytes=_MAX_FETCH_BYTES, error_code="WEB_SEARCH_ERROR")
            root = ET.fromstring(_decode_bytes(raw, ctype))
            items: list[tuple[str, str, str]] = []
            for item in root.findall(".//item"):
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                desc = " ".join((item.findtext("description") or "").split())
                if link:
                    items.append((title, link, desc))
                if len(items) >= limit:
                    break
            if items:
                return items
        except (ToolFailure, ET.ParseError) as error:
            bing_err = error if isinstance(error, ToolFailure) else ToolFailure("WEB_SEARCH_ERROR", f"搜索结果解析失败：{error}", retryable=True)

        ddg_url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote_plus(query)}"
        try:
            req = urllib.request.Request(ddg_url, headers={"User-Agent": _USER_AGENT})
            raw, ctype, _ = _read_http(req, max_bytes=_MAX_FETCH_BYTES, error_code="WEB_SEARCH_ERROR")
            parser = _DDGResultParser(limit)
            parser.feed(_decode_bytes(raw, ctype))
            return parser.finish()
        except ToolFailure:
            if bing_err is not None:
                raise bing_err
            raise


class WebFetchTool(BaseTool):
    name = "web_fetch"
    description = "抓取公开 http/https 网页并提取干净正文（只读免审批，禁止访问内网/本地地址）。"
    read_only = True
    requires_approval = False
    idempotent = True
    timeout_seconds = 20.0
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "要抓取的公开 http 或 https 网页 URL。"},
            "max_chars": {"type": "integer", "minimum": 1, "maximum": 15000, "description": "返回正文最大字符数（默认 6000，上限 15000）。"},
        },
        "required": ["url"],
        "additionalProperties": False,
    }

    def execute(self, arguments: dict, checkpoint: Callable[[], None]) -> str:
        checkpoint()
        url = _validate_public_url(str(arguments.get("url") or ""))
        max_chars = max(1, min(15000, int(arguments.get("max_chars", 6000))))
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "text/html,text/plain,application/json;q=0.9,*/*;q=0.5"})
        raw, ctype, truncated_bytes = _read_http(req, max_bytes=_MAX_FETCH_BYTES, error_code="WEB_FETCH_ERROR")
        checkpoint()
        text = _decode_bytes(raw, ctype)
        if "html" in ctype.lower() or "<html" in text[:500].lower() or "<body" in text[:500].lower():
            extractor = _HTMLTextExtractor()
            extractor.feed(text)
            text = extractor.get_text()
        else:
            text = text.strip()
        if len(text) > max_chars:
            return text[:max_chars] + "…"
        if truncated_bytes:
            return text + "\n[内容超过 512 KiB 读取上限，已截断]"
        return text or "（页面未提取到可见文本内容）"
