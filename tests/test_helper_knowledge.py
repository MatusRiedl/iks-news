from __future__ import annotations

import asyncio
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

import httpx

from market_digest_bot.helper.knowledge import (
    DEFAULT_EXCLUDES,
    READ_FILE_MAX_LINES,
    KnowledgeBase,
    RepoSpec,
    extract_tarball,
    is_excluded,
    load_repo_specs,
    local_or_default,
)

SHA = "a1b2c3d4e5f6a7b8c9d0a1b2c3d4e5f6a7b8c9d0"


def _spec(name: str = "demo", github: str = "owner/demo") -> RepoSpec:
    return RepoSpec(name=name, github=github, branch=None, description="Demo repo.", links=(), exclude=())


def _tarball(files: dict[str, str], *, top: str = "owner-demo-a1b2c3d") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path, content in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(f"{top}/{path}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class ExcludeTests(unittest.TestCase):
    def test_internal_docs_and_private_folders_are_excluded(self):
        for path in (
            "CLAUDE.md",
            "docs/CLAUDE.md",
            "plan.md",
            "docs/release-plan.md",
            "docs/plans/phase1.md",
            "private/notes.txt",
            "tools/private/key.txt",
            "build/app.exe",
            "docs/archive/old.md",
            "docs/legal/terms.md",
            ".env",
            ".env.production",
            "config/client_secret.json",
            "MONETIZATION.md",
        ):
            self.assertTrue(is_excluded(path, DEFAULT_EXCLUDES), path)

    def test_normal_files_are_kept(self):
        for path in (
            "README.md",
            "QUICKSTART.md",
            "AGENTS.md",
            "CHANGELOG.md",
            "docs/install.md",
            "src/planner.py",
            "tools/build_rosters.py",
        ):
            self.assertFalse(is_excluded(path, DEFAULT_EXCLUDES), path)

    def test_repo_specific_patterns(self):
        self.assertTrue(is_excluded("AGENTS.md", DEFAULT_EXCLUDES + ("AGENTS.md",)))
        self.assertTrue(is_excluded("data/raw/huge.json", ("data/raw/**",)))
        self.assertTrue(is_excluded("notes/todo.md", ("notes/*.md",)))
        self.assertFalse(is_excluded("docs/todo.md", ("notes/*.md",)))


class LocalConfigTests(unittest.TestCase):
    def test_local_file_wins_over_the_shipped_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "repos.json"
            sample.write_text("[]", encoding="utf-8")
            self.assertEqual(local_or_default(sample), sample)
            local = Path(tmp) / "repos.local.json"
            local.write_text("[]", encoding="utf-8")
            self.assertEqual(local_or_default(sample), local)

    def test_shipped_sample_repos_load(self):
        from market_digest_bot.helper.knowledge import REPOS_FILE

        sample = REPOS_FILE.with_name("repos.json")
        specs = load_repo_specs(sample)
        self.assertTrue(specs)
        self.assertTrue(all("/" in spec.github for spec in specs))


class ExtractTarballTests(unittest.TestCase):
    def test_strips_top_folder_and_drops_excluded_and_unsafe_members(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for name, content in (
                ("top/README.md", b"# Demo"),
                ("top/src/app.py", b"print('hi')"),
                ("top/CLAUDE.md", b"internal"),
                ("top/../escape.txt", b"bad"),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
            link = tarfile.TarInfo("top/link")
            link.type = tarfile.SYMTYPE
            link.linkname = "/etc/passwd"
            tar.addfile(link)

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "repo"
            written = extract_tarball(buffer.getvalue(), dest, DEFAULT_EXCLUDES)
            self.assertEqual(written, 2)
            self.assertTrue((dest / "README.md").is_file())
            self.assertTrue((dest / "src" / "app.py").is_file())
            self.assertFalse((dest / "CLAUDE.md").exists())
            self.assertFalse((dest / "link").exists())
            self.assertFalse((Path(tmp) / "escape.txt").exists())


class _FakeGitHub:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files
        self.tarball_requests = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/owner/demo":
            return httpx.Response(200, json={"default_branch": "main"})
        if path == "/repos/owner/demo/commits":
            assert request.url.params["sha"] == "main"
            commit = {"sha": SHA, "commit": {"author": {"date": "2026-10-19T12:00:00Z"}, "message": "Add docs\n\nbody"}}
            return httpx.Response(200, json=[commit])
        if path == f"/repos/owner/demo/tarball/{SHA}":
            self.tarball_requests += 1
            return httpx.Response(200, content=_tarball(self.files))
        return httpx.Response(404, json={"message": "Not Found"})


class SyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _kb(self, github: _FakeGitHub, spec: RepoSpec | None = None) -> KnowledgeBase:
        return KnowledgeBase(
            self.data_dir, [spec or _spec()], transport=httpx.MockTransport(github.handler)
        )

    def test_sync_downloads_once_and_skips_an_unchanged_sha(self):
        github = _FakeGitHub({"README.md": "# Demo\nInstall with setup.exe", "CLAUDE.md": "secret plan"})
        kb = self._kb(github)
        first = asyncio.run(kb.sync_all())
        self.assertTrue(first["demo"].startswith("updated to a1b2c3d"), first)
        second = asyncio.run(kb.sync_all())
        self.assertEqual(second["demo"], "unchanged at a1b2c3d")
        self.assertEqual(github.tarball_requests, 1)

        meta = json.loads((self.data_dir / "helper" / "repo_meta" / "demo.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["commits"][0]["message"], "Add docs")
        self.assertFalse((self.data_dir / "helper" / "repos" / "demo" / "CLAUDE.md").exists())

        # A restart loads the synced files from disk without hitting GitHub.
        restarted = self._kb(github)
        restarted.load()
        self.assertIn("setup.exe", restarted.search_tool("install setup"))
        self.assertIn("Last commit: 2026-10-19 a1b2c3d \"Add docs\"", restarted.catalog())

    def test_placeholder_only_repo_has_no_content(self):
        github = _FakeGitHub({"LICENSE": "MIT"})
        kb = self._kb(github)
        result = asyncio.run(kb.sync_all())
        self.assertIn("no content yet", result["demo"])
        self.assertIn("No content synced yet", kb.catalog())
        self.assertEqual(asyncio.run(kb.sync_all())["demo"], "unchanged at a1b2c3d")

    def test_missing_repo_explains_the_token(self):
        kb = self._kb(_FakeGitHub({}), _spec(github="owner/private"))
        self.assertIn("GITHUB_TOKEN", asyncio.run(kb.sync_all())["demo"])

    def test_renamed_repo_is_followed_through_the_redirect(self):
        github = _FakeGitHub({"README.md": "# Demo", "CHANGELOG.md": "## 0.91.0"})

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/repos/old/name"):
                moved = str(request.url).replace("/repos/old/name", "/repos/owner/demo", 1)
                return httpx.Response(301, headers={"Location": moved})
            return github.handler(request)

        kb = KnowledgeBase(
            self.data_dir, [_spec(github="old/name")], transport=httpx.MockTransport(handler)
        )
        result = asyncio.run(kb.sync_all())
        self.assertTrue(result["demo"].startswith("updated to a1b2c3d"), result)
        self.assertIn("0.91.0", kb.search_tool("changelog 0.91.0"))

    def test_failed_sync_is_flagged_in_status(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"message": "boom"})

        kb = KnowledgeBase(self.data_dir, [_spec()], transport=httpx.MockTransport(handler))
        with self.assertLogs("market_digest_bot.helper", level="WARNING"):
            result = asyncio.run(kb.sync_all())
        self.assertTrue(result["demo"].startswith("error"), result)
        self.assertIn("LAST SYNC FAILED", kb.status_lines()[0])


class ToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        data_dir = Path(self._tmp.name)
        repo = data_dir / "helper" / "repos" / "demo"
        (repo / "docs").mkdir(parents=True)
        (repo / "src").mkdir()
        (repo / "README.md").write_text("# Demo\nSee docs/install.md.\n", encoding="utf-8")
        (repo / "docs" / "install.md").write_text(
            "# Install\nOn Windows, run the installer.\nWindows Defender may warn; click More info.\n",
            encoding="utf-8",
        )
        (repo / "src" / "main.py").write_text("def main():\n    # windows\n    pass\n", encoding="utf-8")
        (repo / "src" / "long.py").write_text("\n".join(f"x = {i}" for i in range(1000)), encoding="utf-8")
        (repo / "logo.png").write_bytes(b"\x89PNG\0\0binary")
        self.kb = KnowledgeBase(data_dir, [_spec()])
        self.kb.load()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_search_ranks_the_matching_doc_first(self):
        hits = self.kb.search("install windows defender")
        self.assertEqual(hits[0].path, "docs/install.md")
        self.assertEqual(hits[0].start, 1)

    def test_search_skips_binary_files_and_unknown_repos(self):
        self.assertEqual(self.kb.search("png binary"), [])
        self.assertIn("Unknown repo", self.kb.search_tool("install", "nope"))

    def test_read_file_caps_lines(self):
        text = self.kb.read_file("demo", "src/long.py")
        self.assertIn(f"lines 1-{READ_FILE_MAX_LINES} of 1000", text)
        self.assertIn(f"(lines {READ_FILE_MAX_LINES + 1}-1000 not shown)", text)
        self.assertIn("1| x = 0", text)

    def test_read_file_range_and_bounds(self):
        self.assertIn("lines 2-3 of 3", self.kb.read_file("demo", "/docs/install.md", 2, 99))
        self.assertIn("has 3 lines", self.kb.read_file("demo", "docs/install.md", 50))
        self.assertIn("Similar: docs/install.md", self.kb.read_file("demo", "install.md"))
        self.assertIn("binary or data file", self.kb.read_file("demo", "logo.png"))

    def test_list_files_marks_unloaded_files(self):
        listing = self.kb.list_files("demo", "")
        self.assertIn("logo.png (12 B, not loaded)", listing)
        self.assertEqual(self.kb.list_files("demo", "src/").count("\n"), 1)


if __name__ == "__main__":
    unittest.main()
