"""Design tokens: the ONLY place in the application where a colour is written down.

Everything else (palette, style sheet, delegates, icons, widgets) reads these values, so a light
and a dark theme stay consistent and a colour is changed in one place. The two themes are designed
separately: the dark one is not an inversion of the light one.

Semantic status colours mean the same thing on every screen and in both themes, and they are
independent of the brand accent. There is deliberately no green: a stored MATCH is history, so it is
drawn neutral and outlined, never as reassurance.

Contrast (checked by tests): text and status text reach 4.5:1 on the surface they sit on; the accent,
the focus ring and control borders reach 3:1. ``border_control`` is separate from the decorative
``hairline`` because an input's edge has to be visible, while a row separator does not.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType

# -- geometry (logical pixels; Qt scales them with the display) ---------------------------------------------------------------
ROW_HEIGHT = 28
CONTROL_HEIGHT = 32
RADIUS_SM = 6
RADIUS_MD = 8
SPACE = 4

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
    hover: str
    selected: str
    hairline: str
    border_control: str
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
    status: "MappingProxyType[str, StatusStyle]" = field(default_factory=dict)

    @property
    def focus(self) -> str:
        return self.accent


def _status(rows: dict[str, tuple[str, str, str, str, str]]) -> "MappingProxyType[str, StatusStyle]":
    return MappingProxyType({key: StatusStyle(*row) for key, row in rows.items()})


LIGHT = Tokens(
    name="light",
    window="#ECEFF4",
    surface="#FFFFFF",
    surface_subtle="#F5F7FA",
    hover="#EEF2F8",
    selected="#DDE9FB",
    hairline="#E0E5EC",
    border_control="#8892A1",
    text="#17202B",
    text_secondary="#4A5767",
    text_muted="#5F6B7B",
    disabled_text="#9AA4B2",
    accent="#1B5FD6",
    accent_hover="#1550B8",
    accent_pressed="#0F3F96",
    accent_text="#FFFFFF",
    accent_tint="#E2ECFC",
    scroll_handle="#C3CBD6",
    scroll_handle_hover="#A4AEBB",
    status=_status(
        {
            #            label,                  fg,        tint,      icon,                          shape
            CHANGED: ("Changed", "#B42318", "#FCE8E6", "triangle-exclamation-point", "solid"),
            MISSING: ("Missing", "#87570A", "#FFF0CC", "file-question-mark", "solid"),
            INACCESSIBLE: ("Inaccessible", "#6A3BA3", "#EEE6FA", "lock", "solid"),
            MATCHED: ("Matched", "#4A5767", "#EDF0F5", "circle-check", "outline"),
            NEVER: ("Never verified", "#5E6A79", "#EDF0F4", "circle-dashed", "dashed"),
            NO_BASELINE: ("No baseline", "#5E6A79", "#EDF0F4", "circle-slash", "dashed"),
            UNFINISHED: ("Attempt not finished", "#2D5A94", "#E3EDFA", "clock", "solid"),
            WARNING: ("Warning", "#87570A", "#FFF4D6", "circle-x", "solid"),
        }
    ),
)

DARK = Tokens(
    name="dark",
    window="#12161C",
    surface="#1B2028",
    surface_subtle="#212731",
    hover="#232A34",
    selected="#203A60",
    hairline="#2A323D",
    border_control="#6B7889",
    text="#E8EDF3",
    text_secondary="#AAB5C3",
    text_muted="#8794A4",
    disabled_text="#5B6677",
    accent="#5EA3FF",
    accent_hover="#7DB5FF",
    accent_pressed="#4A8DE8",
    accent_text="#071426",
    accent_tint="#1B3355",
    scroll_handle="#3A4452",
    scroll_handle_hover="#505C6D",
    status=_status(
        {
            CHANGED: ("Changed", "#FF8F86", "#3C1F22", "triangle-exclamation-point", "solid"),
            MISSING: ("Missing", "#F2C34F", "#3A3015", "file-question-mark", "solid"),
            INACCESSIBLE: ("Inaccessible", "#C6A9F6", "#2D2444", "lock", "solid"),
            MATCHED: ("Matched", "#AAB5C3", "#242B36", "circle-check", "outline"),
            NEVER: ("Never verified", "#98A4B4", "#242B36", "circle-dashed", "dashed"),
            NO_BASELINE: ("No baseline", "#98A4B4", "#242B36", "circle-slash", "dashed"),
            UNFINISHED: ("Attempt not finished", "#8FBBF2", "#1F3149", "clock", "solid"),
            WARNING: ("Warning", "#F2C34F", "#3A3015", "circle-x", "solid"),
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
