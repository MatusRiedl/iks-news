from __future__ import annotations

import unittest

from market_digest_bot.helper.timezone import NICK_LIMIT, build_nick, parse_offset, strip_offset


class OffsetParsingTests(unittest.TestCase):
    def test_valid_offsets_are_normalised(self):
        self.assertEqual(parse_offset("+2"), "+2")
        self.assertEqual(parse_offset("-5"), "-5")
        self.assertEqual(parse_offset("+5:30"), "+5:30")
        self.assertEqual(parse_offset(" -3:30 "), "-3:30")
        self.assertEqual(parse_offset("+05:00"), "+5")
        self.assertEqual(parse_offset("-0"), "+0")
        self.assertEqual(parse_offset("+14"), "+14")

    def test_invalid_offsets_are_rejected(self):
        for bad in ("", "2", "UTC+2", "+15", "-13", "+14:30", "+5:75", "+5:3", "+1:2:3", "++2", "abc"):
            self.assertIsNone(parse_offset(bad), bad)


class NicknameTests(unittest.TestCase):
    def test_suffix_is_added(self):
        self.assertEqual(build_nick("Matus", "+2"), "Matus (UTC+2)")

    def test_existing_suffix_is_replaced_not_doubled(self):
        self.assertEqual(build_nick("Matus (UTC+2)", "-5"), "Matus (UTC-5)")
        self.assertEqual(build_nick("Matus (UTC+5:30)", "+1"), "Matus (UTC+1)")

    def test_long_names_are_shortened_to_fit(self):
        nick = build_nick("x" * 60, "+5:30")
        self.assertEqual(len(nick), NICK_LIMIT)
        self.assertTrue(nick.endswith(" (UTC+5:30)"))

    def test_strip_offset(self):
        self.assertEqual(strip_offset("Matus (UTC+2)"), "Matus")
        self.assertEqual(strip_offset("Matus"), "Matus")
        self.assertEqual(strip_offset("Matus (UTC+2) fan"), "Matus (UTC+2) fan")


if __name__ == "__main__":
    unittest.main()
