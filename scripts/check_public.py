#!/usr/bin/env python3
"""Pre-push guard: refuse to publish private data or secrets.

Stdlib only, Python 3.11+.

    python scripts/check_public.py          scan the staged files
    python scripts/check_public.py --all    scan every tracked file

Findings print as ``path:line: rule``. The matched text is never printed.
Exit status 0 means nothing matched, 1 means something did, 2 means git failed.

Extra literal terms (case-insensitive) come from the git-ignored file
``.public-check-terms`` (one per line, ``#`` starts a comment), and the host
part of ``DEPLOY_HOST`` in the git-ignored ``.deploy.env`` is added too.
"""

from __future__ import annotations

import argparse
import ipaddress
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

ROOT = Path(__file__).resolve().parent.parent
SELF = Path(__file__).resolve()
TERMS_FILE = ROOT / ".public-check-terms"
DEPLOY_ENV_FILE = ROOT / ".deploy.env"

# Lock files list many dotted version numbers that look like IPv4 addresses.
LOCKFILE_NAMES = frozenset(
    ("uv.lock", "poetry.lock", "Pipfile.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml")
)

# Values that are clearly template placeholders, such as the ones in .env.example.
PLACEHOLDER = re.compile(r"(?i)your|_here|<|xxx|example|changeme|placeholder")

IPV4 = re.compile(r"(?<![\w.])((?:\d{1,3}\.){3}\d{1,3})(?![\w.])")
VERSION_HINT = re.compile(r"(?i)version|==|>=|<=|~=")
ENV_SECRET = re.compile(
    r"^\s*(DISCORD_TOKEN|ANTHROPIC_API_KEY|OPENAI_\w*API_KEY|GITHUB_TOKEN"
    r"|OPENROUTER_API_KEY|GEMINI_API_KEY|GROQ_API_KEY)=(\S+)"
)


@dataclass(frozen=True)
class Rule:
    name: str
    pattern: re.Pattern[str]


RULES: tuple[Rule, ...] = (
    Rule("windows-user-path", re.compile(r"C:\\Users\\", re.IGNORECASE)),
    Rule("anthropic-key", re.compile(r"sk-ant-")),
    Rule("openai-style-key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    Rule("github-token", re.compile(r"ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}")),
    Rule("discord-webhook-url", re.compile(r"discord(?:app)?\.com/api/webhooks/\d+/[\w-]+", re.IGNORECASE)),
    Rule("discord-bot-token", re.compile(r"[MNO][A-Za-z\d_-]{23,25}\.[\w-]{6}\.[\w-]{27,}")),
)


@dataclass(frozen=True)
class Term:
    source: str  # where the term came from, for the report only
    text: str


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str


def is_public_ipv4(candidate: str) -> bool:
    """True for an IPv4 address that is not private, loopback, unspecified or 255.x."""
    try:
        ip = ipaddress.IPv4Address(candidate)
    except ValueError:
        return False
    if candidate.startswith("255."):
        return False
    return not (ip.is_private or ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast)


def find_matches(
    text: str,
    *,
    path: str = "",
    terms: Sequence[Term] = (),
    check_ipv4: bool = True,
) -> list[Finding]:
    """Return one Finding per matching line and rule. The matched text is not kept."""
    findings: list[Finding] = []
    lowered_terms = [(term, re.compile(re.escape(term.text), re.IGNORECASE)) for term in terms if term.text]
    seen: set[tuple[int, str]] = set()

    def add(line_no: int, rule: str) -> None:
        if (line_no, rule) not in seen:
            seen.add((line_no, rule))
            findings.append(Finding(path, line_no, rule))

    for line_no, line in enumerate(text.splitlines(), start=1):
        for rule in RULES:
            if rule.pattern.search(line):
                add(line_no, rule.name)

        env_match = ENV_SECRET.match(line)
        if env_match and not PLACEHOLDER.search(env_match.group(2)):
            add(line_no, "secret-env-assignment")

        if check_ipv4 and not VERSION_HINT.search(line):
            for match in IPV4.finditer(line):
                if is_public_ipv4(match.group(1)):
                    add(line_no, "public-ipv4")
                    break

        for term, pattern in lowered_terms:
            if pattern.search(line):
                add(line_no, f"private-term ({term.source})")

    return findings


def load_terms(path: Path = TERMS_FILE) -> list[Term]:
    if not path.is_file():
        return []
    terms: list[Term] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        value = raw.strip()
        if value and not value.startswith("#"):
            terms.append(Term(source=f"{path.name}:{number}", text=value))
    return terms


def deploy_host_terms(path: Path = DEPLOY_ENV_FILE) -> list[Term]:
    if not path.is_file():
        return []
    terms: list[Term] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        if raw.strip().startswith("DEPLOY_HOST="):
            host = raw.split("=", 1)[1].strip().strip("\"'").split("@")[-1]
            if len(host) >= 3:
                terms.append(Term(source=f"{path.name}:{number}", text=host))
    return terms


def _run_git(args: list[str]) -> bytes:
    result = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True)
    return result.stdout


def staged_files() -> list[str]:
    output = _run_git(["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"])
    return [name for name in output.decode("utf-8", errors="replace").split("\0") if name]


def tracked_files() -> list[str]:
    output = _run_git(["ls-files", "-z"])
    return [name for name in output.decode("utf-8", errors="replace").split("\0") if name]


def read_staged_blob(rel_path: str) -> bytes:
    """The staged version of a file, which can differ from the working tree."""
    return _run_git(["show", f":{rel_path}"])


def read_working_file(rel_path: str) -> bytes | None:
    path = ROOT / rel_path
    if not path.is_file():
        return None
    return path.read_bytes()


def is_binary(data: bytes) -> bool:
    return b"\0" in data[:8192]


def scan_files(paths: Iterable[str], *, staged: bool, terms: Sequence[Term]) -> list[Finding]:
    findings: list[Finding] = []
    for rel_path in paths:
        normalised = rel_path.replace("\\", "/")
        if (ROOT / rel_path).resolve() == SELF or normalised == "scripts/check_public.py":
            continue
        data = read_staged_blob(rel_path) if staged else read_working_file(rel_path)
        if data is None or is_binary(data):
            continue
        text = data.decode("utf-8", errors="replace")
        check_ipv4 = Path(rel_path).name not in LOCKFILE_NAMES
        findings.extend(find_matches(text, path=rel_path, terms=terms, check_ipv4=check_ipv4))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Refuse to publish private data or secrets.")
    parser.add_argument("--all", action="store_true", help="scan every tracked file, not only the staged ones")
    args = parser.parse_args(argv)

    try:
        paths = tracked_files() if args.all else staged_files()
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"public check: git failed, nothing was checked ({exc})", file=sys.stderr)
        return 2

    terms = [*load_terms(), *deploy_host_terms()]
    findings = scan_files(paths, staged=not args.all, terms=terms)

    if findings:
        for finding in findings:
            print(f"{finding.path}:{finding.line}: {finding.rule}")
        print(f"public check failed: {len(findings)} finding(s). The matched text is not shown.")
        return 1

    print("public check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
