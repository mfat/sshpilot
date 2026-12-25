"""Leading window buttons sit in the window's corner, as in GNOME Files (#1478)."""

import pytest

from gi.repository import Gtk

from tests._gui_harness import requires_gui
from tests.waiting import pump_until

requires_gui()

pytestmark = pytest.mark.gui

LEFT = 'close,minimize,maximize:'
RIGHT = ':minimize,maximize,close'


@pytest.fixture
def buttons(gui):
    """Set the desktop's button layout, as GNOME Tweaks does, while running."""
    settings = Gtk.Settings.get_default()
    before = settings.get_property('gtk-decoration-layout')
    win = gui.window

    def choose(layout):
        settings.set_property('gtk-decoration-layout', layout)
        gui.pump(150)

    yield choose
    win.config.set_setting('ui.view_rail', 'with_sidebar')
    win._apply_sidebar_visible(True)
    choose(before)


def _shown_buttons(win):
    """{button name: bounds in the window} of every window button on screen."""
    found = {}
    pending = [win]
    while pending:
        widget = pending.pop()
        if not widget.get_mapped():
            continue
        if isinstance(widget, Gtk.WindowControls):
            child = widget.get_first_child()
            while child is not None:
                for name in ('close', 'minimize', 'maximize'):
                    if child.has_css_class(name):
                        assert name not in found, f'{name} is shown twice'
                        found[name] = child.compute_bounds(win)[1]
                child = child.get_next_sibling()
            continue
        child = widget.get_first_child()
        while child is not None:
            pending.append(child)
            child = child.get_next_sibling()
    return found


def _left(widget, win):
    return widget.compute_bounds(win)[1].get_x()


def _right_edge(found):
    return max(b.get_x() + b.get_width() for b in found.values())


def _in_corner(found):
    return (set(found) == {'close', 'minimize', 'maximize'}
            and 0 <= found['close'].get_x() < 20
            and found['close'].get_x() < found['minimize'].get_x()
            < found['maximize'].get_x())


def test_left_buttons_take_the_corner_and_widen_the_sidebar(gui, buttons):
    win = gui.window
    header = win.sidebar_header_bar
    buttons(RIGHT)
    narrow = header.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
    right = _shown_buttons(win)
    assert min(b.get_x() for b in right.values()) > win.get_width() - 150

    buttons(LEFT)
    pump_until(lambda: _in_corner(_shown_buttons(win)))
    found = _shown_buttons(win)
    assert _left(win._sidebar_add_button, win) >= _right_edge(found)
    assert header.measure(Gtk.Orientation.HORIZONTAL, -1)[0] > narrow
    # The rail's first button is below them, not under them.
    first = win._view_rail_buttons['connections']
    assert first.compute_bounds(win)[1].get_y() >= max(
        b.get_y() + b.get_height() for b in found.values())

    buttons(RIGHT)
    assert header.measure(Gtk.Orientation.HORIZONTAL, -1)[0] == narrow
    assert set(_shown_buttons(win)) == {'close', 'minimize', 'maximize'}


@pytest.mark.parametrize('rail', ['with_sidebar', 'always', 'never'])
@pytest.mark.parametrize('sidebar', [True, False])
def test_left_buttons_stay_in_the_corner(gui, buttons, rail, sidebar):
    win = gui.window
    win.config.set_setting('ui.view_rail', rail)
    win._apply_sidebar_visible(sidebar)
    buttons(LEFT)
    after = win._sidebar_add_button if sidebar else win.sidebar_toggle_button
    pump_until(lambda: _in_corner(_shown_buttons(win))
               and 0 <= _left(after, win) - _right_edge(_shown_buttons(win)) < 24)


def test_narrow_window_settles_with_left_buttons(gui, buttons):
    """The room kept in the sidebar must not dock and collapse it by turns."""
    win = gui.window
    buttons(LEFT)
    changes = []
    original = win.split_view._on_collapsed_changed
    win.split_view._on_collapsed_changed = (
        lambda collapsed: (changes.append(collapsed), original(collapsed)))
    size = win.get_default_size()
    try:
        for width in [*range(760, 480, -20), *range(480, 760, 20)]:
            win.set_default_size(width, 700)
            gui.pump(60)
            pump_until(lambda: _in_corner(_shown_buttons(win)))
        assert len(changes) <= 2, changes
    finally:
        win.split_view._on_collapsed_changed = original
        win.set_default_size(*size)
        gui.pump(150)
