"""The bundled Lucide icons: present, valid, licensed, recoloured from the theme, and refreshed on a theme change."""

import re
from pathlib import Path

import pytest
from PySide6.QtCore import QByteArray, QSize
from PySide6.QtGui import QImage
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QPushButton

from hash_helper.ui import icons
from hash_helper.ui.icons import ICON_DIR, INVENTORY
from hash_helper.ui.theme import ThemeMode
from hash_helper.ui.tokens import DARK, LIGHT
from ui_support import app, manager, system  # noqa: F401

SRC = Path(__file__).resolve().parent.parent / "src" / "hash_helper"


def test_every_inventory_icon_is_a_valid_svg_and_nothing_else_is_bundled():
    files = {p.stem for p in ICON_DIR.glob("*.svg")}
    assert files == set(INVENTORY)
    for name in INVENTORY:
        renderer = QSvgRenderer(QByteArray((ICON_DIR / f"{name}.svg").read_bytes()))
        assert renderer.isValid(), name
        text = (ICON_DIR / f"{name}.svg").read_text(encoding="utf-8")
        assert 'stroke="currentColor"' in text and "<script" not in text.lower() and "href=" not in text.lower()


def test_the_licence_and_the_source_note_travel_with_the_icons():
    licence = (ICON_DIR / "LICENSE.txt").read_text(encoding="utf-8")
    assert "ISC License" in licence and "Lucide" in licence and "MIT" in licence  # ISC plus the Feather MIT notice
    source = (ICON_DIR / "SOURCE.md").read_text(encoding="utf-8")
    assert "1.73.0" in source and "lucide-icons/lucide" in source
    notices = SRC.parent.parent / "THIRD_PARTY_NOTICES.md"
    assert notices.is_file() and "Lucide" in notices.read_text(encoding="utf-8")


def test_the_code_only_uses_bundled_icons():
    used = set()
    patterns = (
        r'bind_icon\([^,\n]+,\s*"([a-z0-9-]+)"', r'icon_pixmap\(\s*"([a-z0-9-]+)"', r'set_icon\(\s*"([a-z0-9-]+)"',
        r'\bicon\s*=\s*"([a-z0-9-]+)"', r'\(self\._\w+,\s*"([a-z0-9-]+)"\)', r'^\s*"([a-z0-9-]+)", "(?:accent|status:\w+|text_muted)"\),?$',
    )
    for path in SRC.rglob("*.py"):
        if path.name == "icons.py":
            continue
        text = path.read_text(encoding="utf-8")
        for pattern in patterns:
            used |= set(re.findall(pattern, text, flags=re.M))
    for zipped in re.findall(r'zip\(self\._tab_icons, \(([^)]*)\)\)', (SRC / "main_window.py").read_text(encoding="utf-8")):
        used |= set(re.findall(r'"([a-z0-9-]+)"', zipped))
    assert used, "the scan found nothing"
    assert used <= INVENTORY, used - INVENTORY


def dominant(image: QImage) -> tuple[int, int, int]:
    """The most common (nearly) opaque colour of an icon image."""
    counts: dict[tuple[int, int, int], int] = {}
    for y in range(image.height()):
        for x in range(image.width()):
            c = image.pixelColor(x, y)
            if c.alpha() > 200:
                key = (c.red(), c.green(), c.blue())
                counts[key] = counts.get(key, 0) + 1
    assert counts, "the icon image is empty"
    return max(counts, key=counts.get)


def rgb(colour: str) -> tuple[int, int, int]:
    return tuple(int(colour[i : i + 2], 16) for i in (1, 3, 5))


def same(a: tuple[int, int, int], b: tuple[int, int, int], tolerance: int = 6) -> bool:
    return all(abs(x - y) <= tolerance for x, y in zip(a, b))


def test_an_icon_is_drawn_in_the_colour_of_its_role(app, manager):
    pixmap = icons.pixmap("check", "accent", 16)
    assert same(dominant(pixmap.toImage()), rgb(LIGHT.accent))
    manager.set_mode(ThemeMode.DARK)
    assert same(dominant(icons.pixmap("check", "accent", 16).toImage()), rgb(DARK.accent))


def test_a_status_icon_uses_the_status_colour(app, manager):
    image = icons.status_icon("changed", 16).pixmap(QSize(16, 16)).toImage()
    assert same(dominant(image), rgb(LIGHT.status["changed"].fg))


def test_an_icon_is_sharp_at_every_display_scale(app):
    base = icons._render("play", LIGHT.text, 16, 1.0, 1.0)
    big = icons._render("play", LIGHT.text, 16, 2.0, 1.0)
    assert (base.width(), big.width()) == (16, 32) and big.devicePixelRatio() == 2.0


def test_a_disabled_button_gets_the_muted_variant(app, manager):
    button = QPushButton("x")
    button.setIcon(icons.icon("play", "text"))
    normal = button.icon().pixmap(QSize(16, 16), button.icon().Mode.Normal).toImage()
    disabled = button.icon().pixmap(QSize(16, 16), button.icon().Mode.Disabled).toImage()
    assert same(dominant(normal), rgb(LIGHT.text)) and same(dominant(disabled), rgb(LIGHT.disabled_text))


def test_an_unknown_icon_is_refused(app):
    with pytest.raises(KeyError):
        icons.icon("not-an-icon")


def test_a_bound_icon_follows_the_theme(app, manager):
    button = QPushButton("play")
    icons.bind_icon(button, "play", "text", 16)
    before = dominant(button.icon().pixmap(QSize(16, 16)).toImage())
    manager.set_mode(ThemeMode.DARK)
    after = dominant(button.icon().pixmap(QSize(16, 16)).toImage())
    assert same(before, rgb(LIGHT.text)) and same(after, rgb(DARK.text))
    manager.set_mode(ThemeMode.LIGHT)
    assert same(dominant(button.icon().pixmap(QSize(16, 16)).toImage()), rgb(LIGHT.text))


def test_a_deleted_widget_does_not_break_the_refresh(app, manager):
    button = QPushButton("x")
    icons.bind_icon(button, "check", "text", 16)
    button.deleteLater()
    app.processEvents()
    manager.set_mode(ThemeMode.DARK)  # must not raise for the dead widget
    manager.set_mode(ThemeMode.LIGHT)
