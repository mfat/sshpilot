"""The shortcut list in Settings can be searched by name or by keys.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_shortcut_search.py
"""

from __future__ import annotations

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def test_search_in_the_settings_window(gui):
    from sshpilot.preferences import PreferencesWindow

    settings = PreferencesWindow(gui.window, gui.window.config)
    try:
        settings.present()
        assert settings.select_page("shortcuts")
        gui.pump(800)
        page = settings.shortcuts_editor_page
        entry = page._search_entry
        assert entry.get_root() is settings, "the field is on the page"

        # The pass-through notice leaves no gap until there is one to show.
        notice = page.get_pass_through_notice_widget()
        group = notice.get_ancestor(Adw.PreferencesGroup)
        assert not group.get_visible()
        page.set_pass_through_enabled(True)
        assert group.get_visible() and notice.get_revealed()
        page.set_pass_through_enabled(False)
        assert not group.get_visible()

        def shown():
            return {n for n, data in page._rows.items() if data["row"].get_visible()}

        everything = shown()
        assert everything == set(page._action_names)
        assert set().union(*(names for _g, names in page._group_rows)) == everything

        def search(text):
            entry.set_text(text)
            gui.pump(500)  # the field reports changes with a delay
            return shown()

        assert search("snippets") == {"toggle-command-blocks"}
        assert [g.get_title() for g, _n in page._group_rows if g.get_visible()] == ["Terminal"]
        assert search("ctrl+shift+p") == {"toggle-command-blocks"}
        assert not search("nothing like this")
        assert page._no_results.get_visible()
        entry.emit("stop-search")  # Escape
        gui.pump(500)
        assert shown() == everything and not page._no_results.get_visible()
    finally:
        settings.destroy()
        gui.pump(200)


def test_names_and_key_combinations():
    from sshpilot.shortcut_editor import shortcut_matches

    def found(query, accel="<primary><shift>p", title="Command Snippets"):
        return shortcut_matches(query, title, [accel] if accel else [], "Shift+Ctrl+P")

    assert found("") and found("snip") and found("snippets command")
    assert found("ctrl+shift+p") and found("Shift + Ctrl") and found("ctrl+")
    assert not found("ctrl+shift+b") and not found("alt+p") and not found("broadcast")
    assert found("ctrl+page up", "<primary>Page_Up") and found("ctrl+pa", "<primary>Page_Up")
    assert not found("ctrl+p", "<primary>Page_Up") and not found("ctrl+p", None)
    assert found("cmd+shift+p", "<Meta><Shift>p")
