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
