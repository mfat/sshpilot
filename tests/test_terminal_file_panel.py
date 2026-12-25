"""Checks for the files panel below the terminal (set_file_panel/clear_file_panel).

Duck-typed like test_fm_tab_teardown.py: verifies teardown ordering and state
bookkeeping only — real paned geometry stays in manual QA on a GTK build.
"""

import sys
import types

import pytest


def _terminal_module():
    if 'cairo' not in sys.modules:
        sys.modules['cairo'] = types.SimpleNamespace()
    from sshpilot import terminal
    return terminal


def _fake_terminal(order):
    paned = types.SimpleNamespace(
        set_end_child=lambda c: order.append(('end_child', c)),
        set_start_child=lambda c: order.append(('start_child', c)),
    )
    fake = types.SimpleNamespace(
        _file_panel=object(),
        _file_panel_paned=paned,
        _file_panel_teardown=lambda: order.append('teardown'),
        container_box=object(),
        remove=lambda w: order.append(('remove', w)),
        append=lambda w: order.append(('append', w)),
    )
    return fake, paned


def test_clear_file_panel_runs_teardown_before_detach():
    tm = _terminal_module()
    order = []
    fake, paned = _fake_terminal(order)

    tm.TerminalWidget.clear_file_panel(fake)

    # Controller disposal must happen while the tree is intact (segfault guard),
    # then the paned is dismantled and the terminal-only layout restored.
    assert order[0] == 'teardown'
    assert ('remove', paned) in order
    assert order[-1] == ('append', fake.container_box)
    assert fake._file_panel is None
    assert fake._file_panel_paned is None
    assert fake._file_panel_teardown is None


def test_clear_file_panel_is_idempotent():
    tm = _terminal_module()
    order = []
    fake, _paned = _fake_terminal(order)

    tm.TerminalWidget.clear_file_panel(fake)
    order.clear()
    tm.TerminalWidget.clear_file_panel(fake)

    assert order == []


def test_has_file_panel_reflects_state():
    tm = _terminal_module()
    fake = types.SimpleNamespace(_file_panel=None)
    assert tm.TerminalWidget.has_file_panel(fake) is False
    fake._file_panel = object()
    assert tm.TerminalWidget.has_file_panel(fake) is True


@pytest.mark.parametrize("title, folder", [
    ("me@web: ~/my project", "~/my project"),
    ("me@web:/var/www", "/var/www"),
    ("SSH: me@web: /srv", "/srv"),
    ("me@web: ~", "~"),
    ("~/src", "~/src"),
    ("vim /etc/hosts", None),
    ("vim: /etc/hosts", None),
    ("tail -f /var/log/syslog", None),
    ("me@web: vim /etc/hosts", None),
    ("~bob", None),
    ("", None),
])
def test_only_a_prompt_title_names_the_folder(title, folder):
    terminal = _terminal_module().TerminalWidget
    assert terminal._parse_directory_from_title(None, title) == folder


class _LastSet:
    """Stands in for a dict keyed by a pane double, which is unhashable."""

    def __setitem__(self, _key, value):
        self.value = value


def test_a_pane_switched_to_another_server_returns_to_the_terminals():
    from sshpilot.file_manager_window import FileManagerWindow

    order = []
    pane = types.SimpleNamespace(emit=lambda *args: order.append(args))
    web, db = types.SimpleNamespace(id="web"), types.SimpleNamespace(id="db")
    window = types.SimpleNamespace(
        _connection=db, _right_pane=pane, _pending_paths=_LastSet(),
        mark_folder_from_terminal=lambda path: order.append(("mark", path)),
        _switch_remote_host=lambda connection: order.append(("switch", connection.id)),
    )
    FileManagerWindow.show_terminal_folder(window, "/srv", web)
    assert order == [("mark", "/srv"), ("switch", "web")]
    assert window._pending_paths.value == "/srv"

    order.clear()
    window._connection = web
    FileManagerWindow.show_terminal_folder(window, "/var", web)
    assert order == [("mark", "/var"), ("path-changed", "/var")]
