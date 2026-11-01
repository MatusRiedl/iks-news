from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from market_digest_bot.html_preview import _inline_format, _open_preview_file


class HtmlPreviewTests(unittest.TestCase):
    def test_inline_format_renders_masked_links(self) -> None:
        rendered = _inline_format("[Story title](https://example.com) *(Reuters)*")

        self.assertIn('href="https://example.com"', rendered)
        self.assertIn(">Story title</a>", rendered)
        self.assertIn("<em>(Reuters)</em>", rendered)

    def test_open_preview_file_uses_webbrowser_when_available(self) -> None:
        with patch("market_digest_bot.html_preview.webbrowser.open", return_value=True) as open_mock:
            method = _open_preview_file(Path("data/preview.html").resolve())

        self.assertEqual(method, "webbrowser")
        open_mock.assert_called_once()

    def test_open_preview_file_falls_back_to_startfile(self) -> None:
        with (
            patch("market_digest_bot.html_preview.webbrowser.open", return_value=False),
            patch.object(os, "startfile") as startfile_mock,
        ):
            method = _open_preview_file(Path("data/preview.html").resolve())

        self.assertEqual(method, "os.startfile")
        startfile_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
