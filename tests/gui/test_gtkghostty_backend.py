"""Real GTK: the gtkghostty backend over the real GtkGhostty.Terminal widget.

Skipped unless the widget's typelib is installed (GI_TYPELIB_PATH and the
library path pointing at a gtkghostty build).
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, _Gio, GLib = requires_gui()
from gi.repository import GObject  # noqa: E402
from tests.waiting import pump_for, pump_until

backend_module = pytest.importorskip(
    "sshpilot.terminal_backend_gtkghostty", reason="gtkghostty is not installed"
)
GtkGhosttyTerminalBackend = backend_module.GtkGhosttyTerminalBackend

pytestmark = pytest.mark.gui


class _Config:
    def __init__(self, profile):
        self.profile = profile

    def get_setting(self, key, default=None):
        return {"terminal.theme": "test"}.get(key, default)

    def get_terminal_profile(self, _name):
        return self.profile


def _backend(profile=None):
    config = _Config(profile) if profile is not None else None
    backend = GtkGhosttyTerminalBackend(SimpleNamespace(config=config))
    backend.initialize()
    backend.view.set_grid_size(40, 6)
    return backend


def test_daemon_output_in_and_input_and_replies_out():
    backend = _backend()
    sent = []
    handler = backend.connect_commit(lambda terminal, data, size: sent.append((terminal, data, size)))
    backend.feed(b"hello \x1b[1mworld\x1b[0m\r\n")
    assert backend.get_content().splitlines()[0] == "hello world"
    backend.feed_child_data(b"ls\r")
    backend.feed(b"\x1b[6n")  # the emulator's reply goes to the remote too
    assert [item[1] for item in sent] == [b"ls\r", b"\x1b[2;1R"]
    assert sent[0][0] is backend and sent[0][2] == 3
    backend.disconnect(handler)
    backend.feed_child_data(b"x")
    assert len(sent) == 2
    assert backend.get_size() == (6, 40)
    backend.destroy()


def test_title_size_and_contents_callbacks():
    backend = _backend()
    titles, sizes, changes = [], [], []
    backend.connect_title_changed(lambda terminal: titles.append(terminal.get_window_title()))
    backend.connect_content_changed(lambda _terminal: changes.append(True))
    backend.connect_size_changed(lambda _terminal, columns, rows: sizes.append((columns, rows)))
    backend.feed(b"\x1b]2;remote:~\x07")
    assert titles == ["remote:~"] and changes
    assert pump_until(lambda: (40, 6) in sizes)  # redelivered after connecting
    backend.view.set_grid_size(30, 5)
    assert sizes[-1] == (30, 5)
    backend.destroy()


def test_theme_reaches_programs_and_the_padding():
    backend = _backend({
        "foreground": "#102030",
        "background": "#f0f0f0",
        "palette": ["#000000"] * 16,
        "font": "Monospace 13",
    })
    backend.apply_theme()
    replies = []
    backend.connect_commit(lambda _t, data, _n: replies.append(data))
    backend.feed(b"\x1b]11;?\x1b\\")
    assert replies[0].startswith(b"\x1b]11;rgb:f0f0/f0f0/f0f0")
    assert backend.view.get_font_desc().get_size() == 13 * 1024
    backend.destroy()


def test_search_selects_hits_without_feeding_copy_on_select():
    backend = _backend()
    backend.feed(b"".join(b"line %d %s\r\n" % (n, b"needle" if n == 5 else b"hay") for n in range(60)))
    copyable = []
    backend.setup_link_handling(None, None, lambda *_a: copyable.append(backend.selection_change_is_copyable()))
    backend.search_set_query("NEEDLE")
    assert backend.search_find_previous()
    assert backend.get_has_selection() and backend.view.get_selected_text() == "needle"
    assert copyable and not any(copyable)  # search hits are not copied
    backend.search_set_query("ne+dle", regex=True)
    assert backend.search_find_next()
    backend.search_set_regex(None)
    assert not backend.search_find_next()
    backend.destroy()


def test_links_are_found_under_the_padded_grid():
    backend = _backend()
    window = Gtk.Window()
    window.set_default_size(500, 200)
    window.set_child(backend.widget)
    window.present()
    backend.feed(b"\x1b]8;;https://example.org/a\x1b\\link\x1b]8;;\x1b\\ then https://plain.example/b\r\n")
    assert pump_until(lambda: backend.view.get_width() > 0)
    # Scan row 0 in widget coordinates, which include the padding.
    found = {backend.hyperlink_at(x, 10) for x in range(0, 480, 3)}
    assert "https://example.org/a" in found and "https://plain.example/b" in found
    window.destroy()
    backend.destroy()


def _shell():
    if sys.platform == "win32":
        return [os.environ.get("ComSpec") or "cmd.exe", "/d", "/q", "/k"], b"echo typed-%OS%\r", "typed-Windows_NT"
    return ["/bin/sh"], b"echo typed-$((40+2))\n", "typed-42"


def test_local_shell_round_trip():
    backend = _backend()
    started, exited = [], []
    backend.connect_child_exited(lambda _terminal, status: exited.append(status))
    argv, line, expected = _shell()
    backend.spawn_async(
        argv=argv,
        env=dict(os.environ),
        cwd=os.path.expanduser("~"),
        callback=lambda _terminal, pid, error, _data: started.append((pid, error)),
    )
    assert pump_until(lambda: started)
    pid, error = started[0]
    assert error is None and pid > 0
    assert backend.get_child_pid() == pid and backend.local_shell_running()

    backend.feed_child_data(line)
    assert pump_until(lambda: expected in backend.get_content()), backend.get_content()

    backend.feed_child_data(b"exit\r" if sys.platform == "win32" else b"exit\n")
    assert pump_until(lambda: exited)
    assert not backend.local_shell_running()
    backend.destroy()


_NEEDS_0_3 = pytest.mark.skipif(
    not hasattr(backend_module.GtkGhostty.Terminal, "get_current_directory_uri"),
    reason="needs gtkghostty 0.3 (current directory, HTML copy)",
)


@_NEEDS_0_3
def test_the_shell_directory_reaches_termprops_like_vte():
    backend = _backend()
    events = []
    backend.connect_termprops_changed(lambda _terminal, event: events.append(event))
    backend.feed(b"\x1b]7;file://box/home/me/src\x1b\\")
    assert events == [{"cwd_uri": "file://box/home/me/src"}]
    backend.destroy()


@_NEEDS_0_3
def test_copy_offers_html_with_the_colours():
    backend = _backend()
    window = Gtk.Window()
    window.set_child(backend.widget)
    window.present()
    backend.feed(b"\x1b[32mgreen\x1b[0m text")
    backend.select_all()
    results = []
    backend.copy_clipboard(format="html", on_complete=results.append)
    assert results == [True]
    formats = backend.view.get_clipboard().get_formats()
    assert formats.contain_mime_type("text/html") and formats.contain_gtype(GObject.TYPE_STRING)
    window.destroy()
    backend.destroy()


def test_the_pointer_shows_a_hand_over_links():
    backend = _backend()
    window = Gtk.Window()
    window.set_default_size(600, 200)
    window.set_child(backend.widget)
    window.present()
    backend.feed(b"\x1b]8;;https://example.org/a\x1b\\link\x1b]8;;\x1b\\ text https://plain.example/b\r\n")
    assert pump_until(lambda: backend._cell_size[0] > 0)
    cw, ch = backend._cell_size

    def cursor_at(column):
        backend._on_pointer_motion(None, column * cw + 1, ch // 2)
        cursor = backend.view.get_cursor()
        return cursor.get_name() if cursor is not None else None

    assert cursor_at(1) == "pointer"          # OSC 8 link
    assert cursor_at(6) == "text"             # plain word
    assert cursor_at(12) == "pointer"         # plain-text URL
    backend._on_pointer_leave(None)
    assert backend.view.get_cursor().get_name() == "text"
    window.destroy()
    backend.destroy()


_HAS_UNDERLINE = pytest.mark.skipif(
    not hasattr(backend_module.GtkGhostty.Terminal, "set_hovered_link"),
    reason="needs gtkghostty 0.5 (link underline)",
)


def _underlines(view):
    """(x, y, width) of the one-pixel lines the widget draws."""
    import re

    pump_for(0.2)
    paintable = Gtk.WidgetPaintable.new(view)
    snapshot = Gtk.Snapshot()
    paintable.snapshot(snapshot, view.get_width(), view.get_height())
    text = snapshot.to_node().serialize().get_data().decode()
    return [tuple(float(v) for v in m) for m in re.findall(r"bounds: ([\d.]+) ([\d.]+) ([\d.]+) 1;", text)]


@_HAS_UNDERLINE
def test_the_link_under_the_pointer_is_underlined():
    """GH #1448: links looked like plain text; VTE underlines them."""
    backend = _backend()
    window = Gtk.Window()
    window.set_default_size(600, 200)
    window.set_child(backend.widget)
    window.present()
    # Wide characters first: the row text has fewer characters than columns.
    backend.feed("漢字 \x1b]8;;https://example.org/a\x1b\\link\x1b]8;;\x1b\\ https://plain.example/b x\r\n".encode())
    assert pump_until(lambda: backend._cell_size[0] > 0)
    cw, ch = backend._cell_size

    def solid():
        return sorted((x / cw, w / cw) for x, _y, w in _underlines(backend.view) if w > 3)

    assert solid() == []                          # the OSC 8 link is only dashed
    backend._on_pointer_motion(None, 17 * cw + 1, ch // 2)
    assert solid() == [(10.0, 23.0)]             # the whole plain URL, in columns
    backend._on_pointer_motion(None, 6 * cw + 1, ch // 2)
    assert solid() == [(5.0, 4.0)]               # the OSC 8 link turns solid
    backend._on_pointer_motion(None, 34 * cw + 1, ch // 2)
    assert solid() == []                          # plain word: none
    backend._on_pointer_motion(None, 17 * cw + 1, ch // 2)
    backend._on_pointer_leave(None)
    assert solid() == []
    window.destroy()
    backend.destroy()


@_HAS_UNDERLINE
def test_output_under_a_resting_pointer_updates_the_underline():
    backend = _backend()
    window = Gtk.Window()
    window.set_default_size(600, 200)
    window.set_child(backend.widget)
    window.present()
    backend.feed(b"plain words here\r\n")
    assert pump_until(lambda: backend._cell_size[0] > 0)
    cw, ch = backend._cell_size
    backend._on_pointer_motion(None, 3 * cw + 1, ch // 2)
    assert backend.view.get_cursor().get_name() == "text"
    backend.feed(b"\x1b[Hhttps://appeared.example/\x1b[K")  # a link now under the pointer
    assert pump_until(lambda: backend.view.get_cursor().get_name() == "pointer")
    assert any(w > 3 for _x, _y, w in _underlines(backend.view))
    window.destroy()
    backend.destroy()


def test_row_text_maps_to_grid_columns():
    starts = backend_module._cell_starts("漢a\u0301b")
    assert starts == [0, 2, 3, 3, 4]
    assert [backend_module._char_at_cell(starts, c) for c in range(5)] == [0, 0, 1, 3, 3]


_HAS_ENCODING = pytest.mark.skipif(
    not hasattr(backend_module.GtkGhostty.Terminal, "set_encoding"),
    reason="needs gtkghostty 0.3 (encodings, wheel speed)",
)


def test_windows_stays_on_utf8(monkeypatch):
    # ConPTY hands over UTF-8 whatever the remote sends.
    monkeypatch.setattr(backend_module, "daemon_output_is_rendered", lambda: True)
    backend = _backend()
    assert backend.get_supported_encodings() == ["UTF-8"]
    backend.configure({"encoding": "ISO-8859-1"})
    backend.feed("caf\u00e9".encode())
    assert backend.get_content().split() == ["caf\u00e9"]
    backend.destroy()


@pytest.mark.skipif(sys.platform == "win32", reason="ConPTY delivers UTF-8 only")
@_HAS_ENCODING
def test_legacy_encodings_round_trip_through_the_backend():
    backend = _backend()
    assert backend.supports_feature("encoding")
    offered = backend.get_supported_encodings()
    assert offered[0] == "UTF-8" and {"ISO-8859-1", "Shift_JIS", "GBK", "KOI8-R"} <= set(offered)
    assert "UTF-16" not in offered
    sent = []
    backend.connect_commit(lambda _t, data, _n: sent.append(data))

    backend.configure({"encoding": "Shift_JIS"})
    assert not backend.output_highlight_safe
    backend.feed("日本語 C:\\dir".encode("cp932"))
    assert backend.get_content().splitlines()[0] == "日本語 C:\\dir"
    backend.feed_child_data("ls 日本\\\r".encode())  # a snippet: UTF-8 from SSH Pilot
    assert sent[-1] == "ls 日本\\\r".encode("cp932")
    backend.feed_child_data(b"\x1b[M\xff!!")  # not text: unchanged
    assert sent[-1] == b"\x1b[M\xff!!"

    backend.set_encoding("ISO-8859-1")
    assert backend.output_highlight_safe
    backend.feed_child_data("café €".encode())
    assert sent[-1] == b"caf\xe9 ?"

    backend.set_encoding("UTF-8")
    assert backend.view.get_encoding() is None and backend.output_highlight_safe
    backend.feed_child_data("café".encode())
    assert sent[-1] == "café".encode()
    with pytest.raises(ValueError):
        backend.set_encoding("NOT-AN-ENCODING")
    backend.destroy()


@_HAS_ENCODING
def test_a_synchronized_redraw_is_shown_only_when_complete():
    backend = _backend()
    backend.feed(b"old\x1b[?2026h\x1b[2J\x1b[Hhalf")
    assert backend.get_content().split() == ["old"]
    backend.feed(b" whole\x1b[?2026l")
    assert backend.get_content().split() == ["half", "whole"]
    backend.destroy()


def test_an_unfinished_redraw_is_shown_after_a_moment():
    backend = _backend()
    backend.feed(b"\x1b[?2026hstuck")
    assert "stuck" not in backend.get_content()
    assert pump_until(lambda: "stuck" in backend.get_content())
    backend.destroy()


def test_scrollback_lines_apply_to_an_open_terminal():
    backend = _backend()
    backend.set_scrollback_lines(100000)
    backend.feed(b"".join(b"line %d\r\n" % n for n in range(3000)))
    assert "line 0\n" in backend.get_content()
    backend.set_scrollback_lines(0)
    assert "line 0\n" not in backend.get_content()
    backend.destroy()


def test_wheel_speed_reaches_the_widget():
    backend = _backend()
    backend.configure({"wheel_scroll_lines": 7})
    assert backend.view.get_wheel_scroll_lines() == 7
    backend.set_wheel_scroll_lines(1)
    assert backend.view.get_wheel_scroll_lines() == 1
    backend.destroy()


def test_preferences_offer_the_legacy_encodings_for_gtkghostty():
    from sshpilot.preferences import PreferencesWindow
    from sshpilot.terminal_encodings import LEGACY_ENCODINGS

    fake = SimpleNamespace(config=SimpleNamespace(get_setting=lambda _k, _d=None: "gtkghostty"))
    fake._is_pyxterm_backend = lambda: PreferencesWindow._is_pyxterm_backend(fake)
    fake._is_gtkghostty_backend = lambda: PreferencesWindow._is_gtkghostty_backend(fake)
    codes = [code for code, _label in PreferencesWindow._collect_supported_encodings(fake)]
    assert codes == ["UTF-8"] + [code for code, _label in LEGACY_ENCODINGS]


@pytest.mark.parametrize("backend_id", ["gtkghostty", "pyxterm"])
def test_refreshing_the_encoding_list_keeps_the_saved_encoding(backend_id):
    """Swapping the row's model selects UTF-8; that must not be saved."""
    from unittest import mock

    from sshpilot.preferences import PreferencesWindow

    settings = {"terminal.backend": backend_id, "terminal.encoding": "ISO-8859-1"}
    prefs = PreferencesWindow.__new__(PreferencesWindow)
    prefs.config = mock.Mock()
    prefs.config.get_setting.side_effect = lambda key, default=None: settings.get(key, default)
    prefs.config.set_setting.side_effect = settings.__setitem__
    prefs._encoding_selection_sync = False
    prefs._updating_encoding_config = False
    prefs._encoding_codes = []
    group = Adw.PreferencesGroup()
    PreferencesWindow._initialize_encoding_selector(prefs, group)
    PreferencesWindow._update_encoding_row_visibility(prefs)
    assert settings["terminal.encoding"] == "ISO-8859-1"
    assert prefs._encoding_codes[prefs.encoding_row.get_selected()] == "ISO-8859-1"


def test_osc52_is_left_to_ssh_pilots_policy():
    """The widget must not write the clipboard itself (GH #1297 policy)."""
    import base64

    backend = _backend()
    window = Gtk.Window()
    window.set_child(backend.widget)
    window.present()
    clipboard = backend.view.get_clipboard()
    clipboard.set("before")
    backend.feed(b"\x1b]52;c;" + base64.b64encode(b"FROM-REMOTE") + b"\x07")
    got = []
    clipboard.read_text_async(None, lambda c, r: got.append(c.read_text_finish(r)))
    assert pump_until(lambda: got)
    assert got == ["before"]
    window.destroy()
    backend.destroy()


@pytest.mark.skipif(
    not hasattr(backend_module.GtkGhostty.Terminal, "set_option_as_alt"),
    reason="needs gtkghostty 0.4 (option-as-alt)",
)
def test_the_option_key_setting_reaches_the_widget():
    backend = _backend()
    Option = backend_module.GtkGhostty.OptionAsAlt
    backend.set_macos_option_key_passthrough(True)
    assert backend.view.get_option_as_alt() == Option.NEVER  # characters
    backend.set_macos_option_key_passthrough(False)
    assert backend.view.get_option_as_alt() == Option.ALWAYS  # ESC + key
    backend.destroy()
