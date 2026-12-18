"""Settings ▸ Advanced ▸ Graphics ▸ Rounded Corners (macOS).

On macOS, GTK 4.22 can leave parts of a window unpainted, so the window shows
what is behind it (gaphor/gaphor#4245, GTK work item 8214). Gaphor traced it
to square windows: with ``border-radius: 0`` GTK adds no rounded clip at the
top of the window's render tree, transforms and opacity nodes end up at the
top level, and macOS redraws go wrong. A 1px radius fixed it
(gaphor/gaphor#4330).

libadwaita squares a window when it is maximized, full screen or tiled, so
those states keep a 1px radius here. Applied live, through one display-wide
style provider.
"""

from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger(__name__)

CONFIG_KEY = "ui.macos_rounded_corners"

CSS = """
window.maximized,
window.fullscreen,
window.tiled,
window.tiled-top,
window.tiled-bottom,
window.tiled-left,
window.tiled-right {
  border-radius: 1px;
}
"""

_provider = None


def supported(platform: Optional[str] = None) -> bool:
    import sys

    return (sys.platform if platform is None else platform) == "darwin"


def enabled_in(config) -> bool:
    try:
        return bool(config.get_setting(CONFIG_KEY, True))
    except Exception:
        return True


def is_installed() -> bool:
    return _provider is not None


def set_enabled(enabled: bool) -> None:
    """Add or remove the 1px-corner rule for every window of the display."""
    global _provider
    from gi.repository import Gdk, Gtk

    display = Gdk.Display.get_default()
    if display is None:
        return
    if enabled and _provider is None:
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS) if hasattr(provider, "load_from_string") \
            else provider.load_from_data(CSS.encode())
        # Above libadwaita's own rule that squares these states.
        Gtk.StyleContext.add_provider_for_display(
            display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        _provider = provider
        logger.debug("Rounded-corner fix on")
    elif not enabled and _provider is not None:
        Gtk.StyleContext.remove_provider_for_display(display, _provider)
        _provider = None
        logger.debug("Rounded-corner fix off")


def apply_from_config(config) -> None:
    """At startup: on macOS, follow the saved setting (default on)."""
    if supported():
        set_enabled(enabled_in(config))
