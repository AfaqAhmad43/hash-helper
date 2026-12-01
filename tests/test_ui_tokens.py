"""Design tokens: both themes are complete, accessible, distinguishable, and never green."""

import colorsys
import re
from pathlib import Path

import pytest

from hash_helper.ui import tokens as tk
from hash_helper.ui.icons import ICON_DIR, INVENTORY
from hash_helper.ui.tokens import DARK, LIGHT, THEMES, contrast_ratio

HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")
BOTH = pytest.mark.parametrize("t", [LIGHT, DARK], ids=["light", "dark"])
COLOUR_FIELDS = (
    "window surface surface_subtle rail hover selected hairline border_strong border_control text text_secondary text_muted disabled_text "
    "accent accent_hover accent_pressed accent_text accent_tint scroll_handle scroll_handle_hover"
).split()


def test_the_indigo_studio_accent_is_exact_and_really_indigo():
    assert LIGHT.accent == "#4F46E3" and DARK.accent == "#928FFF"
    for colour in (LIGHT.accent, DARK.accent):
        r, g, b = (int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
        hue = colorsys.rgb_to_hls(r, g, b)[0] * 360
        assert 235 <= hue <= 255, (colour, hue)  # indigo, not azure and not violet


def test_the_page_is_tinted_toward_indigo_and_the_rail_is_its_own_surface():
    assert LIGHT.window == "#F3F4FA" and LIGHT.rail == "#FFFFFF" and DARK.window == "#0F1018" and DARK.rail == "#13141E"
    for t in (LIGHT, DARK):
        r, g, b = (int(t.window[i : i + 2], 16) for i in (1, 3, 5))
        assert b > r  # every neutral leans blue-violet, not neutral grey


def test_inaccessible_is_not_a_violet_that_would_blend_with_the_indigo_accent():
    for t in (LIGHT, DARK):
        def hue(colour):
            r, g, b = (int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
            return colorsys.rgb_to_hls(r, g, b)[0] * 360

        assert abs(hue(t.status[tk.INACCESSIBLE].fg) - hue(t.accent)) > 40


def test_both_themes_define_the_same_tokens_and_statuses():
    assert set(THEMES) == {"light", "dark"}
    assert set(LIGHT.status) == set(DARK.status) == set(tk.STATUS_KEYS)
    for key in tk.STATUS_KEYS:
        a, b = LIGHT.status[key], DARK.status[key]
        assert (a.label, a.icon, a.shape) == (b.label, b.icon, b.shape)  # the meaning is the same in both themes


@BOTH
def test_every_colour_is_a_six_digit_hex(t):
    for name in COLOUR_FIELDS:
        assert HEX.match(getattr(t, name)), name
    for key, style in t.status.items():
        assert HEX.match(style.fg) and HEX.match(style.tint), key


def test_the_dark_theme_is_designed_not_inverted():
    assert contrast_ratio(LIGHT.window, "#FFFFFF") < 1.2 and contrast_ratio(DARK.window, "#000000") < 1.3  # opposite ends
    assert DARK.accent != LIGHT.accent and DARK.accent_text != LIGHT.accent_text
    assert DARK.status[tk.CHANGED].fg != LIGHT.status[tk.CHANGED].fg  # each theme has its own, readable status colours
    # not a mechanical inversion: the dark window is not the RGB complement of the light one
    inverted = "#%02X%02X%02X" % tuple(255 - int(LIGHT.window[i : i + 2], 16) for i in (1, 3, 5))
    assert DARK.window.upper() != inverted


@BOTH
def test_text_reaches_4_5_to_1_on_every_surface_it_sits_on(t):
    for text in (t.text, t.text_secondary, t.text_muted):
        for surface in (t.surface, t.window, t.surface_subtle):
            assert contrast_ratio(text, surface) >= 4.5, (text, surface)
    assert contrast_ratio(t.text, t.selected) >= 4.5 and contrast_ratio(t.text, t.hover) >= 4.5
    assert contrast_ratio(t.accent_text, t.accent) >= 4.5 and contrast_ratio(t.accent_text, t.accent_hover) >= 4.5


@BOTH
def test_controls_the_focus_ring_and_the_accent_reach_3_to_1(t):
    assert contrast_ratio(t.border_control, t.surface) >= 3.0  # an input's edge must be visible
    assert contrast_ratio(t.accent, t.surface) >= 3.0 and contrast_ratio(t.accent, t.window) >= 3.0
    assert contrast_ratio(t.focus, t.selected) >= 3.0  # the focus ring on a selected row


@BOTH
def test_status_text_is_readable_on_its_tint_and_on_the_surface(t):
    for key, style in t.status.items():
        assert contrast_ratio(style.fg, style.tint) >= 4.5, key
        assert contrast_ratio(style.fg, t.surface) >= 4.5, key
        assert contrast_ratio(style.fg, t.window) >= 4.5, key  # also as a dot or an edge bar on the window


@BOTH
def test_the_file_states_are_distinguishable_without_colour_alone(t):
    states = [t.status[k] for k in (tk.CHANGED, tk.MISSING, tk.INACCESSIBLE, tk.MATCHED, tk.NEVER, tk.UNFINISHED)]
    assert len({s.label for s in states}) == len(states)
    assert len({s.icon for s in states}) == len(states)
    assert len({(s.fg, s.shape) for s in states}) == len(states)
    assert t.status[tk.MATCHED].shape == "outline" and t.status[tk.NEVER].shape == "dashed"
    assert t.status[tk.NO_BASELINE].shape == "dashed"
    assert {t.status[k].shape for k in tk.PROBLEM_KEYS} == {"solid"}
    assert len({t.status[k].fg for k in tk.PROBLEM_KEYS}) == 3  # the three problems have three colours


@BOTH
def test_nothing_is_green(t):
    """A stored MATCH is history, never reassurance: no status, tint or accent may be green."""
    colours = [style.fg for style in t.status.values()] + [style.tint for style in t.status.values()] + [t.accent, t.accent_hover]
    for colour in colours:
        r, g, b = (int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
        hue, lightness, saturation = colorsys.rgb_to_hls(r, g, b)
        assert not (0.20 <= hue <= 0.46 and saturation > 0.12 and 0.12 < lightness < 0.92), colour  # ~72 to ~165 degrees


def test_every_status_icon_is_a_bundled_icon():
    for t in (LIGHT, DARK):
        for style in t.status.values():
            assert style.icon in INVENTORY and (ICON_DIR / f"{style.icon}.svg").is_file()


def test_the_matched_status_is_the_neutral_text_colour_family():
    for t in (LIGHT, DARK):
        assert t.status[tk.MATCHED].fg == t.text_secondary  # drawn like secondary text: history, not a reassuring colour


def test_contrast_ratio_matches_known_values():
    assert contrast_ratio("#000000", "#FFFFFF") == pytest.approx(21.0)
    assert contrast_ratio("#777777", "#777777") == pytest.approx(1.0)


def test_geometry_tokens_are_compact_but_comfortable():
    assert tk.ROW_HEIGHT == 38 and tk.CONTROL_HEIGHT == 34 and tk.HEADER_HEIGHT == 30
    assert (tk.RADIUS_SM, tk.RADIUS_MD, tk.RADIUS_LG) == (8, 10, 14)
    assert tk.RAIL_WIDTH == 224 and tk.RAIL_COMPACT_WIDTH == 56 and tk.RAIL_COLLAPSE_BELOW > 820


def test_no_colour_literal_exists_outside_the_token_module():
    """Colours are centralised: no hex colour and no inline style sheet anywhere else in the application."""
    src = Path(__file__).resolve().parent.parent / "src" / "hash_helper"
    offenders = []
    for path in src.rglob("*.py"):
        if path.name == "tokens.py":
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"#[0-9a-fA-F]{6}\b", text):
            offenders.append(f"{path.name}: hex colour")
        if re.search(r"QColor\(\s*[\"']", text):
            offenders.append(f"{path.name}: named colour")
        if "setStyleSheet(" in text and path.name != "theme.py":
            offenders.append(f"{path.name}: inline style sheet")
    assert not offenders, offenders


@BOTH
def test_the_card_shadow_is_a_translucent_argb_colour(t):
    assert re.match(r"^#[0-9A-Fa-f]{8}$", t.shadow) and 0 < int(t.shadow[1:3], 16) < 0xA0  # present, but faint


@BOTH
def test_the_soft_button_border_is_decorative_the_input_border_is_not(t):
    assert contrast_ratio(t.border_strong, t.surface) < 3.0 <= contrast_ratio(t.border_control, t.surface)
    assert contrast_ratio(t.border_strong, t.surface) > contrast_ratio(t.hairline, t.surface)  # still a step stronger than a line
