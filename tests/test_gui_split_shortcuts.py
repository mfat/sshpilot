"""GUI tests for split-view shortcuts (issue #1011 + safe-defaults change).

The split-view shortcuts are registered in the shortcut registry (so the editor
lists them and they respect config overrides) but are NOT applied as global
accelerators — the SplitViewTab CAPTURE handler triggers them. They are now
**disabled by default** (empty default) because their original Ctrl+Alt/Ctrl+Shift
combos clashed with CLI tools / keyboard layouts; they remain listed and
assignable.

Opt-in only: scripts/run-gui-tests.sh tests/test_gui_split_shortcuts.py
"""

import os
import shutil
import subprocess
import time

import pytest

from tests._gui_harness import requires_gui  # the `gui` fixture comes from conftest

requires_gui()

pytestmark = pytest.mark.gui


SPLIT_NAMES = [
    'split-focus-next', 'split-focus-prev',
    'split-focus-left', 'split-focus-down', 'split-focus-up', 'split-focus-right',
    'split-resize-left', 'split-resize-down', 'split-resize-up', 'split-resize-right',
    'split-layout-horizontal', 'split-layout-vertical', 'split-add-pane',
]


def test_split_actions_registered_but_disabled(gui):
    app = gui.app
    defaults = app.get_registered_shortcut_defaults()
    order = app.get_registered_action_order()
    for name in SPLIT_NAMES:
        assert name in order, f'{name} missing from action order'
        # Disabled by default == empty list (NOT None — None would hide it).
        assert defaults.get(name) == []
        assert app.get_effective_shortcuts(name) == []


def test_split_actions_not_claimed_globally(gui):
    """Custom shortcuts must never become global accelerators (would block the
    same keys from reaching a normal terminal outside a split view)."""
    app = gui.app
    for name in SPLIT_NAMES:
        assert app.get_accels_for_action(f'win.{name}') == []
        assert app.get_accels_for_action(f'app.{name}') == []


def test_override_applies_and_resets_without_claiming(gui):
    app = gui.app
    name = 'split-focus-left'
    try:
        app.config.set_shortcut_override(name, ['<Control><Alt>Left'])
        app.apply_shortcut_overrides()
        assert app.get_effective_shortcuts(name) == ['<Control><Alt>Left']
        # still not claimed as a global accelerator after re-apply
        assert app.get_accels_for_action(f'win.{name}') == []
    finally:
        app.config.set_shortcut_override(name, None)
        app.apply_shortcut_overrides()
    # Resets to the (disabled) default, not the old hardcoded accelerator.
    assert app.get_effective_shortcuts(name) == []


def test_shortcuts_viewer_omits_disabled_split(gui):
    """The Help → Keyboard Shortcuts viewer builds and omits disabled actions."""
    win = gui.window
    viewer = win._build_shortcuts_window()
    assert viewer is not None
    gui.pump(150)
    current = win._get_safe_current_shortcuts()
    # Disabled split shortcuts resolve to [] and are not shown.
    assert current.get('split-focus-left') == []

    def group_titles(widget):
        from gi.repository import Gtk

        found = [widget.get_property('title')] if isinstance(widget, Gtk.ShortcutsGroup) else []
        child = widget.get_first_child()
        while child is not None:
            found += group_titles(child)
            child = child.get_next_sibling()
        return found

    # No heading over an empty group; it comes with the first shortcut.
    assert sorted(group_titles(viewer)) == [
        'Connection Management', 'General', 'Tab Management', 'Terminal']
    viewer.destroy()
    try:
        gui.app.config.set_shortcut_override('split-add-pane', ['<Control><Alt>n'])
        viewer = win._build_shortcuts_window()
        assert 'Split View' in group_titles(viewer)
        viewer.destroy()
    finally:
        gui.app.config.set_shortcut_override('split-add-pane', None)


def test_editor_lists_disabled_split_as_assignable(gui):
    from sshpilot.shortcut_editor import ShortcutsPreferencesPage

    page = ShortcutsPreferencesPage(
        parent_widget=gui.window, app=gui.app, config=gui.app.config
    )
    for name in SPLIT_NAMES:
        # Disabled ([] default) actions are still listed and assignable.
        assert name in page._action_names, f'{name} not collected by editor'
        row_data = page._rows.get(name)
        assert row_data is not None, f'no editable row for {name}'
        assert row_data.get('assign_button') is not None
        assert row_data.get('switch') is not None


def test_split_action_not_triggered_during_terminal_pass_through(gui):
    """Issue found while reviewing #1170: SplitViewTab._on_key_pressed is a
    CAPTURE-phase handler that matched live key events against the
    user-assigned split shortcut regardless of Terminal Shortcut Pass-through
    ("Disable all keyboard shortcuts, pass all key events directly to
    terminal"). Once a user assigned a combo, pass-through could not free it
    for the terminal. Verify the CAPTURE handler now refuses to consume (or
    fire) the action while accelerators are globally suspended."""
    from gi.repository import Gdk
    from sshpilot.split_view import SplitViewTab

    app = gui.app
    name = 'split-focus-left'
    svt = SplitViewTab(gui.window)
    called = {'n': 0}
    svt._split_actions[name] = lambda: called.__setitem__('n', called['n'] + 1)

    class _FocusStub:
        def get_focus(self_inner):
            return svt

    svt.get_root = lambda: _FocusStub()

    try:
        app.config.set_shortcut_override(name, ['<Control><Alt>Left'])
        app.apply_shortcut_overrides()

        app._accelerators_enabled = False
        app._update_accelerators_enabled_flag()
        try:
            consumed = svt._on_key_pressed(
                None, 0, 0,
                Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK,
            )
        finally:
            app._accelerators_enabled = True
            app._update_accelerators_enabled_flag()

        assert consumed is False, 'pass-through must not be consumed by split-view CAPTURE handler'
        assert called['n'] == 0, 'split action must not fire while pass-through is active'
    finally:
        app.config.set_shortcut_override(name, None)
        app.apply_shortcut_overrides()


def test_header_buttons_show_the_shortcut_in_force(gui):
    """The tooltip follows a rebind and drops a removed shortcut."""
    from gi.repository import Gtk

    app, win = gui.app, gui.window
    broadcast, snippets = win._broadcast_toggle_btn, win._cmd_blocks_toggle_btn

    def label(accel):
        _ok, keyval, mods = Gtk.accelerator_parse(accel)
        return Gtk.accelerator_get_label(keyval, mods)

    [default] = app.get_effective_shortcuts('broadcast-command')
    assert broadcast.get_tooltip_text() == f"Broadcast Command ({label(default)})"
    [default] = app.get_effective_shortcuts('toggle-command-blocks')
    assert snippets.get_tooltip_text() == f"Command Snippets ({label(default)})"
    try:
        app.config.set_shortcut_override('broadcast-command', ['<Control><Alt>b'])
        app.config.set_shortcut_override('toggle-command-blocks', ['<Control><Alt>k'])
        app.apply_shortcut_overrides()
        gui.pump(100)
        assert broadcast.get_tooltip_text() == f"Broadcast Command ({label('<Control><Alt>b')})"
        assert snippets.get_tooltip_text() == f"Command Snippets ({label('<Control><Alt>k')})"
        app.config.set_shortcut_override('broadcast-command', [])
        app.apply_shortcut_overrides()
        gui.pump(100)
        assert broadcast.get_tooltip_text() == "Broadcast Command"
    finally:
        app.config.set_shortcut_override('broadcast-command', None)
        app.config.set_shortcut_override('toggle-command-blocks', None)
        app.apply_shortcut_overrides()


def _wait_for(gui, condition, what):
    """Wait for the outcome, not a fixed time: a frame can take seconds."""
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline, f'timed out: {what}'
        gui.pump(50)


def _terminal_split(gui):
    """The selected terminal tab as a split of three, focus in its terminal."""
    win = gui.window
    page = win.tab_view.get_selected_page()
    win._convert_terminal_tab_to_split(page, page.get_child(), 'horizontal')
    gui.pump(300)
    svt = win.tab_view.get_selected_page().get_child()
    svt.add_pane(reveal=False)
    assert len(svt._panes) == 3
    _wait_for(gui, lambda: svt._panes[0].get_terminal_count() == 1, 'terminal moved in')

    def focused():
        svt._focus_pane(svt._panes[0])
        gui.pump(300)
        return svt._get_focused_pane() is svt._panes[0]

    _wait_for(gui, focused, 'terminal focused')
    return svt


def _press(key):
    subprocess.run(["xdotool", "key", key], check=True)


def _press_to_pane(gui, svt, key, index):
    _press(key)
    _wait_for(gui, lambda: svt._get_focused_pane() is svt._panes[index],
              f'{key} to pane {index}')


def _split_tab(gui, panes):
    from sshpilot.split_view import SplitViewTab

    win = gui.window
    win.on_new_split_view_tab(None)
    gui.pump(200)
    svt = win.tab_view.get_selected_page().get_child()
    assert isinstance(svt, SplitViewTab)
    while len(svt._panes) < panes:
        svt.add_pane(reveal=False)
    gui.pump(500)
    return svt


def _close_split_tab(gui, svt):
    gui.window.tab_view.close_page(gui.window.tab_view.get_page(svt))
    gui.pump(200)


def test_cycling_visits_every_pane_and_wraps(gui):
    """Real focus moves through the panes in order, empty ones included."""
    svt = _split_tab(gui, 3)
    try:
        svt._focus_pane(svt._panes[0])
        gui.pump(100)
        seen = []
        for action in ['split-focus-next'] * 3 + ['split-focus-prev'] * 3:
            svt._split_actions[action]()
            gui.pump(100)
            seen.append(svt._panes.index(svt._get_focused_pane()))
        assert seen == [1, 2, 0, 2, 1, 0]
    finally:
        _close_split_tab(gui, svt)


@pytest.mark.skipif(shutil.which("xdotool") is None, reason="needs xdotool")
@pytest.mark.skipif(os.environ.get("GDK_BACKEND") == "wayland", reason="needs X input")
def test_function_key_cycles_from_a_live_terminal(gui):
    """The editor accepts F6 alone, so the split view must act on it.

    Real key presses, starting in a terminal, which would otherwise take them.
    """
    from gi.repository import GdkX11  # noqa: F401  (get_xid)

    app, win = gui.app, gui.window
    app.on_local_terminal(None, None)
    gui.pump(1000)
    svt = _terminal_split(gui)
    xid = str(win.get_surface().get_xid())

    # The key code: by name, xdotool finds F6 on a level that needs Alt.
    f6 = "72"

    try:
        app.config.set_shortcut_override('split-focus-next', ['F6'])
        app.config.set_shortcut_override('split-focus-prev', ['<Shift>F6'])
        app.apply_shortcut_overrides()
        subprocess.run(["xdotool", "windowfocus", xid], check=True)
        _wait_for(gui, win.is_active, 'window active')
        _press("a")
        gui.pump(300)
        assert svt._get_focused_pane() is svt._panes[0]
        for key, index in [(f6, 1), (f6, 2), (f6, 0),
                           (f"shift+{f6}", 2), (f"shift+{f6}", 1)]:
            _press_to_pane(gui, svt, key, index)
    finally:
        app.config.set_shortcut_override('split-focus-next', None)
        app.config.set_shortcut_override('split-focus-prev', None)
        app.apply_shortcut_overrides()
        for terminal in svt.get_all_terminals():
            terminal.disconnect()
        _close_split_tab(gui, svt)


@pytest.mark.skipif(shutil.which("xdotool") is None, reason="needs xdotool")
@pytest.mark.skipif(os.environ.get("GDK_BACKEND") == "wayland", reason="needs X input")
def test_ctrl_tab_can_be_recorded_and_used(gui):
    """GTK calls Tab combinations invalid, but they work for tabs and panes."""
    from gi.repository import GdkX11  # noqa: F401  (get_xid)
    from sshpilot.shortcut_editor import _ShortcutCaptureDialog

    app, win = gui.app, gui.window

    def focus(window):
        xid = str(window.get_surface().get_xid())
        subprocess.run(["xdotool", "windowfocus", xid], check=True)
        _wait_for(gui, window.is_active, 'window active')

    def record(key, accepted=True):
        got = []
        dialog = _ShortcutCaptureDialog(win, got.append)
        dialog.present()
        gui.pump(400)
        focus(dialog)
        _press(key)
        if accepted:
            _wait_for(gui, lambda: got, f'{key} recorded')
        else:
            gui.pump(500)
            dialog.close()
        gui.pump(200)
        return got

    def assign(forward, back, *names):
        app.config.set_shortcut_override(names[0], forward)
        app.config.set_shortcut_override(names[1], back)
        app.apply_shortcut_overrides()
        gui.pump(100)

    tabs, panes = ('tab-next', 'tab-prev'), ('split-focus-next', 'split-focus-prev')
    svt = None
    try:
        assert record("Tab", accepted=False) == []
        assert record("shift+Tab", accepted=False) == []
        forward, back = record("ctrl+Tab"), record("ctrl+shift+Tab")
        assert forward == ['<Control>Tab']
        assert back == ['<Shift><Control>Tab']

        app.config.set_shortcut_override('tab-overview', [])  # has Ctrl+Shift+Tab
        assign(forward, back, *tabs)
        app.on_local_terminal(None, None)
        gui.pump(800)
        app.on_local_terminal(None, None)
        gui.pump(800)
        focus(win)
        view = win.tab_view
        count = view.get_n_pages()
        start = view.get_page_position(view.get_selected_page())
        assert count >= 2
        for key, step in (("ctrl+Tab", 1), ("ctrl+Tab", 2), ("ctrl+shift+Tab", 1)):
            target = view.get_nth_page((start + step) % count)
            _press(key)
            _wait_for(gui, lambda: view.get_selected_page() is target, f'{key} to tab')

        assign(None, None, *tabs)
        assign(forward, back, *panes)
        svt = _terminal_split(gui)
        for key, index in [("ctrl+Tab", 1), ("ctrl+Tab", 2), ("ctrl+Tab", 0),
                           ("ctrl+shift+Tab", 2), ("ctrl+shift+Tab", 1)]:
            _press_to_pane(gui, svt, key, index)
    finally:
        for name in (*tabs, *panes, 'tab-overview'):
            app.config.set_shortcut_override(name, None)
        app.apply_shortcut_overrides()
        if svt is not None:
            for terminal in svt.get_all_terminals():
                terminal.disconnect()
            _close_split_tab(gui, svt)
