"""Read-only client for the public SkillMD catalog and GitHub HTTPS skill repositories."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import math
import re
from time import sleep
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from src.harness.skills.registry import PACKAGE_MAX_BYTES, PACKAGE_MAX_FILES, RESOURCE_LIMIT, validate_rel_path

_API = "https://api.skillmd.com"
_GITHUB_API = "https://api.github.com"
_TRUSTED_HOSTS = frozenset({"api.skillmd.com", "api.github.com", "raw.githubusercontent.com"})
_ID_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_GH_OWNER_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_GH_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_MAX_RESPONSE_BYTES = 20 * 1024 * 1024

JsonRequest = Callable[[str], Any]
TextRequest = Callable[[str], str]
BytesRequest = Callable[[str], bytes]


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


def _validate_trusted_https_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in _TRUSTED_HOSTS or parsed.port not in {None, 443}:
        raise ValueError(f"Untrusted or non-HTTPS skill download URL: {url}")
    return url


class _CatalogRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        target = urlsplit(new_url)
        if target.scheme != "https" or target.hostname not in _TRUSTED_HOSTS or target.port not in {None, 443}:
            raise HTTPError(request.full_url, code, "Skill catalog redirected outside trusted hosts.", headers, file)
        return super().redirect_request(request, file, code, message, headers, new_url)


def _request_json(url: str) -> dict | list:
    _validate_trusted_https_url(url)
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "MiniCC"})
    with build_opener(_CatalogRedirectHandler()).open(request, timeout=30 if "/bundle?" in url else 20) as resp:
        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise RuntimeError("Skills catalog response exceeds 5 MB.")
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("Skills catalog returned invalid JSON.") from error
    if not isinstance(value, (dict, list)):
        raise RuntimeError("Skills catalog returned an invalid response.")
    return value


def _request_bytes(url: str) -> bytes:
    _validate_trusted_https_url(url)
    request = Request(url, headers={"Accept": "*/*", "User-Agent": "MiniCC"})
    with build_opener(_CatalogRedirectHandler()).open(request, timeout=30) as resp:
        raw = resp.read(RESOURCE_LIMIT + 1)
    if len(raw) > RESOURCE_LIMIT:
        raise RuntimeError(f"Skill file exceeds {RESOURCE_LIMIT // 1_000_000} MB limit.")
    return raw


def _request_text(url: str) -> str:
    raw = _request_bytes(url)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise RuntimeError("Skill file is not valid UTF-8 text.") from error


def _retry(requester: Callable[[str], Any], url: str) -> Any:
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


def parse_github_spec(spec: str) -> tuple[str, str, str, str] | None:
    """Parse github:owner/repo/path[@ref] or https://github.com/owner/repo/tree/<ref>/<path>."""
    if not isinstance(spec, str):
        return None
    raw = spec.strip()
    owner = repo = subpath = ref = ""

    if raw.startswith("github:"):
        body = raw[len("github:") :].strip()
        if "@" in body:
            body, ref = body.rsplit("@", 1)
        else:
            ref = "main"
        parts = body.split("/")
        if len(parts) < 2:
            raise ValueError("GitHub skill spec must be github:owner/repo[/path][@ref].")
        owner, repo = parts[0], parts[1]
        subpath = "/".join(parts[2:])
    elif raw.startswith("https://github.com/"):
        parsed = urlsplit(raw)
        if parsed.hostname != "github.com" or parsed.port not in {None, 443}:
            raise ValueError("Invalid GitHub URL.")
        segments = [seg for seg in parsed.path.split("/") if seg]
        if len(segments) < 2:
            raise ValueError("GitHub URL must include owner and repository.")
        owner, repo = segments[0], segments[1]
        if len(segments) >= 4 and segments[2] in {"tree", "blob"}:
            ref = segments[3]
            subpath = "/".join(segments[4:])
        else:
            ref = "main"
            subpath = "/".join(segments[2:])
    else:
        return None

    if not _GH_OWNER_REPO.fullmatch(owner) or not _GH_OWNER_REPO.fullmatch(repo):
        raise ValueError("Invalid GitHub owner or repository name.")
    if not _GH_REF.fullmatch(ref) or ".." in ref:
        raise ValueError("Invalid GitHub ref.")
    if subpath:
        if "\\" in subpath or subpath.startswith("/"):
            raise ValueError("Invalid GitHub skill path.")
        sub_parts = subpath.split("/")
        if any(p in {"", ".", ".."} for p in sub_parts):
            raise ValueError("GitHub skill path must not contain traversal segments.")
    return owner, repo, subpath, ref


class SkillsCatalogClient:
    """Search and fetch public Skill packages without invoking an installer CLI."""

    def __init__(
        self,
        *,
        request_json: JsonRequest | None = None,
        request_text: TextRequest | None = None,
        request_bytes: BytesRequest | None = None,
    ) -> None:
        self._request_json = request_json or _request_json
        if request_bytes is not None:
            self._request_bytes: BytesRequest = request_bytes
        elif request_text is not None:
            self._request_bytes = lambda url: request_text(url).encode("utf-8")
        else:
            self._request_bytes = _request_bytes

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

    def fetch(self, skill_id: str) -> dict[str, bytes]:
        gh_spec = parse_github_spec(skill_id)
        if gh_spec is not None:
            return self._fetch_github(*gh_spec)
        return self._fetch_skillmd(skill_id)

    def _fetch_github(self, owner: str, repo: str, subpath: str, ref: str) -> dict[str, bytes]:
        encoded_path = "/".join(quote(part, safe="") for part in subpath.split("/") if part)
        base_url = f"{_GITHUB_API}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/contents"
        root_url = f"{base_url}/{encoded_path}?{urlencode({'ref': ref})}" if encoded_path else f"{base_url}?{urlencode({'ref': ref})}"
        prefix = f"{subpath.rstrip('/')}/" if subpath else ""

        files: dict[str, bytes] = {}
        total_bytes = 0

        def _walk_url(api_url: str, depth: int = 0) -> None:
            nonlocal total_bytes
            if depth > 6:
                raise RuntimeError("GitHub skill directory nesting exceeds maximum depth.")
            _validate_trusted_https_url(api_url)
            listing = _retry(self._request_json, api_url)
            if not isinstance(listing, list):
                raise RuntimeError("GitHub contents API did not return a directory listing.")
            for entry in listing:
                if not isinstance(entry, dict):
                    continue
                entry_type = entry.get("type")
                if entry_type == "symlink":
                    raise ValueError("GitHub skill package contains a symlink, which is not allowed.")
                if entry_type not in {"file", "dir"}:
                    raise ValueError(f"Unsupported GitHub entry type: {entry_type}")
                entry_path = str(entry.get("path") or "").strip()
                if prefix and entry_path.startswith(prefix):
                    rel_path = entry_path[len(prefix) :]
                else:
                    rel_path = entry_path or str(entry.get("name") or "")

                if entry_type == "dir":
                    next_url = entry.get("url")
                    if not isinstance(next_url, str) or not next_url.strip():
                        enc_sub = "/".join(quote(p, safe="") for p in entry_path.split("/") if p)
                        next_url = f"{base_url}/{enc_sub}?{urlencode({'ref': ref})}"
                    _walk_url(next_url, depth + 1)
                    continue

                try:
                    normalized = validate_rel_path(rel_path, "GitHub skill package")
                except ValueError:
                    continue
                if normalized in files:
                    raise RuntimeError("GitHub skill package contains duplicate file paths.")
                if len(files) >= PACKAGE_MAX_FILES:
                    raise RuntimeError(f"GitHub skill package exceeds {PACKAGE_MAX_FILES} file limit.")
                download_url = entry.get("download_url")
                if not isinstance(download_url, str) or not download_url.strip():
                    raise RuntimeError(f"GitHub file entry missing download_url: {normalized}")
                _validate_trusted_https_url(download_url)
                raw = _retry(self._request_bytes, download_url)
                if not isinstance(raw, bytes):
                    raise RuntimeError(f"GitHub file response is invalid: {normalized}")
                size = len(raw)
                if size > RESOURCE_LIMIT or (total_bytes := total_bytes + size) > PACKAGE_MAX_BYTES:
                    raise RuntimeError("GitHub skill package exceeds size limit.")
                files[normalized] = raw

        _walk_url(root_url)
        if "SKILL.md" not in files:
            raise RuntimeError("GitHub skill package is missing SKILL.md.")
        return files

    def _fetch_skillmd(self, skill_id: str) -> dict[str, bytes]:
        if not _valid_skill_id(skill_id):
            raise ValueError("Skill ID must come from a Skills catalog search result.")
        path = "/".join(quote(part, safe="") for part in skill_id.split("/"))
        detail = _retry(self._request_json, f"{_API}/v1/skills/{path}")
        if not isinstance(detail, dict) or detail.get("slug") != skill_id or detail.get("type") not in {None, "single"}:
            raise RuntimeError("Skills catalog returned an invalid or unsupported Skill.")
        bundle = _retry(self._request_json, f"{_API}/api/skills/{path}/bundle?format=json")
        rows = bundle.get("files") if isinstance(bundle, dict) and bundle.get("slug") == skill_id else None
        if not isinstance(rows, list) or len(rows) > PACKAGE_MAX_FILES:
            raise RuntimeError("Invalid or oversized downloadable Skill package.")
        files: dict[str, bytes] = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("path"), str) or not isinstance(row.get("content_base64"), str):
                raise RuntimeError("Skill package files must contain inline base64 payloads.")
            if row["path"] in files:
                raise RuntimeError("Skill package contains duplicate file paths.")
            try:
                raw = base64.b64decode(row["content_base64"], validate=True)
            except ValueError as error:
                raise RuntimeError("Skill package contains invalid base64 content.") from error
            digest = row.get("sha256")
            if digest is not None and (not isinstance(digest, str) or hashlib.sha256(raw).hexdigest() != digest):
                raise RuntimeError("Skill package file failed its SHA-256 check.")
            files[row["path"]] = raw
        if "SKILL.md" not in files:
            raise RuntimeError("Skill package is missing SKILL.md.")
        return files
