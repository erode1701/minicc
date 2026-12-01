"""Read-only client for the public SkillMD catalog."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import math
import re
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

_API = "https://api.skillmd.com"
_ID_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
JsonRequest = Callable[[str], dict]


@dataclass(frozen=True)
class SkillSearchResult:
    id: str
    name: str
    description: str
    source: str
    verified: bool
    agents: str
    category: str
    avg_rating: float
    rating_count: int
    url: str


def _valid_skill_id(skill_id: str) -> bool:
    parts = skill_id.split("/") if isinstance(skill_id, str) else []
    return len(parts) == 2 and all(_ID_PART.fullmatch(p) and p not in {".", ".."} for p in parts)


class _CatalogRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        target = urlsplit(new_url)
        if target.scheme != "https" or target.hostname != "api.skillmd.com" or target.port not in {None, 443}:
            raise HTTPError(request.full_url, code, "Skill catalog redirected outside its API host.", headers, file)
        return super().redirect_request(request, file, code, message, headers, new_url)


def _request_json(url: str) -> dict:
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "MiniCC"})
    with build_opener(_CatalogRedirectHandler()).open(request, timeout=30 if "/bundle?" in url else 20) as resp:
        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise RuntimeError("Skills catalog response exceeds 5 MB.")
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("Skills catalog returned invalid JSON.") from error
    if not isinstance(value, dict):
        raise RuntimeError("Skills catalog returned an invalid response.")
    return value


def _retry(requester: JsonRequest, url: str) -> dict:
    for attempt in range(2):
        try:
            return requester(url)
        except HTTPError as error:
            if attempt or (error.code != 429 and error.code < 500):
                raise
        except (TimeoutError, ConnectionError, URLError):
            if attempt:
                raise
        sleep(0.25)
    raise RuntimeError("Skills catalog request failed after retry.")


class SkillsCatalogClient:
    """Search and fetch public Skill packages without invoking an installer CLI."""

    def __init__(self, *, request_json: JsonRequest | None = None) -> None:
        self._request_json = request_json or _request_json

    def search(self, query: str, *, limit: int = 5) -> tuple[SkillSearchResult, ...]:
        if not isinstance(query, str) or len(query.strip()) < 2:
            raise ValueError("Skill search query must contain at least two characters.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10:
            raise ValueError("Skill search limit must be between 1 and 10.")
        response = _retry(self._request_json, f"{_API}/v1/search?{urlencode({'q': query.strip(), 'limit': limit})}")
        rows = response.get("items") if isinstance(response, dict) else None
        if not isinstance(rows, list):
            raise RuntimeError("Skills catalog returned an invalid search response.")
        results: list[SkillSearchResult] = []
        for row in rows[:limit]:
            if not isinstance(row, dict) or row.get("type") != "single":
                continue
            sid, name = row.get("slug"), row.get("title")
            if not _valid_skill_id(sid) or not isinstance(name, str) or not name.strip():
                continue
            rating, count = row.get("avg_rating", 0), row.get("rating_count", 0)
            rating = float(rating) if not isinstance(rating, bool) and isinstance(rating, (int, float)) and math.isfinite(rating) else 0.0
            count = count if not isinstance(count, bool) and isinstance(count, int) and count >= 0 else 0
            results.append(SkillSearchResult(
                sid, name.strip(), str(row.get("description") or "").strip(), sid.split("/", 1)[0],
                bool(row.get("verified")), row["agents"] if isinstance(row.get("agents"), str) else "",
                row["category"] if isinstance(row.get("category"), str) else "", rating, count,
                f"https://skillmd.com/skills/{sid}.md",
            ))
        return tuple(results)

    def fetch(self, skill_id: str) -> dict[str, str]:
        if not _valid_skill_id(skill_id):
            raise ValueError("Skill ID must come from a Skills catalog search result.")
        path = "/".join(quote(part, safe="") for part in skill_id.split("/"))
        detail = _retry(self._request_json, f"{_API}/v1/skills/{path}")
        if not isinstance(detail, dict) or detail.get("slug") != skill_id or detail.get("type") not in {None, "single"}:
            raise RuntimeError("Skills catalog returned an invalid or unsupported Skill.")
        bundle = _retry(self._request_json, f"{_API}/api/skills/{path}/bundle?format=json")
        rows = bundle.get("files") if isinstance(bundle, dict) and bundle.get("slug") == skill_id else None
        if not isinstance(rows, list) or len(rows) > 128:
            raise RuntimeError("Invalid or oversized downloadable Skill package.")
        files: dict[str, str] = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("path"), str) or not isinstance(row.get("content_base64"), str):
                raise RuntimeError("Skill package files must contain inline UTF-8 text.")
            if row["path"] in files:
                raise RuntimeError("Skill package contains duplicate file paths.")
            try:
                raw = base64.b64decode(row["content_base64"], validate=True)
                contents = raw.decode("utf-8")
            except (ValueError, UnicodeDecodeError) as error:
                raise RuntimeError("Skill package contains invalid base64 or non-UTF-8 content.") from error
            digest = row.get("sha256")
            if digest is not None and (not isinstance(digest, str) or hashlib.sha256(raw).hexdigest() != digest):
                raise RuntimeError("Skill package file failed its SHA-256 check.")
            files[row["path"]] = contents
        if "SKILL.md" not in files:
            raise RuntimeError("Skill package is missing SKILL.md.")
        return files
