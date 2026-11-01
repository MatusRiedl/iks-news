from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from market_digest_bot.config import AppConfig, ConfigError


class AppConfigTests(unittest.TestCase):
    def test_from_env_uses_local_ollama_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("market_digest_bot.config.load_dotenv", return_value=False), patch.dict(
                os.environ,
                {
                    "DISCORD_TOKEN": "discord-token",
                    "DATA_DIR": temp_dir,
                },
                clear=True,
            ):
                config = AppConfig.from_env()

        self.assertEqual(config.ollama_base_url, "http://localhost:11434")
        self.assertEqual(config.ollama_model, "gemma4:26b")
        self.assertEqual(config.ollama_timeout_seconds, 180)
        self.assertEqual(config.ollama_keep_alive, "10m")
        self.assertEqual(config.ollama_num_ctx, 8192)

    def test_from_env_disables_ollama_when_base_url_blank(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("market_digest_bot.config.load_dotenv", return_value=False), patch.dict(
                os.environ,
                {
                    "DISCORD_TOKEN": "discord-token",
                    "DATA_DIR": temp_dir,
                    "OLLAMA_BASE_URL": "",
                },
                clear=True,
            ):
                config = AppConfig.from_env()

        self.assertIsNone(config.ollama_base_url)
        self.assertIsNone(config.ollama_model)

    def test_from_env_rejects_invalid_ollama_num_ctx(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("market_digest_bot.config.load_dotenv", return_value=False), patch.dict(
                os.environ,
                {
                    "DISCORD_TOKEN": "discord-token",
                    "DATA_DIR": temp_dir,
                    "OLLAMA_NUM_CTX": "0",
                },
                clear=True,
            ):
                with self.assertRaises(ConfigError):
                    AppConfig.from_env()


if __name__ == "__main__":
    unittest.main()
