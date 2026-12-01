"""Design tokens: the ONLY place in the application where a colour is written down.

Everything else (palette, style sheet, delegates, icons, widgets) reads these values, so a light
and a dark theme stay consistent and a colour is changed in one place. The two themes are designed
separately: the dark one is not an inversion of the light one.

Semantic status colours mean the same thing on every screen and in both themes, and they are
independent of the brand accent. There is deliberately no green: a stored MATCH is history, so it is
drawn neutral, never as reassurance.

Contrast (checked by tests): text and status text reach 4.5:1 on the surface they sit on; the accent,
the focus ring and control borders reach 3:1. ``border_control`` is separate from the decorative
``hairline`` because an input's edge has to be visible, while a row separator does not.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType

# -- geometry (logical pixels; Qt scales them with the display) ---------------------------------------------------------------
ROW_HEIGHT = 38
HEADER_HEIGHT = 30
CONTROL_HEIGHT = 34
RADIUS_SM = 8  # controls and chips
RADIUS_MD = 10  # bars and navigation items
RADIUS_LG = 14  # cards
SPACE = 4
RAIL_WIDTH = 224
RAIL_COMPACT_WIDTH = 56
RAIL_COLLAPSE_BELOW = 980  # window width under which the navigation shows icons only

# Status keys, shared by the table delegates, the icons and the tests.
CHANGED, MISSING, INACCESSIBLE, MATCHED = "changed", "missing", "inaccessible", "matched"
NEVER, NO_BASELINE, UNFINISHED, WARNING = "never", "nobase", "unfinished", "warning"
PROBLEM_KEYS = (CHANGED, MISSING, INACCESSIBLE)  # drawn with an edge bar on their row
STATUS_KEYS = (CHANGED, MISSING, INACCESSIBLE, MATCHED, NEVER, NO_BASELINE, UNFINISHED, WARNING)


@dataclass(frozen=True)
class StatusStyle:
    label: str
    fg: str  # text, dot and icon colour
    tint: str  # a soft background for chips and bars
    icon: str  # bundled Lucide icon name
    shape: str  # "solid" | "outline" | "dashed": a second cue besides colour


@dataclass(frozen=True)
class Tokens:
    name: str  # "light" | "dark"
    window: str
    surface: str
    surface_subtle: str
    rail: str
    hover: str
    selected: str
    hairline: str
    border_strong: str  # a button's soft edge (its label identifies it)
    border_control: str  # an input's edge: 3:1
    text: str
    text_secondary: str
    text_muted: str
    disabled_text: str
    accent: str
    accent_hover: str
    accent_pressed: str
    accent_text: str
    accent_tint: str
    scroll_handle: str
    scroll_handle_hover: str
    shadow: str  # the card shadow, #AARRGGBB
    status: "MappingProxyType[str, StatusStyle]" = field(default_factory=dict)

    @property
    def focus(self) -> str:
        return self.accent


def _status(rows: dict[str, tuple[str, str, str, str, str]]) -> "MappingProxyType[str, StatusStyle]":
    return MappingProxyType({key: StatusStyle(*row) for key, row in rows.items()})


LIGHT = Tokens(
    name="light",
    window="#F3F4FA",
    surface="#FFFFFF",
    surface_subtle="#F7F8FC",
    rail="#FFFFFF",
    hover="#F1F2FA",
    selected="#E8E6FD",
    hairline="#E3E5F0",
    border_strong="#CDD0E2",
    border_control="#8A8FA8",
    text="#1A1B2E",
    text_secondary="#51546D",
    text_muted="#5F6380",
    disabled_text="#A0A3B8",
    accent="#4F46E3",
    accent_hover="#4038C9",
    accent_pressed="#322BA8",
    accent_text="#FFFFFF",
    accent_tint="#ECEAFD",
    scroll_handle="#CBCEE0",
    scroll_handle_hover="#A9ADC6",
    shadow="#121A1B2E",
    status=_status(
        {
            #            label,                  fg,        tint,      icon,                          shape
            CHANGED: ("Changed", "#BE2530", "#FCE8EA", "triangle-exclamation-point", "solid"),
            MISSING: ("Missing", "#8F5E0A", "#FFF1D4", "file-question-mark", "solid"),
            INACCESSIBLE: ("Inaccessible", "#0B6B87", "#DDF1F7", "lock", "solid"),
            MATCHED: ("Matched", "#51546D", "#EDEFF6", "circle-check", "outline"),
            NEVER: ("Never verified", "#5C6079", "#EDEFF6", "circle-dashed", "dashed"),
            NO_BASELINE: ("No baseline", "#5C6079", "#EDEFF6", "circle-slash", "dashed"),
            UNFINISHED: ("Attempt not finished", "#4A5CA6", "#E7EBFA", "clock", "solid"),
            WARNING: ("Warning", "#8F5E0A", "#FFF1D4", "circle-x", "solid"),
        }
    ),
)

DARK = Tokens(
    name="dark",
    window="#0F1018",
    surface="#1A1C29",
    surface_subtle="#212434",
    rail="#13141E",
    hover="#222537",
    selected="#2A2B5C",
    hairline="#2B2E42",
    border_strong="#3C4058",
    border_control="#6F7391",
    text="#ECEDF6",
    text_secondary="#A9ACC3",
    text_muted="#9296AF",
    disabled_text="#5D6078",
    accent="#928FFF",
    accent_hover="#ABA9FF",
    accent_pressed="#7B77F0",
    accent_text="#0E0D2A",
    accent_tint="#262657",
    scroll_handle="#3A3E56",
    scroll_handle_hover="#51567A",
    shadow="#59000000",
    status=_status(
        {
            CHANGED: ("Changed", "#FF8C95", "#3D1F27", "triangle-exclamation-point", "solid"),
            MISSING: ("Missing", "#F4C568", "#392E16", "file-question-mark", "solid"),
            INACCESSIBLE: ("Inaccessible", "#70D0EA", "#153440", "lock", "solid"),
            MATCHED: ("Matched", "#A9ACC3", "#252839", "circle-check", "outline"),
            NEVER: ("Never verified", "#9A9DB5", "#252839", "circle-dashed", "dashed"),
            NO_BASELINE: ("No baseline", "#9A9DB5", "#252839", "circle-slash", "dashed"),
            UNFINISHED: ("Attempt not finished", "#9EB1F2", "#232B4B", "clock", "solid"),
            WARNING: ("Warning", "#F4C568", "#392E16", "circle-x", "solid"),
        }
    ),
)

THEMES = {"light": LIGHT, "dark": DARK}


# -- contrast (WCAG 2.x) -------------------------------------------------------------------------------------------------------


def _luminance(hex_colour: str) -> float:
    value = hex_colour.lstrip("#")
    channels = [int(value[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast_ratio(foreground: str, background: str) -> float:
    a, b = _luminance(foreground), _luminance(background)
    high, low = max(a, b), min(a, b)
    return (high + 0.05) / (low + 0.05)
