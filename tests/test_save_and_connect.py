"""Save and Connect in the connection editor, and selecting the saved row.

The dialog only records the user's choice and reports a finished save; the
window then selects the saved connection and, after Save and Connect, opens
it (or reconnects an open one without the reconnect prompt).
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sshpilot.connection_dialog import ConnectionDialog
from sshpilot.rdp_tab import RdpTab
from sshpilot.terminal_manager import TerminalManager
from sshpilot.window import MainWindow


# -- dialog -----------------------------------------------------------------

def _dialog(enabled=True):
    calls = []
    dialog = SimpleNamespace(
        connect_after_save=None,
        _save_connect_action=SimpleNamespace(get_enabled=lambda: enabled),
        on_save_clicked=lambda: calls.append(dialog.connect_after_save),
        _secret_save_in_progress=False,
        _active_save_request=None,
    )
    dialog._save_in_progress = lambda: ConnectionDialog._save_in_progress(dialog)
    return dialog, calls


def test_save_and_connect_saves_with_the_flag_set():
    dialog, calls = _dialog()
    ConnectionDialog.save_and_connect(dialog)
    assert calls == [True]


def test_plain_save_clears_an_earlier_save_and_connect():
    dialog, calls = _dialog()
    ConnectionDialog.save_and_connect(dialog)
    ConnectionDialog._on_save_button_clicked(dialog)
    assert calls == [True, False]


def test_save_and_connect_does_nothing_while_save_is_disabled():
    dialog, calls = _dialog(enabled=False)
    ConnectionDialog.save_and_connect(dialog)
    assert calls == []


@pytest.mark.parametrize("busy", [
    {"_secret_save_in_progress": True},  # SSH
    {"_active_save_request": object()},  # other protocols
])
def test_saving_again_during_a_save_keeps_its_choice(busy):
    for first, second in (
        (ConnectionDialog.save_and_connect, ConnectionDialog._on_save_button_clicked),
        (ConnectionDialog._on_save_button_clicked, ConnectionDialog.save_and_connect),
    ):
        dialog, calls = _dialog()
        first(dialog)
        chosen = dialog.connect_after_save
        vars(dialog).update(busy)
        second(dialog)
        assert dialog.connect_after_save is chosen
        assert calls == [chosen]


def test_finished_save_is_reported_before_the_dialog_closes():
    events = []
    dialog = SimpleNamespace(
        emit=lambda name: events.append(name),
        close=lambda: events.append("close"),
    )
    ConnectionDialog._close_after_save(dialog)
    assert events == ["save-finished", "close"]


# -- window -----------------------------------------------------------------

class _Window:
    _on_connection_dialog_save_finished = (
        MainWindow._on_connection_dialog_save_finished
    )
    _saved_connection_for_id = MainWindow._saved_connection_for_id
    _after_connection_dialog_save = MainWindow._after_connection_dialog_save
    _open_terminal_for_saved = MainWindow._open_terminal_for_saved
    _rekey_terminal = MainWindow._rekey_terminal
    rekey_rdp_tab = MainWindow.rekey_rdp_tab
    _offer_reconnect_after_edit_save = MainWindow._offer_reconnect_after_edit_save

    def __init__(self, store=(), rows=(), active=None):
        self._is_quitting = False
        self.events = []
        self.active_terminals = dict(active or {})
        self.connection_to_terminals = {
            key: [terminal] for key, terminal in self.active_terminals.items()
        }
        self.terminal_to_connection = {
            terminal: key for key, terminal in self.active_terminals.items()
        }
        self.connection_rows = {row: object() for row in rows}
        self.connection_manager = SimpleNamespace(
            get_connection_by_id=lambda cid: next(
                (c for c in store if c.id == cid), None
            )
        )
        self.terminal_manager = SimpleNamespace(
            reconnect_now=lambda c: self.events.append(("reconnect", c)),
            prompt_reconnect=lambda c: self.events.append(("prompt", c)),
            reopen_rdp=lambda c: self.events.append(("reopen rdp", c)),
            on_terminal_title_changed=lambda *_a: None,
        )

    def _select_opened_connection(self, connection, *, focus=False):
        self.events.append(("select", connection, focus))
        return True

    def _cycle_connection_tabs_or_open(self, connection):
        self.events.append(("open", connection))


class _Conn:
    """Hashable by identity, like the window's row and terminal keys."""

    def __init__(self, cid, nickname=None):
        self.id = cid
        self.nickname = nickname or cid


def _conn(cid, nickname=None):
    return _Conn(cid, nickname)


def _run_idle(monkeypatch):
    queued = []
    import sshpilot.window as window_module
    monkeypatch.setattr(
        window_module.GLib, "idle_add",
        lambda fn, *args: queued.append((fn, args)), raising=False,
    )
    return queued


def _finish(window, dialog, monkeypatch):
    queued = _run_idle(monkeypatch)
    window._on_connection_dialog_save_finished(dialog)
    for fn, args in queued:
        fn(*args)


def test_plain_save_selects_and_focuses_the_saved_row(monkeypatch):
    web = _conn("web")
    window = _Window(store=[web], rows=[web])
    dialog = SimpleNamespace(_saved_connection_id="web", connect_after_save=False)
    _finish(window, dialog, monkeypatch)
    assert window.events == [("select", web, True)]


def test_save_and_connect_opens_a_new_connection(monkeypatch):
    web = _conn("web")
    window = _Window(store=[web], rows=[web])
    dialog = SimpleNamespace(_saved_connection_id="web", connect_after_save=True)
    _finish(window, dialog, monkeypatch)
    assert window.events == [("open", web)]


class _Terminal:
    def __init__(self, connection):
        self.connection = connection


def test_save_and_connect_reconnects_an_open_connection(monkeypatch):
    saved, old_record = _conn("web"), _conn("web")
    terminal = _Terminal(old_record)
    window = _Window(store=[saved], rows=[saved], active={old_record: terminal})
    dialog = SimpleNamespace(_saved_connection_id="web", connect_after_save=True)
    _finish(window, dialog, monkeypatch)
    assert window.events == [("select", saved, False), ("reconnect", saved)]
    assert terminal.connection is saved
    assert window.active_terminals == {saved: terminal}


def _unsaved(nickname):
    connection = _conn(nickname)
    connection.transient_connection_id = "adhoc-1"
    return connection


@pytest.mark.parametrize("saved_as", ["10.0.0.1", "renamed"])
def test_saving_an_unsaved_session_reconnects_to_what_was_saved(monkeypatch, saved_as):
    """The session keeps its first target's data; reconnecting by it would
    go back to the old host after the host was changed in the dialog."""
    unsaved, saved = _unsaved("10.0.0.1"), _conn(saved_as)
    terminal = _Terminal(unsaved)
    window = _Window(store=[saved], rows=[saved], active={unsaved: terminal})
    dialog = SimpleNamespace(
        _saved_connection_id=saved_as, connect_after_save=True, unsaved_source=unsaved
    )
    _finish(window, dialog, monkeypatch)
    assert window.events[-1] == ("reconnect", saved)
    assert terminal.connection is saved
    assert window.active_terminals == {saved: terminal}
    assert window.connection_to_terminals == {saved: [terminal]}
    assert window.terminal_to_connection == {terminal: saved}


def test_an_unrelated_unsaved_session_of_the_same_name_is_left_alone(monkeypatch):
    unsaved, saved = _unsaved("web"), _conn("web")
    terminal = _Terminal(unsaved)
    window = _Window(store=[saved], rows=[saved], active={unsaved: terminal})
    dialog = SimpleNamespace(_saved_connection_id="web", connect_after_save=True)
    _finish(window, dialog, monkeypatch)
    assert window.events == [("open", saved)]
    assert terminal.connection is unsaved


def test_plain_save_of_an_unsaved_session_selects_the_saved_row(monkeypatch):
    unsaved, saved = _unsaved("web"), _conn("web")
    terminal = _Terminal(unsaved)
    window = _Window(store=[saved], rows=[saved], active={unsaved: terminal})
    dialog = SimpleNamespace(
        _saved_connection_id="web", connect_after_save=False, unsaved_source=unsaved
    )
    _finish(window, dialog, monkeypatch)
    assert window.events == [("select", saved, True)]
    assert terminal.connection is unsaved


def test_plugin_connection_is_found_by_its_row_key(monkeypatch):
    # Plugin records are keyed by nickname and are not in the SSH store.
    record = _Conn(None, "podman-web")
    window = _Window(rows=[record])
    dialog = SimpleNamespace(
        _saved_connection_id="podman-web", connect_after_save=True
    )
    _finish(window, dialog, monkeypatch)
    assert window.events == [("open", record)]


def test_no_saved_id_does_nothing(monkeypatch):
    window = _Window()
    dialog = SimpleNamespace(connect_after_save=True)
    _finish(window, dialog, monkeypatch)
    assert window.events == []


def test_save_and_connect_skips_the_reconnect_prompt():
    open_key = _conn("web")
    window = _Window(active={open_key: object()})
    window.host_status_bar = None
    dialog = SimpleNamespace(connect_after_save=True)
    window._offer_reconnect_after_edit_save(dialog, open_key)
    assert window.events == []
    dialog = SimpleNamespace(connect_after_save=False)
    window._offer_reconnect_after_edit_save(dialog, open_key)
    assert window.events == [("prompt", open_key)]


# -- embedded RDP -----------------------------------------------------------

def _rdp_window(monkeypatch, view, *, fails=False):
    """An open RDP tab, filed under the record from before the edit."""
    import sshpilot.rdp_tab as rdp_tab
    import sshpilot.rdp_view_policy as policy

    saved = _conn("desk")
    saved.protocol = "rdp"
    data = {"host": "desk.example", "cert_policy": "strict"}
    monkeypatch.setattr(rdp_tab, "embedded_rdp_available", lambda: True)
    monkeypatch.setattr(rdp_tab, "embedded_rdp_supported_options", frozenset)
    monkeypatch.setattr(policy, "connection_data_from_details", lambda _d: data)
    monkeypatch.setattr(policy, "decide_view", lambda *_a, **_k: SimpleNamespace(
        view=view, reason=None, options=(), explicit_tab=False))
    window = _Window(rows=[saved])
    tab = Mock(connected=True)
    window._rdp_tabs = {_conn("desk"): tab}
    window.client = Mock()
    window.focus_rdp_tab = Mock()
    window.close_rdp_tab = Mock()
    window._error_dialog = Mock()

    def submit(operation, *, on_success, on_error):
        on_error(RuntimeError("gone")) if fails else on_success(operation())

    window.client_bridge = SimpleNamespace(submit=submit)
    manager = TerminalManager.__new__(TerminalManager)
    manager.window = window
    manager.connect_to_host = Mock()
    window.terminal_manager = manager
    window._after_connection_dialog_save("desk", True)
    return window, manager, tab, saved, data


def test_open_rdp_tab_restarts_with_the_saved_settings(monkeypatch):
    from sshpilot.rdp_view_policy import RdpView

    window, manager, tab, saved, data = _rdp_window(monkeypatch, RdpView.TAB)
    tab.restart_session.assert_called_once_with(saved, data)
    manager.connect_to_host.assert_not_called()
    assert window._rdp_tabs == {saved: tab}


def test_open_rdp_tab_gives_way_to_the_freerdp_window(monkeypatch):
    from sshpilot.rdp_view_policy import RdpView

    window, manager, tab, saved, _data = _rdp_window(monkeypatch, RdpView.WINDOW)
    window.close_rdp_tab.assert_called_once_with(tab)
    manager.connect_to_host.assert_called_once_with(
        saved, force_new=False, rdp_view="window", on_page=None
    )


def test_open_rdp_tab_stays_when_its_settings_cannot_be_read(monkeypatch):
    from sshpilot.rdp_view_policy import RdpView

    window, manager, tab, _saved, _data = _rdp_window(
        monkeypatch, RdpView.TAB, fails=True
    )
    tab.restart_session.assert_not_called()
    window.close_rdp_tab.assert_not_called()
    manager.connect_to_host.assert_not_called()
    window._error_dialog.assert_called_once()


def test_restarting_an_rdp_tab_drops_the_old_session_and_settings():
    tab = RdpTab.__new__(RdpTab)
    old = Mock()
    tab._display, tab._connected, tab._overlay = old, True, Mock()
    tab.data = {}
    tab.connect_session = Mock()
    saved = _conn("desk")
    tab.restart_session(saved, {"cert_policy": "strict"})
    old.close.assert_called_once_with()
    assert tab._display is None and tab._connected is False
    assert tab.connection is saved
    assert tab.data == {"cert_policy": "strict"}
    tab.connect_session.assert_called_once_with()
