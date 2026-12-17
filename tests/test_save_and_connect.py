"""Save and Connect in the connection editor, and selecting the saved row.

The dialog only records the user's choice and reports a finished save; the
window then selects the saved connection and, after Save and Connect, opens
it (or reconnects an open one without the reconnect prompt).
"""

from types import SimpleNamespace

from sshpilot.connection_dialog import ConnectionDialog
from sshpilot.window import MainWindow


# -- dialog -----------------------------------------------------------------

def _dialog(enabled=True):
    calls = []
    dialog = SimpleNamespace(
        connect_after_save=None,
        _save_connect_action=SimpleNamespace(get_enabled=lambda: enabled),
        on_save_clicked=lambda: calls.append(dialog.connect_after_save),
    )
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
    _offer_reconnect_after_edit_save = MainWindow._offer_reconnect_after_edit_save

    def __init__(self, store=(), rows=(), active=None):
        self._is_quitting = False
        self.events = []
        self.active_terminals = dict(active or {})
        self.connection_rows = {row: object() for row in rows}
        self.connection_manager = SimpleNamespace(
            get_connection_by_id=lambda cid: next(
                (c for c in store if c.id == cid), None
            )
        )
        self.terminal_manager = SimpleNamespace(
            reconnect_now=lambda c: self.events.append(("reconnect", c)),
            prompt_reconnect=lambda c: self.events.append(("prompt", c)),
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


def test_save_and_connect_reconnects_an_open_connection(monkeypatch):
    open_key = _conn("web")
    window = _Window(store=[_conn("web")], active={open_key: object()})
    dialog = SimpleNamespace(_saved_connection_id="web", connect_after_save=True)
    _finish(window, dialog, monkeypatch)
    assert window.events == [("select", open_key, False), ("reconnect", open_key)]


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
