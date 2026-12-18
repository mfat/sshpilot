"""Choosing Lucide makes GTK draw the app's icons from the bundled theme.

Opt-in only: SSHPILOT_GUI_TESTS=1 pytest -m gui
"""

import pytest

from tests._gui_harness import requires_gui  # the `gui` fixture comes from conftest

requires_gui()

pytestmark = pytest.mark.gui


def _lookup(name):
    from gi.repository import Gdk, Gtk

    theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
    paintable = theme.lookup_icon(name, None, 16, 1, Gtk.TextDirection.NONE, 0)
    file = paintable.get_file()
    return file.get_path() or file.get_uri() if file else paintable.get_icon_name()


def test_lucide_theme_draws_named_icons_and_falls_back_for_the_rest(gui, monkeypatch, tmp_path):
    from gi.repository import Gdk, GLib, Gtk

    from sshpilot import icon_utils

    monkeypatch.setattr(icon_utils.GLib, "get_user_cache_dir", lambda: str(tmp_path))
    settings = Gtk.Settings.get_for_display(Gdk.Display.get_default())
    try:
        assert icon_utils.apply_icon_theme("lucide", 2.0)
        gui.pump(100)
        themes_dir = str(icon_utils.icon_themes_dir() / "sshpilot-lucide-200")

        # Asked for by name, as set_icon_name, .ui files and libadwaita do.
        assert _lookup("list-add-symbolic").startswith(themes_dir)
        assert _lookup("pan-down-symbolic").startswith(themes_dir)
        # Through the resolver, as most of the app does.
        gicon = icon_utils.get_gicon_for_icon_name("folder-symbolic")
        theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        paintable = theme.lookup_by_gicon(gicon, 16, 1, Gtk.TextDirection.NONE, 0)
        assert paintable.get_file().get_path().startswith(themes_dir)
        # A brand mark the theme does not draw keeps the bundled default.
        assert not _lookup("brand-docker-symbolic").startswith(themes_dir)

        # The Settings slider: the same names redraw from the thinner theme, live.
        assert icon_utils.set_lucide_stroke(0.5)
        gui.pump(100)
        thin_dir = str(icon_utils.icon_themes_dir() / "sshpilot-lucide-050")
        assert _lookup("list-add-symbolic").startswith(thin_dir)
        paintable = theme.lookup_by_gicon(gicon, 16, 1, Gtk.TextDirection.NONE, 0)
        assert paintable.get_file().get_path().startswith(thin_dir)
    finally:
        settings.reset_property("gtk-icon-theme-name")
        monkeypatch.setattr(icon_utils, "_desktop_icon_theme", None)
        monkeypatch.setattr(icon_utils, "_theme_icon_names", frozenset())
        icon_utils._gicon_cache.clear()
        GLib.MainContext.default().iteration(False)


def test_line_width_slider_takes_only_built_widths(gui, monkeypatch):
    # Snapping in value-changed fought a drag: GTK set 1.9, the handler 2.0,
    # the next pointer motion 1.9 again, and the knob jumped back and forth.
    from gi.repository import Gtk

    from sshpilot import icon_utils

    applied = []
    monkeypatch.setattr(icon_utils, "set_lucide_stroke", applied.append)
    config = gui.window.config
    saved = config.get_setting('icon-theme-stroke', 2.0)
    try:
        gui.window.show_preferences('appearance')
        gui.pump(500)
        prefs = gui.window._preferences_window
        scale = prefs.icon_stroke_scale
        scale.set_value(2.0)

        # What a drag delivers: an unsnapped value; the slider never holds it.
        scale.emit('change-value', Gtk.ScrollType.JUMP, 1.9)
        assert scale.get_value() == 2.0
        scale.emit('change-value', Gtk.ScrollType.JUMP, 1.4)
        assert scale.get_value() == 1.5
        scale.emit('change-value', Gtk.ScrollType.JUMP, 7.0)
        assert scale.get_value() == 3.0

        # One wheel notch, one quarter step (GTK's own wheel step is a page).
        prefs._on_icon_stroke_scroll(None, 0, 1, scale)    # down
        assert scale.get_value() == 2.75
        prefs._on_icon_stroke_scroll(None, 0, -1, scale)   # up
        assert scale.get_value() == 3.0
        prefs._on_icon_stroke_scroll(None, 0, -1, scale)   # up, at the top
        assert scale.get_value() == 3.0

        assert applied == [1.5, 3.0, 2.75, 3.0]
        assert config.get_setting('icon-theme-stroke') == 3.0
    finally:
        config.set_setting('icon-theme-stroke', saved)
