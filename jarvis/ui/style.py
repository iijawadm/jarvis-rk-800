"""Load the application CSS once per process."""
from __future__ import annotations

from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk

_loaded = False


def load_css() -> None:
    global _loaded
    if _loaded:
        return
    css_path = Path(__file__).with_name("theme.css")
    if not css_path.exists():
        return
    provider = Gtk.CssProvider()
    try:
        provider.load_from_path(str(css_path))
    except Exception:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )
    _loaded = True
