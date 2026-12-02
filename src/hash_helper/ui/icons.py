"""Lucide icons (bundled SVG files, ISC licence) drawn in the colour of a theme role.

``icon("play", "accent_text")`` returns a QIcon with crisp pixmaps for the current display scale and a muted
disabled variant. Colours come from the tokens, so nothing here stores a colour, and ``bind_icon`` re-draws an icon
whenever the theme changes.
"""

from __future__ import annotations

import weakref
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QGuiApplication, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from . import theme
from .tokens import STATUS_KEYS, Tokens

ICON_DIR = Path(__file__).resolve().parent / "icons"
STROKE_WIDTH = "1.75"  # Lucide's default is 2; this reads better at 14-18 px

# Every bundled icon. A test checks that each file exists and parses, and that the code uses nothing else.
INVENTORY = frozenset(
    {
        "activity", "archive", "chevron-down", "circle-check", "circle-dashed", "circle-slash", "circle-x", "clock", "copy", "check",
        "file-question-mark", "files", "folder", "folder-plus", "folder-search", "funnel", "info", "layout-dashboard", "lock", "monitor",
        "moon", "play", "refresh-cw", "rotate-ccw-clock", "search", "settings", "shield-check", "sun", "triangle-exclamation-point",
        "x",
    }
)


def _role_colour(t: Tokens, role: str) -> str:
    """A token colour by role: a Tokens field name, or ``status:<key>`` for a status foreground."""
    if role.startswith("status:"):
        return t.status[role.split(":", 1)[1]].fg
    return getattr(t, role)


@lru_cache(maxsize=None)
def _svg_bytes(name: str) -> str:
    if name not in INVENTORY:
        raise KeyError(f"unknown icon {name!r}")
    return (ICON_DIR / f"{name}.svg").read_text(encoding="utf-8")


@lru_cache(maxsize=512)
def _render(name: str, colour: str, size: int, ratio: float, opacity: float) -> QPixmap:
    svg = _svg_bytes(name).replace("currentColor", colour).replace('stroke-width="2"', f'stroke-width="{STROKE_WIDTH}"')
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pixmap = QPixmap(int(round(size * ratio)), int(round(size * ratio)))
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setOpacity(opacity)
    renderer.render(painter, QRectF(0, 0, pixmap.width(), pixmap.height()))
    painter.end()
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


def _ratios() -> tuple[float, ...]:
    screen = QGuiApplication.primaryScreen()
    current = screen.devicePixelRatio() if screen else 1.0
    return tuple(sorted({1.0, 2.0, float(current)}))


def pixmap(name: str, role: str = "text", size: int = 16) -> QPixmap:
    ratio = _ratios()[-1]
    return _render(name, _role_colour(theme.tokens(), role), size, ratio, 1.0)


def icon(name: str, role: str = "text", size: int = 16) -> QIcon:
    """A QIcon for ``name`` in the colour of ``role`` (a token name, or ``status:<key>``)."""
    t = theme.tokens()
    colour = _role_colour(t, role)
    result = QIcon()
    for ratio in _ratios():
        result.addPixmap(_render(name, colour, size, ratio, 1.0), QIcon.Mode.Normal)
        result.addPixmap(_render(name, _role_colour(t, "disabled_text"), size, ratio, 1.0), QIcon.Mode.Disabled)
    return result


# -- keeping icons in step with the theme ---------------------------------------------------------------------------------------

_bound: list[tuple["weakref.ReferenceType", str, str, int, str]] = []


def bind_icon(target, name: str, role: str = "text", size: int = 16, setter: str = "setIcon") -> None:
    """Set ``target``'s icon now and again after every theme change (``setter``: the method that takes a QIcon)."""
    getattr(target, setter)(icon(name, role, size))
    _bound.append((weakref.ref(target), name, role, size, setter))


def refresh_bound_icons(*_args) -> None:
    alive = []
    for ref, name, role, size, setter in _bound:
        target = ref()
        if target is None:
            continue
        try:
            getattr(target, setter)(icon(name, role, size))
        except RuntimeError:  # the Qt object was already deleted
            continue
        alive.append((ref, name, role, size, setter))
    _bound[:] = alive


def clear_cache() -> None:
    _render.cache_clear()


def status_icon(key: str, size: int = 16) -> QIcon:
    return icon(theme.tokens().status[key].icon, f"status:{key}", size)


assert all(theme.tokens().status[key].icon in INVENTORY for key in STATUS_KEYS), "a status icon is not bundled"
