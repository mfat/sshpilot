"""Interface Icon Size: icons follow the setting live, fixed sizes keep theirs.

Opt-in only: scripts/run-gui-tests.sh tests/test_gui_ui_icon_size.py
"""

import pytest

from tests._gui_harness import requires_gui  # the `gui` fixture comes from conftest

requires_gui()

pytestmark = pytest.mark.gui


def _rail_image(window):
    from gi.repository import Gtk

    stack = [window]
    while stack:
        widget = stack.pop()
        if widget.has_css_class("view-rail"):
            child = widget
            inner = [child]
            while inner:
                w = inner.pop()
                if isinstance(w, Gtk.Image) and w.get_mapped():
                    return w
                c = w.get_first_child()
                while c is not None:
                    inner.append(c)
                    c = c.get_next_sibling()
        c = widget.get_first_child()
        while c is not None:
            stack.append(c)
            c = c.get_next_sibling()
    return None


def _window_control_images(window):
    from gi.repository import Gtk

    found, stack = [], [window]
    while stack:
        widget = stack.pop()
        if isinstance(widget, Gtk.WindowControls):
            inner = [widget]
            while inner:
                w = inner.pop()
                if isinstance(w, Gtk.Image) and w.get_mapped():
                    found.append(w)
                c = w.get_first_child()
                while c is not None:
                    inner.append(c)
                    c = c.get_next_sibling()
            continue
        c = widget.get_first_child()
        while c is not None:
            stack.append(c)
            c = c.get_next_sibling()
    return found


def test_icons_follow_the_size_live(gui):
    from gi.repository import Gtk

    from sshpilot import ui_icon_size

    win = Gtk.Window(default_width=300, default_height=200)
    box = Gtk.Box(spacing=6)
    button = Gtk.Button(icon_name="list-add-symbolic")
    large = Gtk.Image(icon_name="folder-symbolic", icon_size=Gtk.IconSize.LARGE)
    fixed = Gtk.Image(icon_name="folder-symbolic", pixel_size=48)
    check = Gtk.CheckButton()
    for widget in (button, large, fixed, check):
        widget.set_valign(Gtk.Align.START)
        box.append(widget)
    win.set_child(box)
    win.present()
    image = button.get_child()
    try:
        ui_icon_size.apply(16)  # a fresh install's Lucide starts at 20
        gui.pump(300)
        assert image.get_height() == 16
        controls = _window_control_images(gui.window)
        assert controls, "no window controls found"
        before = [c.measure(Gtk.Orientation.VERTICAL, -1)[0] for c in controls]

        ui_icon_size.apply(20)
        gui.pump(300)
        assert image.get_height() == 20
        rail = _rail_image(gui.window)
        assert rail is not None, "no icon on the rail"
        # It fills its button: compare the size it asks for.
        assert rail.measure(Gtk.Orientation.VERTICAL, -1)[0] == 24
        # The window's own minimize/maximize/close buttons keep theirs (the
        # theme pads their icons, so compare with how they were).
        assert [c.measure(Gtk.Orientation.VERTICAL, -1)[0] for c in controls] == before
        # Sizes of their own are kept.
        assert large.get_height() == 32
        assert fixed.get_height() == 48
        assert check.get_first_child().get_height() == 14

        # A size that is not offered falls back to the theme's own.
        assert ui_icon_size.apply(99) == 16
        gui.pump(300)
        assert image.get_height() == 16
    finally:
        ui_icon_size.apply(16)
        win.destroy()


def test_each_icon_theme_keeps_its_own_size(gui):
    # Lucide is 20px until a size is chosen for it; a size chosen with
    # another theme stays with that theme.
    from gi.repository import Gtk

    from sshpilot import icon_utils, ui_icon_size

    config = gui.window.config
    saved_theme = config.get_setting('icon-theme', 'default')
    saved_ui = dict(config.config_data.get('ui', {}))
    win = Gtk.Window(default_width=200, default_height=100)
    button = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.START)
    win.set_child(button)
    win.present()
    image = button.get_child()

    def clear_sizes():
        ui = config.config_data.setdefault('ui', {})
        ui.pop('icon-size', None)
        ui.pop('icon-sizes', None)

    try:
        clear_sizes()
        gui.window.show_preferences('appearance')
        gui.pump(500)
        prefs = gui.window._preferences_window
        sizes = list(ui_icon_size.SIZES)
        themes = prefs._icon_theme_values

        def pick_theme(name):
            if config.get_setting('icon-theme', 'default') == name:
                other = next(t for t in themes if t != name)
                prefs.icon_theme_row.set_selected(themes.index(other))
                gui.pump(100)
            prefs.icon_theme_row.set_selected(themes.index(name))
            gui.pump(300)

        def shown():
            # The icon is laid out again on a later frame: wait for it to
            # match the row (bounded), rather than for a fixed time.
            selected = sizes[prefs.ui_icon_size_row.get_selected()]
            for _ in range(60):
                if image.get_height() == selected:
                    break
                gui.pump(50)
            return selected, image.get_height()

        pick_theme('default')
        assert shown() == (16, 16)
        pick_theme('lucide')
        assert shown() == (20, 20)
        pick_theme('default')
        assert shown() == (16, 16)

        # Another size with Default, then back to Lucide: Lucide keeps 20.
        prefs.ui_icon_size_row.set_selected(sizes.index(24))
        gui.pump(300)
        assert shown() == (24, 24)
        pick_theme('lucide')
        assert shown() == (20, 20)
        # Its own size, then back to Default: Default keeps 24.
        prefs.ui_icon_size_row.set_selected(sizes.index(18))
        gui.pump(300)
        pick_theme('default')
        assert shown() == (24, 24)
        pick_theme('lucide')
        assert shown() == (18, 18)
        assert config.get_setting('ui.icon-sizes.default') == 24
        assert config.get_setting('ui.icon-sizes.lucide') == 18
    finally:
        win.destroy()
        config.config_data['ui'] = saved_ui
        config.set_setting('icon-theme', saved_theme)
        icon_utils.apply_icon_theme(saved_theme)
        ui_icon_size.apply(ui_icon_size.effective_size(config.get_setting))
