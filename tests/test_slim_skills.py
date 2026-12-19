"""Unit tests for the slim Pi-style Skill registry and model-facing Skill tools."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import tempfile
import unittest

from src.harness.skills import (
    InstallSkillTool,
    LoadSkillTool,
    ManageSkillTool,
    SearchSkillsTool,
    SkillRegistry,
    SkillsCatalogClient,
)
from src.harness.tools.base import ToolFailure


def _noop_checkpoint() -> None:
    return None


def _write_skill(base: Path, folder: str, name: str, description: str, body: str = "Follow these steps.", extra: dict[str, str] | None = None) -> Path:
    skill_dir = base / folder
    skill_dir.mkdir(parents=True, exist_ok=True)
    content = f"---\nname: {name}\ndescription: {description}\ntags: [demo, test]\n---\n\n{body}\n"
    (skill_dir / "SKILL.md").write_text(content, encoding="utf-8")
    for rel, text in (extra or {}).items():
        target = skill_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return skill_dir


class TestSlimSkills(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.skills_root = self.root / "minicc" / "skills"
        self.shared_skills_root = self.root / "agents" / "skills"
        self.state_path = self.root / "minicc" / "skills.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_registry(self, *, feature_enabled: bool = True) -> SkillRegistry:
        return SkillRegistry(
            self.workspace,
            skills_root=self.skills_root,
            shared_skills_root=self.shared_skills_root,
            state_path=self.state_path,
            feature_enabled=feature_enabled,
        )

    def test_discovery_toggle_and_persistence(self) -> None:
        _write_skill(self.skills_root, "pdf-helper", "pdf-helper", "Parse and merge PDF files")
        _write_skill(self.workspace / ".agents" / "skills", "repo-review", "repo-review", "Review Python code changes")

        reg = self._make_registry()
        names = [s.name for s in reg.all_skills()]
        self.assertEqual(names, ["pdf-helper", "repo-review"])
        self.assertEqual(reg.get("pdf-helper").source, "installed")
        self.assertEqual(reg.get("repo-review").source, "workspace")

        self.assertTrue(reg.disable("pdf-helper"))
        self.assertFalse(reg.get("pdf-helper").enabled)

        # Persisted across new registry instance.
        reg2 = self._make_registry()
        self.assertFalse(reg2.get("pdf-helper").enabled)
        self.assertTrue(reg2.enable("pdf-helper"))
        self.assertTrue(reg2.get("pdf-helper").enabled)

        # Global toggle.
        self.assertTrue(reg2.set_enabled(False))
        self.assertFalse(reg2.enabled)
        self.assertEqual(reg2.select("pdf"), ())
        self.assertTrue(reg2.set_enabled(True))

    def test_precise_retrieval_and_small_library_fallback(self) -> None:
        _write_skill(self.skills_root, "sql-tuning", "sql-tuning", "Optimize slow PostgreSQL queries and indexes")
        _write_skill(self.skills_root, "ppt-maker", "ppt-maker", "生成精美的 PPT 演示文稿")
        _write_skill(self.skills_root, "git-rebase", "git-rebase", "Interactive git rebase conflict resolution")

        reg = self._make_registry()
        # Exact/BM25 English match ranks first.
        hits = reg.select("帮我优化 PostgreSQL 慢查询", limit=2)
        self.assertEqual(hits[0].name, "sql-tuning")

        # Chinese match ranks first.
        hits_zh = reg.select("做一个漂亮的 PPT 演示文稿", limit=2)
        self.assertEqual(hits_zh[0].name, "ppt-maker")

        # Pi-style fallback when enabled skills <= limit and query has no lexical hit.
        fallback = reg.select("totally unrelated query", limit=5)
        self.assertEqual(len(fallback), 3)

    def test_install_import_uninstall_and_workspace_protection(self) -> None:
        reg = self._make_registry()
        src_dir = self.root / "external-skill"
        _write_skill(
            src_dir.parent,
            "external-skill",
            "csv-cleaner",
            "Clean messy CSV datasets",
            extra={"references/rules.md": "Always trim whitespace."},
        )

        installed = reg.import_local(src_dir)
        self.assertEqual(installed.name, "csv-cleaner")
        self.assertEqual(installed.source, "installed")
        self.assertEqual(reg.list_resources("csv-cleaner"), ("references/rules.md",))

        loaded = reg.load("csv-cleaner", resource_path="references/rules.md")
        self.assertIsNotNone(loaded)
        self.assertIn("Always trim whitespace.", loaded.content)

        # Path traversal & .env blocked.
        with self.assertRaises(ValueError):
            reg.load("csv-cleaner", resource_path="../secrets.txt")
        with self.assertRaises(ValueError):
            reg.load("csv-cleaner", resource_path=".env")

        # Duplicate install blocked.
        with self.assertRaises(FileExistsError):
            reg.import_local(src_dir)

        # Uninstall installed skill works.
        self.assertTrue(reg.uninstall("csv-cleaner"))
        self.assertIsNone(reg.get("csv-cleaner"))
        self.assertFalse((self.skills_root / "csv-cleaner").exists())

        # Workspace skill cannot be uninstalled.
        ws_dir = _write_skill(self.workspace / ".agents" / "skills", "local-ws", "local-ws", "Workspace only skill")
        reg.reload()
        with self.assertRaises(ValueError):
            reg.uninstall("local-ws")
        self.assertTrue(ws_dir.exists())

    def test_natural_language_tools_end_to_end(self) -> None:
        reg = self._make_registry()
        bundle_skill_md = base64.b64encode(
            b"---\nname: web-scraper\ndescription: Extract structured data from HTML pages\n---\n\nUse BeautifulSoup.\n"
        ).decode("ascii")

        def fake_json(url: str):  # noqa: ANN202
            if "/v1/search?" in url:
                return {
                    "items": [
                        {
                            "type": "single",
                            "slug": "acme/web-scraper",
                            "title": "web-scraper",
                            "description": "Extract structured data from HTML pages",
                            "verified": True,
                        }
                    ]
                }
            if "/v1/skills/acme/web-scraper" in url:
                return {"slug": "acme/web-scraper", "type": "single"}
            if "/bundle?format=json" in url:
                return {
                    "slug": "acme/web-scraper",
                    "files": [{"path": "SKILL.md", "content_base64": bundle_skill_md}],
                }
            raise AssertionError(f"Unexpected URL: {url}")

        catalog = SkillsCatalogClient(request_json=fake_json)
        search_tool = SearchSkillsTool(catalog, reg)
        install_tool = InstallSkillTool(catalog, reg)
        manage_tool = ManageSkillTool(reg)
        load_tool = LoadSkillTool(reg)

        # 1. Search catalog.
        raw_search = search_tool.execute({"query": "html scraper", "source": "catalog"}, _noop_checkpoint)
        items = json.loads(raw_search)
        self.assertEqual(items[0]["id"], "acme/web-scraper")

        # 2. Install via approval spec.
        spec = install_tool.approval({"skill_id": "acme/web-scraper"}, _noop_checkpoint)
        self.assertIn("acme/web-scraper", spec.preview)
        install_msg = spec.execute(_noop_checkpoint)
        self.assertIn("已安装 web-scraper", install_msg)

        # 3. Load installed skill.
        loaded_out = load_tool.execute({"name": "web-scraper"}, _noop_checkpoint)
        self.assertIn("Use BeautifulSoup.", loaded_out)

        # 4. Disable -> load fails -> enable -> load succeeds.
        self.assertIsNone(manage_tool.approval({"action": "disable", "name": "web-scraper"}, _noop_checkpoint))
        self.assertIn("已关闭", manage_tool.execute({"action": "disable", "name": "web-scraper"}, _noop_checkpoint))
        with self.assertRaises(ToolFailure):
            load_tool.execute({"name": "web-scraper"}, _noop_checkpoint)

        self.assertIn("已开启", manage_tool.execute({"action": "enable", "name": "web-scraper"}, _noop_checkpoint))
        self.assertIn("Use BeautifulSoup.", load_tool.execute({"name": "web-scraper"}, _noop_checkpoint))

        # 5. Uninstall requires approval and deletes skill.
        uninstall_spec = manage_tool.approval({"action": "uninstall", "name": "web-scraper"}, _noop_checkpoint)
        self.assertIsNotNone(uninstall_spec)
        self.assertIn("卸载", uninstall_spec.preview)
        self.assertIn("已卸载", uninstall_spec.execute(_noop_checkpoint))
        self.assertIsNone(reg.get("web-scraper"))

    def test_shared_agents_skills_and_binary_templates(self) -> None:
        # Shared ~/.agents/skills discovery and uninstall protection.
        shared_dir = _write_skill(self.shared_skills_root, "shared-deck", "shared-deck", "Shared global skill")
        reg = self._make_registry()
        shared = reg.get("shared-deck")
        self.assertIsNotNone(shared)
        self.assertEqual(shared.source, "shared")
        with self.assertRaises(ValueError):
            reg.uninstall("shared-deck")
        self.assertTrue(shared_dir.exists())

        # Local import with binary image + PPTX template preserved byte-for-byte.
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\xfd"
        pptx_bytes = b"PK\x03\x04\x14\x00\x06\x00fake-pptx-binary\xff\x00"
        src_dir = _write_skill(self.root, "ppt-pack", "ppt-pack", "Build decks from templates")
        (src_dir / "assets").mkdir()
        (src_dir / "assets" / "logo.png").write_bytes(png_bytes)
        (src_dir / "templates").mkdir()
        (src_dir / "templates" / "base.pptx").write_bytes(pptx_bytes)

        installed = reg.import_local(src_dir)
        self.assertEqual(installed.name, "ppt-pack")
        self.assertEqual((self.skills_root / "ppt-pack" / "assets" / "logo.png").read_bytes(), png_bytes)
        self.assertEqual((self.skills_root / "ppt-pack" / "templates" / "base.pptx").read_bytes(), pptx_bytes)
        self.assertEqual(reg.list_resources("ppt-pack"), ("assets/logo.png", "templates/base.pptx"))

        # Reading binary resource via load() returns clear path hint instead of silent drop.
        with self.assertRaises(ValueError) as ctx:
            reg.load("ppt-pack", resource_path="templates/base.pptx")
        self.assertIn("binary asset", str(ctx.exception))
        self.assertIn("base.pptx", str(ctx.exception))

        # GitHub fetch with binary image + template succeeds byte-for-byte.
        def fake_gh_json(url: str):  # noqa: ANN202
            if url.endswith("/contents/skills/gh-ppt?ref=main"):
                return [
                    {"type": "file", "path": "skills/gh-ppt/SKILL.md", "download_url": "https://raw.githubusercontent.com/acme/repo/main/skills/gh-ppt/SKILL.md"},
                    {"type": "dir", "path": "skills/gh-ppt/assets", "url": "https://api.github.com/repos/acme/repo/contents/skills/gh-ppt/assets?ref=main"},
                ]
            if url.endswith("/contents/skills/gh-ppt/assets?ref=main"):
                return [
                    {"type": "file", "path": "skills/gh-ppt/assets/cover.png", "download_url": "https://raw.githubusercontent.com/acme/repo/main/skills/gh-ppt/assets/cover.png"},
                ]
            raise AssertionError(f"Unexpected GitHub URL: {url}")

        def fake_gh_bytes(url: str) -> bytes:
            if url.endswith("SKILL.md"):
                return b"---\nname: gh-ppt\ndescription: GitHub PPT skill with binary assets\n---\n\nUse assets/cover.png.\n"
            if url.endswith("cover.png"):
                return png_bytes
            raise AssertionError(f"Unexpected download URL: {url}")

        gh_catalog = SkillsCatalogClient(request_json=fake_gh_json, request_bytes=fake_gh_bytes)
        fetched = gh_catalog.fetch("github:acme/repo/skills/gh-ppt@main")
        gh_skill = reg.install_package("github:acme/repo/skills/gh-ppt@main", fetched)
        self.assertEqual(gh_skill.name, "gh-ppt")
        self.assertEqual((self.skills_root / "gh-ppt" / "assets" / "cover.png").read_bytes(), png_bytes)

        load_out = LoadSkillTool(reg).execute({"name": "gh-ppt"}, _noop_checkpoint)
        self.assertIn(f'dir="{self.skills_root / "gh-ppt"}"', load_out)
        self.assertIn("assets/cover.png", load_out)


if __name__ == "__main__":
    unittest.main()
