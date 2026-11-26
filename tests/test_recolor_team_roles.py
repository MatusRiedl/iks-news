import importlib.util
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "recolor_team_roles", Path(__file__).resolve().parents[1] / "scripts" / "recolor_team_roles.py"
)
rt = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = rt
_spec.loader.exec_module(rt)


def test_all_team_colours_reach_contrast():
    bg = rt.hex_to_rgb(rt.BACKGROUND)
    for _, _, _, colour in rt.TEAMS:
        out = rt.brighten_for_dark(colour, min_contrast=4.0)
        assert rt.contrast(rt.hex_to_rgb(out), bg) >= 4.0


def test_readable_colour_untouched():
    assert rt.brighten_for_dark("FFB81C") == "FFB81C"


def test_hue_preserved_when_brightened():
    import colorsys

    out = rt.hex_to_rgb(rt.brighten_for_dark("00205B", min_contrast=4.0))
    hue_in = colorsys.rgb_to_hls(*(c / 255 for c in rt.hex_to_rgb("00205B")))[0]
    hue_out = colorsys.rgb_to_hls(*(c / 255 for c in out))[0]
    assert abs(hue_in - hue_out) < 0.02


def test_role_matching():
    assert rt.match_team("🏒 Boston Bruins") == ["BOS"]
    assert rt.match_team("bruins") == ["BOS"]
    assert rt.match_team("TOR") == ["TOR"]
    assert rt.match_team("Rangers") == ["NYR"]
    assert rt.match_team("Blue Jackets") == ["CBJ"]
    assert rt.match_team("Moderator") == []
    assert rt.match_team("Blues Fans") == ["STL"]


def test_plan_skips_managed_and_flags_hierarchy():
    roles = [
        (1, "Boston Bruins", 0x000000, False, 3),
        (2, "Some Bot", 0, True, 9),
        (3, "Toronto Maple Leafs", 0x00205B, False, 20),
    ]
    changes, _, missing, _ = rt.plan_changes(roles, bot_top_position=10, min_contrast=4.5)
    assert [c.abbr for c in changes] == ["BOS", "TOR"]
    assert changes[0].editable and not changes[1].editable
    assert len(missing) == 30


def test_existing_colour_kept_black_falls_back_to_table():
    assert rt.pick_base(0x041E42, "C8102E", use_existing=True) == ("041E42", "existing")
    assert rt.pick_base(0x111111, "A2AAAD", use_existing=True) == ("A2AAAD", "table")
    assert rt.pick_base(0x8E9090, "041E42", use_existing=True)[1] == "existing"
    assert rt.pick_base(0x041E42, "C8102E", use_existing=False)[1] == "table"
