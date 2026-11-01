"""GitHub-backed knowledge for the helper bot: repo sync, search and file tools.

Each sync asks GitHub for the branch head and downloads a tarball only when the
sha changed. Files are extracted into DATA_DIR/helper/repos/<name>/ without the
excluded paths, and the text files are kept in memory for search. Only what is
pushed to GitHub is ever visible here.
"""
from __future__ import annotations

import asyncio
import fnmatch
import io
import json
import logging
import re
import shutil
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import httpx

from ..storage import atomic_write_json

LOGGER = logging.getLogger("market_digest_bot.helper")

GITHUB_API = "https://api.github.com"


def local_or_default(default: Path) -> Path:
    """Prefer an untracked `<name>.local<ext>` next to the shipped sample file."""
    local = default.with_name(f"{default.stem}.local{default.suffix}")
    return local if local.exists() else default


REPOS_FILE = local_or_default(Path(__file__).with_name("repos.json"))
MAX_TARBALL_BYTES = 50 * 1024 * 1024
# Bigger text files are listed but not loaded: at that size they are data, not docs.
MAX_TEXT_FILE_BYTES = 256 * 1024
READ_FILE_MAX_LINES = 400
LIST_FILES_MAX = 200
COMMITS_KEPT = 20
README_PREVIEW_CHARS = 3000
_SEARCH_WINDOW_LINES = 12
_SNIPPET_MAX_CHARS = 800
_REQUEST_TIMEOUT_SECONDS = 60.0

# Internal docs and private folders never reach the bot. Patterns without "/"
# match the file name at any depth; "dir/**" matches that folder at any depth.
DEFAULT_EXCLUDES = (
    "CLAUDE.md",
    "plan*.md",
    "*plan.md",
    "*[-_]plan*.md",
    "plans/**",
    "private/**",
    "work/**",
    "build/**",
    "dist/**",
    "monetization*",
    "docs/archive/**",
    "docs/legal/**",
    ".env*",
    "*secret*",
)
_DATA_SUFFIXES = frozenset((".csv", ".tsv", ".parquet", ".lock", ".map", ".svg"))
_DATA_NAMES = frozenset(("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock", "poetry.lock"))
_PLACEHOLDER_NAMES = frozenset(("license", "license.md", "license.txt", ".gitignore", ".gitattributes"))
_STOPWORDS = frozenset(
    "a an and are as at be by can do does for from how i in is it its of on or the this that to "
    "what when where which who why with you your my me we our".split()
)


class RepoSyncError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class RepoSpec:
    name: str
    github: str
    branch: str | None
    description: str
    links: tuple[str, ...]
    exclude: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RepoFile:
    path: str
    size: int
    # None for binary, data or oversized files: listed, but their content isn't loaded.
    lines: tuple[str, ...] | None


@dataclass(frozen=True, slots=True)
class SearchHit:
    repo: str
    path: str
    start: int  # 1-based, inclusive
    end: int
    score: int
    text: str


def load_repo_specs(path: Path = REPOS_FILE) -> list[RepoSpec]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [
        RepoSpec(
            name=entry["name"],
            github=entry["github"],
            branch=entry.get("branch") or None,
            description=entry.get("description", ""),
            links=tuple(entry.get("links") or ()),
            exclude=tuple(entry.get("exclude") or ()),
        )
        for entry in raw
    ]


def is_excluded(rel_path: str, patterns: tuple[str, ...]) -> bool:
    lowered = rel_path.lower()
    name = lowered.rsplit("/", 1)[-1]
    for pattern in patterns:
        pattern = pattern.strip().lower()
        if not pattern:
            continue
        if pattern.endswith("/**"):
            if f"/{pattern[:-3].strip('/')}/" in f"/{lowered}":
                return True
        elif "/" in pattern:
            if fnmatch.fnmatchcase(lowered, pattern):
                return True
        elif fnmatch.fnmatchcase(name, pattern):
            return True
    return False


def query_terms(query: str) -> list[str]:
    terms = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) > 1 and t not in _STOPWORDS]
    return list(dict.fromkeys(terms))


def extract_tarball(data: bytes, dest: Path, excludes: tuple[str, ...]) -> int:
    """Extract a GitHub tarball into `dest`, dropping its top folder and excluded paths.

    Only regular files are written, and any member that would land outside
    `dest` (`../`, absolute or drive paths) is skipped.
    """
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    root = dest.resolve()
    written = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
        for member in tar:
            if not member.isfile():
                continue
            parts = PurePosixPath(member.name).parts
            if len(parts) < 2:
                continue
            rel = PurePosixPath(*parts[1:])
            if ".." in rel.parts:
                LOGGER.warning("Skipping unsafe tar member %r", member.name)
                continue
            rel_path = rel.as_posix()
            if is_excluded(rel_path, excludes):
                continue
            target = (dest / rel_path).resolve()
            if not target.is_relative_to(root):
                LOGGER.warning("Skipping unsafe tar member %r", member.name)
                continue
            source = tar.extractfile(member)
            if source is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with source, open(target, "wb") as out:
                shutil.copyfileobj(source, out)
            written += 1
    return written


def load_files(repo_dir: Path) -> dict[str, RepoFile]:
    files: dict[str, RepoFile] = {}
    if not repo_dir.is_dir():
        return files
    for path in sorted(repo_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(repo_dir).as_posix()
        size = path.stat().st_size
        files[rel] = RepoFile(path=rel, size=size, lines=_read_text_lines(path, size))
    return files


def _read_text_lines(path: Path, size: int) -> tuple[str, ...] | None:
    name = path.name.lower()
    if size > MAX_TEXT_FILE_BYTES or name in _DATA_NAMES or path.suffix.lower() in _DATA_SUFFIXES:
        return None
    raw = path.read_bytes()
    if b"\0" in raw[:8192]:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return tuple(text.splitlines())


def _has_real_content(files: dict[str, RepoFile]) -> bool:
    return any(PurePosixPath(path).name.lower() not in _PLACEHOLDER_NAMES for path in files)


def _commit_summary(raw: dict[str, Any]) -> dict[str, str]:
    commit = raw.get("commit") or {}
    author = commit.get("author") or {}
    message = (commit.get("message") or "").strip().splitlines()
    return {
        "sha": raw.get("sha", ""),
        "date": (author.get("date") or "")[:10],
        "message": message[0] if message else "",
    }


class KnowledgeBase:
    def __init__(
        self,
        data_dir: Path,
        specs: list[RepoSpec],
        *,
        github_token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.repos_dir = data_dir / "helper" / "repos"
        self.meta_dir = data_dir / "helper" / "repo_meta"
        self.specs = {spec.name: spec for spec in specs}
        self._github_token = github_token
        self._transport = transport
        self._files: dict[str, dict[str, RepoFile]] = {}
        self._meta: dict[str, dict[str, Any]] = {}
        self._sync_results: dict[str, str] = {}
        self._lock = asyncio.Lock()

    def load(self) -> None:
        """Load what earlier syncs left on disk, so answers work before the first sync."""
        for name in self.specs:
            meta_path = self.meta_dir / f"{name}.json"
            if meta_path.exists():
                try:
                    self._meta[name] = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    LOGGER.warning("Ignoring unreadable repo metadata %s", meta_path)
            self._files[name] = load_files(self.repos_dir / name)

    async def sync_all(self) -> dict[str, str]:
        async with self._lock:
            headers = {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "iks-news-helper-bot",
            }
            if self._github_token:
                headers["Authorization"] = f"Bearer {self._github_token}"
            results: dict[str, str] = {}
            # A renamed repo answers 301; following it keeps the sync working
            # instead of silently serving the last copy on disk.
            async with httpx.AsyncClient(
                headers=headers,
                timeout=_REQUEST_TIMEOUT_SECONDS,
                transport=self._transport,
                follow_redirects=True,
            ) as client:
                for spec in self.specs.values():
                    try:
                        results[spec.name] = await self._sync_repo(client, spec)
                    except (httpx.HTTPError, RepoSyncError, tarfile.TarError, OSError) as exc:
                        results[spec.name] = f"error: {exc}"
                    failed = results[spec.name].startswith(("error", "not found"))
                    LOGGER.log(
                        logging.WARNING if failed else logging.INFO,
                        "Repo sync %s: %s",
                        spec.name,
                        results[spec.name],
                    )
                    self._sync_results[spec.name] = results[spec.name]
            return results

    async def _sync_repo(self, client: httpx.AsyncClient, spec: RepoSpec) -> str:
        repo_response = await client.get(f"{GITHUB_API}/repos/{spec.github}")
        if repo_response.status_code == 404:
            return "not found (a private repo needs GITHUB_TOKEN with read access)"
        repo_response.raise_for_status()
        branch = spec.branch or repo_response.json().get("default_branch") or "main"

        commits_response = await client.get(
            f"{GITHUB_API}/repos/{spec.github}/commits",
            params={"sha": branch, "per_page": COMMITS_KEPT},
        )
        if commits_response.status_code == 409:
            return "empty repository"
        commits_response.raise_for_status()
        commits = [_commit_summary(raw) for raw in commits_response.json()]
        if not commits:
            return "empty repository"
        sha = commits[0]["sha"]

        previous = self._meta.get(spec.name) or {}
        if previous.get("sha") == sha and (previous.get("empty") or (self.repos_dir / spec.name).is_dir()):
            return f"unchanged at {sha[:7]}"

        data = await self._download_tarball(client, spec, sha)
        staging = self.repos_dir / f"{spec.name}.tmp"
        excludes = DEFAULT_EXCLUDES + spec.exclude
        await asyncio.to_thread(extract_tarball, data, staging, excludes)
        files = await asyncio.to_thread(load_files, staging)
        final = self.repos_dir / spec.name
        if final.exists():
            await asyncio.to_thread(shutil.rmtree, final)
        empty = not _has_real_content(files)
        if empty:
            await asyncio.to_thread(shutil.rmtree, staging)
            files = {}
        else:
            staging.rename(final)

        meta = {
            "sha": sha,
            "branch": branch,
            "synced_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "empty": empty,
            "commits": commits,
        }
        atomic_write_json(self.meta_dir / f"{spec.name}.json", meta)
        self._meta[spec.name] = meta
        self._files[spec.name] = files
        if empty:
            return f"no content yet at {sha[:7]} (only placeholder files)"
        return f"updated to {sha[:7]} ({len(files)} files)"

    async def _download_tarball(self, client: httpx.AsyncClient, spec: RepoSpec, sha: str) -> bytes:
        buffer = bytearray()
        async with client.stream(
            "GET", f"{GITHUB_API}/repos/{spec.github}/tarball/{sha}", follow_redirects=True
        ) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                buffer.extend(chunk)
                if len(buffer) > MAX_TARBALL_BYTES:
                    raise RepoSyncError(f"tarball is over {MAX_TARBALL_BYTES // (1024 * 1024)} MB")
        return bytes(buffer)

    # --- Prompt context -------------------------------------------------

    def catalog(self) -> str:
        """Stable per-repo overview for the system prompt. It changes only on a sync."""
        blocks: list[str] = []
        for name, spec in self.specs.items():
            meta = self._meta.get(name) or {}
            files = self._files.get(name) or {}
            lines = [f"## {name} ({spec.github})", spec.description]
            if spec.links:
                lines.append("Links: " + ", ".join(spec.links))
            commits = meta.get("commits") or []
            if commits:
                head = commits[0]
                lines.append(f"Last commit: {head['date']} {head['sha'][:7]} \"{head['message']}\"")
            if not files:
                lines.append("No content synced yet. Say so if asked about it.")
                blocks.append("\n".join(lines))
                continue
            top_level = sorted({path.split("/", 1)[0] + ("/" if "/" in path else "") for path in files})
            lines.append("Top level: " + ", ".join(top_level))
            readme = next((files[p] for p in files if p.lower() == "readme.md"), None)
            if readme is not None and readme.lines:
                preview = "\n".join(readme.lines)[:README_PREVIEW_CHARS]
                lines.append(f"README.md (start):\n{preview}")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def status_lines(self) -> list[str]:
        lines = []
        for name in self.specs:
            meta = self._meta.get(name) or {}
            files = self._files.get(name) or {}
            loaded = sum(1 for f in files.values() if f.lines is not None)
            sha = (meta.get("sha") or "")[:7] or "never synced"
            line = f"{name}: {sha}, {len(files)} files ({loaded} searchable), synced {meta.get('synced_at', '-')}"
            last = self._sync_results.get(name, "")
            if last.startswith(("error", "not found")):
                line += f" | LAST SYNC FAILED, serving the older copy: {last}"
            lines.append(line)
        return lines

    def repo_names(self) -> list[str]:
        return list(self.specs)

    # --- Tools ----------------------------------------------------------

    def search(self, query: str, *, repo: str | None = None, limit: int = 8) -> list[SearchHit]:
        terms = query_terms(query)
        if not terms:
            return []
        hits: list[SearchHit] = []
        step = _SEARCH_WINDOW_LINES // 2
        for repo_name, files in self._files.items():
            if repo and repo_name != repo:
                continue
            for file in files.values():
                if file.lines is None:
                    continue
                path_lower = file.path.lower()
                path_bonus = sum(3 for term in terms if term in path_lower)
                doc_bonus = 2 if path_lower.endswith((".md", ".rst", ".txt")) else 0
                best: tuple[int, int] | None = None
                for start in range(0, max(len(file.lines), 1), step):
                    window = "\n".join(file.lines[start:start + _SEARCH_WINDOW_LINES]).lower()
                    counts = [min(window.count(term), 5) for term in terms]
                    distinct = sum(1 for count in counts if count)
                    if not distinct:
                        continue
                    score = sum(counts) + 4 * distinct + path_bonus + doc_bonus
                    if best is None or score > best[0]:
                        best = (score, start)
                if best is None and path_bonus:
                    best = (path_bonus, 0)
                if best is None:
                    continue
                score, start = best
                window_lines = file.lines[start:start + _SEARCH_WINDOW_LINES]
                hits.append(
                    SearchHit(
                        repo=repo_name,
                        path=file.path,
                        start=start + 1,
                        end=start + max(len(window_lines), 1),
                        score=score,
                        text="\n".join(window_lines)[:_SNIPPET_MAX_CHARS],
                    )
                )
        hits.sort(key=lambda hit: (-hit.score, hit.repo, hit.path))
        return hits[:limit]

    def search_tool(self, query: str, repo: str = "") -> str:
        if repo and repo not in self.specs:
            return self._unknown_repo(repo)
        hits = self.search(query, repo=repo or None)
        if not hits:
            return "No matches. Try other words, or list_files to browse."
        return "\n\n".join(f"[{hit.repo}] {hit.path}:{hit.start}-{hit.end}\n{hit.text}" for hit in hits)

    def read_file(self, repo: str, path: str, start_line: int = 1, end_line: int = 0) -> str:
        if repo not in self.specs:
            return self._unknown_repo(repo)
        files = self._files.get(repo) or {}
        file = files.get(path.strip().lstrip("/"))
        if file is None:
            name = PurePosixPath(path).name.lower()
            similar = [p for p in files if PurePosixPath(p).name.lower() == name][:5]
            hint = f" Similar: {', '.join(similar)}." if similar else ""
            return f"No file {path!r} in {repo}.{hint}"
        if file.lines is None:
            return f"{repo}/{file.path} is a binary or data file ({file.size} bytes); its content is not loaded."
        total = len(file.lines)
        start = max(1, start_line)
        if start > max(total, 1):
            return f"{repo}/{file.path} has {total} lines."
        last = start + READ_FILE_MAX_LINES - 1
        end = min(total, last if end_line <= 0 else min(end_line, last))
        body = "\n".join(f"{number}| {file.lines[number - 1]}" for number in range(start, end + 1))
        more = f"\n(lines {end + 1}-{total} not shown)" if end < total else ""
        return f"{repo}/{file.path} lines {start}-{end} of {total}\n{body}{more}"

    def list_files(self, repo: str, prefix: str = "") -> str:
        if repo not in self.specs:
            return self._unknown_repo(repo)
        files = self._files.get(repo) or {}
        wanted = prefix.strip().lstrip("/").lower()
        matches = [file for path, file in files.items() if path.lower().startswith(wanted)]
        if not matches:
            return f"No files under {prefix!r} in {repo}."
        lines = [
            f"{file.path} ({file.size} B{'' if file.lines is not None else ', not loaded'})"
            for file in matches[:LIST_FILES_MAX]
        ]
        if len(matches) > LIST_FILES_MAX:
            lines.append(f"... and {len(matches) - LIST_FILES_MAX} more; narrow the prefix.")
        return "\n".join(lines)

    def recent_changes(self, repo: str) -> str:
        if repo not in self.specs:
            return self._unknown_repo(repo)
        commits = (self._meta.get(repo) or {}).get("commits") or []
        if not commits:
            return f"No commit history synced for {repo}."
        return "\n".join(f"{c['date']} {c['sha'][:7]} {c['message']}" for c in commits)

    def _unknown_repo(self, repo: str) -> str:
        return f"Unknown repo {repo!r}. Known repos: {', '.join(self.specs)}."
