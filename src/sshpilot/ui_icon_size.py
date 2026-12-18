"""The size of the interface's icons (Settings > Appearance > Interface Icon Size).

GTK 4 has no icon-size setting: widgets that show icons at the normal size
carry the ``normal-icons`` style class, and the theme sets the size with the
``-gtk-icon-size`` CSS property (Adwaita: 16px). Icons left to inherit their
size take it from the window. This module puts one rule above the theme for
both, so every such icon follows at once, live. Icons given a size of their
own keep it: large icons, check boxes, status pages, ``set_pixel_size``,
and the window's own minimize/maximize/close buttons.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: The sizes Settings offers; 16 is the theme's own.
SIZES = (16, 18, 20, 24)
DEFAULT_SIZE = 16

#: The size used until one is chosen, per icon theme: Lucide's thin lines
#: read better a little larger.
_THEME_DEFAULTS = {"lucide": 20}


def default_size(icon_theme) -> int:
    """The interface icon size for *icon_theme* while none has been chosen."""
    return _THEME_DEFAULTS.get(icon_theme, DEFAULT_SIZE)


def setting_key(icon_theme) -> str:
    """Where the size chosen for *icon_theme* is saved: each theme keeps its own."""
    return f"ui.icon-sizes.{icon_theme}"


def effective_size(get_setting, icon_theme=None) -> int:
    """The size for *icon_theme* (the current one when None).

    The size chosen for that theme; else one chosen before sizes were kept
    per theme (``ui.icon-size``, for every theme); else the theme's default.
    """
    if icon_theme is None:
        icon_theme = get_setting('icon-theme', 'default')
    chosen = get_setting(setting_key(icon_theme), None)
    if chosen is None:
        chosen = get_setting('ui.icon-size', None)
    return default_size(icon_theme) if chosen is None else chosen

# The rail's buttons are larger and keep their icons 4px bigger than the rest
# (20px next to the default 16).
_RAIL_EXTRA = 4

_provider = None


def css_for(size: int) -> str:
    # The window's own minimize/maximize/close buttons keep the theme's size.
    return (f"window, .normal-icons {{ -gtk-icon-size: {size}px; }}\n"
            f".view-rail button image {{ -gtk-icon-size: {size + _RAIL_EXTRA}px; }}\n"
            f"windowcontrols image {{ -gtk-icon-size: {DEFAULT_SIZE}px; }}\n")


def apply(size) -> int:
    """Show the interface's icons at *size* px (snapped to SIZES); the size used."""
    global _provider
    from gi.repository import Gdk, Gtk

    try:
        size = int(size)
    except (TypeError, ValueError):
        size = DEFAULT_SIZE
    if size not in SIZES:
        size = DEFAULT_SIZE
    display = Gdk.Display.get_default()
    if display is None:
        return size
    if _provider is not None:
        Gtk.StyleContext.remove_provider_for_display(display, _provider)
        _provider = None
    if size != DEFAULT_SIZE:  # the default is the theme's own: no rule at all
        provider = Gtk.CssProvider()
        provider.load_from_string(css_for(size))
        # Above the app's other rules, so the rail's own 20px gives way too.
        Gtk.StyleContext.add_provider_for_display(
            display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        _provider = provider
    logger.debug("Interface icon size: %spx", size)
    return size
