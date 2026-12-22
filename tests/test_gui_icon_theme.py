"""Choosing Lucide makes GTK draw the app's icons from the bundled theme.

Opt-in only: scripts/run-gui-tests.sh tests/test_gui_icon_theme.py
"""

import configparser
from pathlib import Path

import pytest

from tests._gui_harness import requires_gui  # the `gui` fixture comes from conftest

requires_gui()

pytestmark = pytest.mark.gui

REPO = Path(__file__).resolve().parent.parent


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
        # The window's own controls keep their look; the app's close buttons
        # use the theme's.
        for control in ("window-close-symbolic", "window-minimize-symbolic",
                        "window-maximize-symbolic", "window-restore-symbolic"):
            assert not _lookup(control).startswith(themes_dir), control
        assert _lookup("sshpilot-close-symbolic").startswith(themes_dir)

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
        monkeypatch.setattr(icon_utils, "_active_family", None)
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
        applied.clear()

        # What a drag delivers: an unsnapped value; the slider never holds it.
        scale.emit('change-value', Gtk.ScrollType.JUMP, 1.9)
        assert scale.get_value() == 2.0
        scale.emit('change-value', Gtk.ScrollType.JUMP, 1.4)
        assert scale.get_value() == 1.5
        scale.emit('change-value', Gtk.ScrollType.JUMP, 7.0)
        assert scale.get_value() == 3.0

        # One wheel notch, one quarter step (GTK's own wheel step is a page).
        prefs._on_step_scroll(None, 0, 1, scale)    # down
        assert scale.get_value() == 2.75
        prefs._on_step_scroll(None, 0, -1, scale)   # up
        assert scale.get_value() == 3.0
        prefs._on_step_scroll(None, 0, -1, scale)   # up, at the top
        assert scale.get_value() == 3.0

        assert applied == [1.5, 3.0, 2.75, 3.0]
        assert config.get_setting('icon-theme-stroke') == 3.0
    finally:
        config.set_setting('icon-theme-stroke', saved)


def test_material_theme_is_drawn_and_its_options_apply_live(gui, monkeypatch, tmp_path):
    from gi.repository import Gdk, GLib, Gtk

    from sshpilot import icon_utils
    from sshpilot import material_icon_theme as mit

    if not mit.available():
        pytest.skip("fontTools is not installed")
    monkeypatch.setattr(icon_utils.GLib, "get_user_cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(mit.GLib, "get_user_cache_dir", lambda: str(tmp_path))
    settings = Gtk.Settings.get_for_display(Gdk.Display.get_default())

    def drawn_into(fragment, ms=15000):
        for _i in range(ms // 50):
            path = _lookup("list-add-symbolic")
            if fragment in path:
                return path
            gui.pump(50)
        return _lookup("list-add-symbolic")

    try:
        # Nothing drawn yet: the worker draws it and it applies when done.
        assert icon_utils.apply_icon_theme("material", material=mit.MaterialOptions())
        path = drawn_into("sshpilot-material-rounded-w400-")
        assert "/material-icon-themes/" in path and "/20/actions/" in path, path

        # A Settings change: a new theme, drawn and applied live.
        assert icon_utils.set_material_options(
            mit.MaterialOptions(style="sharp", weight=700, fill=True))
        path = drawn_into("sshpilot-material-sharp-w700-f1-")
        assert "sshpilot-material-sharp-w700-f1-" in path, path

        # Automatic optical size: a large icon comes from the 48 directory.
        from gi.repository import Gtk as _Gtk
        theme = _Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        big = theme.lookup_icon("list-add-symbolic", None, 128, 1, _Gtk.TextDirection.NONE, 0)
        assert "/48/actions/" in big.get_file().get_path()
    finally:
        settings.reset_property("gtk-icon-theme-name")
        monkeypatch.setattr(icon_utils, "_desktop_icon_theme", None)
        monkeypatch.setattr(icon_utils, "_theme_icon_names", frozenset())
        monkeypatch.setattr(icon_utils, "_active_family", None)
        icon_utils._gicon_cache.clear()
        GLib.MainContext.default().iteration(False)


def test_material_page_shows_key_options_and_the_rest_in_a_dialog(gui, monkeypatch):
    # Five Material rows crowded Appearance: style, line width (weight) and
    # fill stay on the page, grade and optical size open from "More Icon Options".
    from gi.repository import Adw

    from sshpilot import icon_utils
    from sshpilot import material_icon_theme as mit

    if not mit.available():
        pytest.skip("Material Symbols cannot be drawn here")
    applied = []
    monkeypatch.setattr(icon_utils, "set_material_options", applied.append)
    config = gui.window.config
    saved_theme = config.get_setting('icon-theme', 'default')
    saved_grade = config.get_setting('icon-theme-material.grade', None)
    dialog = None
    try:
        config.set_setting('icon-theme', 'material')
        gui.window.show_preferences('appearance')
        gui.pump(500)
        prefs = gui.window._preferences_window
        prefs._update_icon_option_rows()
        titles = [row.get_title() for row in prefs._material_rows if row.get_visible()]
        assert titles == ["Icon Style", "Icon Line Width", "Filled Icons", "More Icon Options"]
        # Lucide's line width row has the same title; only one shows at a time.
        assert not prefs.icon_stroke_row.get_visible()

        prefs.material_more_row.emit('activated')
        gui.pump(500)
        dialog = prefs.material_options_dialog
        assert dialog.get_mapped()
        rows = []
        stack = [dialog]
        while stack:
            widget = stack.pop()
            if isinstance(widget, Adw.PreferencesRow):
                rows.append(widget)
            child = widget.get_first_child()
            while child is not None:
                stack.append(child)
                child = child.get_next_sibling()
        by_title = {row.get_title(): row for row in rows}
        assert set(by_title) == {"Icon Grade", "Icon Optical Size"}

        grades = list(mit.GRADES)
        by_title["Icon Grade"].set_selected(grades.index(200))
        assert config.get_setting('icon-theme-material.grade') == 200
        assert applied and applied[-1].grade == 200
    finally:
        if dialog is not None and dialog.get_mapped():
            dialog.force_close()
        config.set_setting('icon-theme', saved_theme)
        config.set_setting('icon-theme-material.grade', saved_grade)


# --- The default icons as a theme (what makes a theme change live) ----------

def _cache_in(monkeypatch, tmp_path):
    from sshpilot import icon_utils

    monkeypatch.setattr(icon_utils.GLib, "get_user_cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(icon_utils, "_default_theme_names", frozenset())


def test_default_theme_holds_every_bundled_icon_but_the_window_controls(monkeypatch, tmp_path):
    from sshpilot import icon_utils

    _cache_in(monkeypatch, tmp_path)
    names = icon_utils.ensure_default_theme()
    theme = tmp_path / "sshpilot" / "icon-themes" / icon_utils.DEFAULT_THEME
    drawn = {p.stem for p in (theme / "scalable" / "actions").glob("*.svg")}
    assert drawn == names
    # The map (aliases too) and every action SVG in the bundle, by the name asked for.
    from gi.repository import Gio

    shipped = {c[:-4] for c in Gio.resources_enumerate_children(
        icon_utils._ACTIONS_RESOURCE_DIR, Gio.ResourceLookupFlags.NONE) if c.endswith(".svg")}
    assert (set(icon_utils._ICON_RESOURCE_MAP) | shipped) - names == {
        n for n in icon_utils._NOT_IN_DEFAULT_THEME
        if n in icon_utils._ICON_RESOURCE_MAP or n in shipped}
    assert "security-high-symbolic" in names  # an alias
    index = configparser.ConfigParser()
    index.read(theme / "index.theme", encoding="utf-8")
    assert index["Icon Theme"]["Inherits"] == "hicolor"
    # An alias is the picture it maps to.
    alias = (theme / "scalable/actions/security-high-symbolic.svg").read_bytes()
    assert alias == (REPO / "src/sshpilot/resources/icons/scalable/actions/"
                     "dialog-warning-symbolic.svg").read_bytes()


def test_default_theme_is_written_once_and_rewritten_when_stale(monkeypatch, tmp_path):
    from sshpilot import icon_utils

    _cache_in(monkeypatch, tmp_path)
    icon_utils.ensure_default_theme()
    theme = tmp_path / "sshpilot" / "icon-themes" / icon_utils.DEFAULT_THEME
    probe = theme / "scalable/actions/list-add-symbolic.svg"
    stamp = (theme / ".stamp").read_text()

    monkeypatch.setattr(icon_utils, "_default_theme_names", frozenset())
    probe.write_text("left alone while the stamp matches")
    icon_utils.ensure_default_theme()
    assert probe.read_text() == "left alone while the stamp matches"

    monkeypatch.setattr(icon_utils, "_default_theme_names", frozenset())
    (theme / ".stamp").write_text("an older build")
    icon_utils.ensure_default_theme()
    assert probe.read_text() != "left alone while the stamp matches"
    assert (theme / ".stamp").read_text() == stamp


def test_default_theme_failure_keeps_the_bundled_files(monkeypatch, tmp_path):
    from sshpilot import icon_utils

    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(icon_utils.GLib, "get_user_cache_dir", lambda: str(blocker))
    monkeypatch.setattr(icon_utils, "_default_theme_names", frozenset())
    assert icon_utils.ensure_default_theme() == frozenset()
    assert not icon_utils.icon_theme_changes_live()



def _images(widget):
    from gi.repository import Gtk

    stack = [widget]
    while stack:
        w = stack.pop()
        if isinstance(w, Gtk.Image):
            yield w
        child = w.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()


def test_changing_the_icon_theme_redraws_the_icons_on_screen(gui):
    # The default icons were bundled files handed to each widget, so a theme
    # change waited for a restart. Now every one resolves by name.
    from gi.repository import Gdk, Gio, Gtk

    from sshpilot import icon_utils
    from sshpilot import material_icon_theme as mit

    config = gui.window.config
    saved = config.get_setting('icon-theme', 'default')
    theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())

    def drawn_from(image):
        paintable = theme.lookup_by_gicon(image.get_gicon(), 16, 1, Gtk.TextDirection.NONE, 0)
        return paintable.get_file().get_path() or ""

    try:
        icon_utils.apply_icon_theme("default")
        gui.pump(300)
        assert icon_utils.icon_theme_changes_live()
        lucide = icon_utils.lucide_theme_name(icon_utils.DEFAULT_LUCIDE_STROKE)
        lucide_names = {p.stem for p in (icon_utils.icon_themes_dir() / lucide
                                         / "scalable/actions").glob("*.svg")}
        shown = [img for img in _images(gui.window)
                 if isinstance(img.get_gicon(), Gio.ThemedIcon)
                 and img.get_gicon().get_names()[0] in lucide_names]
        assert shown, "no themed icon on screen to watch"
        image = shown[0]
        assert "/sshpilot-default/" in drawn_from(image)

        icon_utils.apply_icon_theme("lucide")
        gui.pump(300)
        assert f"/{lucide}/" in drawn_from(image)

        if mit.available():
            icon_utils.apply_icon_theme("material", material=mit.MaterialOptions())
            for _ in range(100):  # drawn on a worker the first time
                gui.pump(100)
                if "/material-icon-themes/" in drawn_from(image):
                    break
            assert "/material-icon-themes/" in drawn_from(image)

        icon_utils.apply_icon_theme("default")
        gui.pump(300)
        assert "/sshpilot-default/" in drawn_from(image)
        # Names the theme does not draw (GTK's window controls) stay the desktop's.
        assert "window-close-symbolic" not in icon_utils._default_theme_names
    finally:
        config.set_setting('icon-theme', saved)
        icon_utils.apply_icon_theme(saved)
