"""Tests for scripts/check_public.py matching rules.

Fake secrets are built by string concatenation, so this file never contains a
literal that the scanner would flag.
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_public.py"
_spec = importlib.util.spec_from_file_location("check_public", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_public = importlib.util.module_from_spec(_spec)
# Dataclasses look their module up in sys.modules while the class is built.
sys.modules["check_public"] = check_public
_spec.loader.exec_module(check_public)


def rules_for(text: str, **kwargs: object) -> set[str]:
    return {finding.rule for finding in check_public.find_matches(text, **kwargs)}


class RuleTests(unittest.TestCase):
    def test_windows_user_path(self) -> None:
        self.assertIn("windows-user-path", rules_for("path = " + "C:" + "\\" + "Users" + "\\" + "someone"))

    def test_anthropic_key(self) -> None:
        self.assertIn("anthropic-key", rules_for("key " + "sk" + "-ant-" + "api03-abc"))

    def test_openai_style_key(self) -> None:
        self.assertIn("openai-style-key", rules_for("key " + "sk" + "-" + "A" * 25))

    def test_github_tokens(self) -> None:
        self.assertIn("github-token", rules_for("token " + "gh" + "p_" + "a" * 36))
        self.assertIn("github-token", rules_for("token " + "github" + "_pat_" + "a" * 30))

    def test_discord_webhook(self) -> None:
        url = "https://discord" + ".com/api/webhooks/123456789012345678/abcDEF_-xyz"
        self.assertIn("discord-webhook-url", rules_for(url))

    def test_discord_bot_token_shape(self) -> None:
        token = "M" + "A" * 24 + "." + "abcdef" + "." + "B" * 28
        self.assertIn("discord-bot-token", rules_for("token " + token))

    def test_env_secret_with_value(self) -> None:
        line = "ANTHROPIC_API_KEY=" + "Ab3q" * 6
        self.assertIn("secret-env-assignment", rules_for(line))

    def test_env_secret_empty_or_placeholder_is_ignored(self) -> None:
        self.assertNotIn("secret-env-assignment", rules_for("DISCORD_TOKEN="))
        self.assertNotIn("secret-env-assignment", rules_for("DISCORD_TOKEN=your_discord_bot_token_here"))
        self.assertNotIn("secret-env-assignment", rules_for("OPENAI_NANO_API_KEY=<paste-here>"))


class IPv4Tests(unittest.TestCase):
    def test_public_address_is_flagged(self) -> None:
        public = "91." + "98.195.150"
        self.assertIn("public-ipv4", rules_for("host " + public))

    def test_private_and_special_addresses_are_not_flagged(self) -> None:
        for address in ("192.168.1.10", "10.0.0.1", "127.0.0.1", "172.16.0.5", "0.0.0.0", "255.255.255.0"):
            with self.subTest(address=address):
                self.assertNotIn("public-ipv4", rules_for("addr " + address))

    def test_is_public_ipv4(self) -> None:
        self.assertTrue(check_public.is_public_ipv4("8." + "8.8.8"))
        self.assertFalse(check_public.is_public_ipv4("192.168.0.1"))
        self.assertFalse(check_public.is_public_ipv4("not-an-ip"))

    def test_version_lines_are_not_flagged(self) -> None:
        self.assertNotIn("public-ipv4", rules_for("version 1.109.1.2"))
        self.assertNotIn("public-ipv4", rules_for("discord.py==2.5.0 host 8." + "8.8.8"))

    def test_ipv4_check_can_be_turned_off(self) -> None:
        self.assertNotIn("public-ipv4", rules_for("host " + "8." + "8.8.8", check_ipv4=False))


class TermTests(unittest.TestCase):
    def test_private_term_is_case_insensitive(self) -> None:
        terms = [check_public.Term(source=".public-check-terms:1", text="Example-Private-Name")]
        findings = check_public.find_matches("see example-private-name here", terms=terms)
        self.assertEqual([f.rule for f in findings], ["private-term (.public-check-terms:1)"])

    def test_finding_does_not_hold_matched_text(self) -> None:
        terms = [check_public.Term(source="t:1", text="hidden-value")]
        findings = check_public.find_matches("hidden-value", path="a.md", terms=terms)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].path, "a.md")
        self.assertEqual(findings[0].line, 1)
        self.assertNotIn("hidden-value", repr(findings[0]))


class CleanTextTests(unittest.TestCase):
    def test_ordinary_text_passes(self) -> None:
        text = "Set DISCORD_TOKEN in .env and run python -m market_digest_bot on Python 3.11."
        self.assertEqual(check_public.find_matches(text), [])


if __name__ == "__main__":
    unittest.main()
