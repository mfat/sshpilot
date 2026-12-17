import logging
from types import SimpleNamespace

from sshpilot.api import ErrorCode, SshPilotError
from sshpilot.api.connection_identity import connection_id_for
from sshpilot.window import MainWindow


class _ControlledBridge:
    def __init__(self):
        self.calls = []

    def submit(self, operation, *, on_success, on_error, **_kwargs):
        self.calls.append((operation, on_success, on_error))
        return SimpleNamespace(cancel=lambda: None)


class _Client:
    def __init__(self):
        self.created = []
        self.updated = []
        self.deleted = []
        self.editor = None
        self.editor_calls = 0
        self.metadata = []

    def create_connection(self, request):
        self.created.append(request)
        return SimpleNamespace(
            connection_id="demo",
            generation=1
        )

    def update_connection(self, connection_id, request):
        self.updated.append((connection_id, request))
        return SimpleNamespace(
            connection_id="demo",
            generation=2
        )

    def delete_connection(self, request):
        self.deleted.append(request)
        return SimpleNamespace(connection_id=request.connection_id, deleted=True)

    def delete_connections(self, request):
        self.deleted.append(request)
        return SimpleNamespace(connection_ids=request.connection_ids)

    def update_connection_metadata(self, connection_id, metadata):
        self.metadata.append((connection_id, metadata))
        return True

    def get_connection_editor(self, connection_id):
        self.editor_calls += 1
        if isinstance(self.editor, BaseException):
            raise self.editor
        return self.editor

    def get_connection(self, connection_id):
        self.editor_calls += 1
        if isinstance(self.editor, BaseException):
            raise self.editor
        return self.editor


class _Manager:
    def __init__(self):
        self.reloads = 0
        self.connections = {}
        self._defaults = {}

    def refresh(self):
        self.reloads += 1

    def get_connection_by_id(self, connection_id):
        key = str(connection_id)
        if key in self.connections:
            return self.connections[key]
        if key not in self._defaults:
            self._defaults[key] = _ActiveConn(id=key, connection_id=key, nickname=key)
        return self._defaults[key]


class _ProjectionGroupManager:
    def __init__(self):
        self.bound = []

    def bind_connections(self, connections):
        self.bound.append(connections)


class _ProjectionWindow:
    on_projection_reset = MainWindow.on_projection_reset
    _flush_projection_rebuild = MainWindow._flush_projection_rebuild

    def _sync_ssh_config_link_notice(self, manager=None):
        self.notice_syncs = getattr(self, "notice_syncs", 0) + 1

    def __init__(self):
        self.group_manager = _ProjectionGroupManager()
        self.rebuilds = 0
        # Mirrors MainWindow.__init__'s startup-focus bookkeeping, which
        # on_projection_reset reads/writes (see "focus first row on startup",
        # 52e6eb166).
        self._initial_connection_list_focus_done = False
        self.focus_calls = 0

    def rebuild_connection_list(self):
        # The real rebuild counts itself so pending idle rebuilds can tell
        # they were overtaken.
        self._connection_list_rebuild_count = (
            getattr(self, '_connection_list_rebuild_count', 0) + 1
        )
        self.rebuilds += 1

    def _focus_connection_list_first_row(self):
        self.focus_calls += 1


class _MutationWindow:
    _daemon_ready = MainWindow._daemon_ready
    _rebind_terminals_after_save = MainWindow._rebind_terminals_after_save
    _rekey_terminal = MainWindow._rekey_terminal
    _offer_reconnect_after_edit_save = MainWindow._offer_reconnect_after_edit_save
    _on_connection_dialog_save_finished = (
        MainWindow._on_connection_dialog_save_finished
    )
    _normalise_daemon_editor_value = staticmethod(
        MainWindow._normalise_daemon_editor_value
    )
    prepare_connection_save_for_client = (
        MainWindow.prepare_connection_save_for_client
    )
    _save_connection_via_client = MainWindow._save_connection_via_client
    on_connection_saved = MainWindow.on_connection_saved
    _delete_connections_via_client = MainWindow._delete_connections_via_client
    _fetch_daemon_editor_generation = MainWindow._fetch_daemon_editor_generation
    _retry_daemon_editor_load = MainWindow._retry_daemon_editor_load
    _hydrate_plugin_connection_editor = MainWindow._hydrate_plugin_connection_editor
    _plugin_editor_load_failed = MainWindow._plugin_editor_load_failed
    _retry_plugin_editor_hydrate = MainWindow._retry_plugin_editor_hydrate
    show_connection_dialog = MainWindow.show_connection_dialog
    _apply_dialog_group_change = MainWindow._apply_dialog_group_change

    def __init__(self):
        self.client = _Client()
        self.client_bridge = _ControlledBridge()
        self.connection_manager = _Manager()
        self._is_quitting = False
        self.rebuilds = 0
        self.disconnected = []
        self.errors = []
        self.active_terminals = {}
        self.terminal_to_connection = {}
        self.connection_to_terminals = {}
        self.config = SimpleNamespace(get_connection_meta=lambda _name: {})
        mode = SimpleNamespace(value="daemon")
        self._app = SimpleNamespace(
            _api_client_selection=SimpleNamespace(
                mode=mode,
                client=self.client,
            )
        )

    def get_application(self):
        return self._app

    def rebuild_connection_list(self):
        self.rebuilds += 1

    def _disconnect_connection_terminals(self, connection):
        self.disconnected.append(connection)

    def _error_dialog(self, title, message):
        self.errors.append((title, message))

    def _rows_for_connection(self, connection):
        return []

    def _apply_saved_connection_meta(self, nickname, meta):
        return None


def _edit_dialog():
    return SimpleNamespace(
        is_editing=True,
        connection=SimpleNamespace(nickname="demo", id="demo"),
        is_daemon_editor=lambda: True,
        _daemon_editor_loaded=True,
        _daemon_generation=None,
    )


def _prompt_collector():
    prompts = []
    terminal_manager = SimpleNamespace(
        prompt_reconnect=lambda connection: prompts.append(connection)
    )
    return prompts, terminal_manager


class _ActiveConn:
    def __init__(self, **kwargs):
        for name in ("id", "connection_id", "uuid", "nickname"):
            setattr(self, name, kwargs.get(name))


class _TerminalStub:
    def __init__(self, **kwargs):
        for name, value in kwargs.items():
            setattr(self, name, value)


def _active_daemon_terminal():
    active = _ActiveConn(id="demo", nickname="demo")
    terminal = _TerminalStub(is_connected=True)
    return active, terminal


def test_noop_daemon_save_with_active_terminal_prompts_reconnect():
    """A no-op daemon edit still offers reconnection for an active terminal.

    Issue #1160: the prompt is offered on any successful save of an existing
    connection with an open terminal — change detection must not suppress it.
    The no-op must also keep its local no-RPC completion behavior.  The prompt
    carries the authoritative post-save summary, and the terminal state is
    re-keyed to it.
    """
    window = _MutationWindow()
    active, terminal = _active_daemon_terminal()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    dialog = _daemon_save_dialog(_daemon_generation=7)
    completed = []
    data = _basic_data(
        nickname="demo",
        hostname="demo.example",
        __changed_fields=(),
    )

    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: completed.append(ok)
    )

    assert completed == [True]
    assert window.client_bridge.calls == []
    assert window.client.updated == []
    expected = window.connection_manager.get_connection_by_id("demo")
    assert prompts == [expected]
    assert window.active_terminals == {expected: terminal}
    assert terminal.connection is expected


def test_noop_daemon_save_supplies_connection_id_for_secret_worker():
    """A password/passphrase-only edit has no changed config fields, so the
    fast no-RPC path fires. The secret-save worker still needs an
    authoritative connection_id from the completion result — without it,
    ConnectionDialog._store_secrets_then_save raises "Daemon secret save has
    no authoritative mutation result" (regression: the fast path used to call
    complete_save(True) with no result at all)."""
    from sshpilot.api.models.connections import ConnectionMutationResult

    window = _MutationWindow()
    dialog = _daemon_save_dialog(_daemon_generation=7)
    results = []
    data = _basic_data(
        nickname="demo",
        hostname="demo.example",
        __changed_fields=(),
    )

    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: results.append((ok, args))
    )

    assert len(results) == 1
    ok, args = results[0]
    assert ok is True
    assert args, "completion must receive a mutation result, not just ok=True"
    mutation_result = args[0]
    assert isinstance(mutation_result, ConnectionMutationResult)
    assert mutation_result.connection_id == "demo"


def test_daemon_reconnect_matches_authoritative_connection_id():
    window = _MutationWindow()
    class _ActiveConnection:
        connection_id = "demo"
        nickname = "renamed"

    active = _ActiveConnection()
    terminal = _TerminalStub(is_connected=True)
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    dialog = _edit_dialog()
    resolved = window._rebind_terminals_after_save(dialog, "demo", "new-name")
    window._offer_reconnect_after_edit_save(dialog, resolved)
    assert prompts == [resolved]
    # The prompted connection is the authoritative post-save summary, and the
    # terminal was re-keyed to it.
    assert resolved is not active
    assert window.active_terminals == {resolved: terminal}
    assert terminal.connection is resolved


def test_no_active_terminal_does_not_prompt():
    """A successful edit with no open terminal never offers reconnection."""
    window = _MutationWindow()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {}
    window.terminal_manager = terminal_manager
    dialog = _edit_dialog()
    resolved = window._rebind_terminals_after_save(dialog, "demo", "demo")
    window._offer_reconnect_after_edit_save(dialog, resolved)
    assert prompts == []


def test_reconnect_offer_is_idempotent_per_save_operation():
    """A resumed/retried save must never offer the prompt a second time."""
    window = _MutationWindow()
    active, terminal = _active_daemon_terminal()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    dialog = _edit_dialog()

    first = window._rebind_terminals_after_save(dialog, "demo", "demo")
    window._offer_reconnect_after_edit_save(dialog, first)
    assert prompts == [first]
    window._offer_reconnect_after_edit_save(dialog, first)
    assert prompts == [first]

    # A brand-new save operation (fresh dialog) may offer again.
    fresh = _edit_dialog()
    second = window._rebind_terminals_after_save(fresh, "demo", "demo")
    window._offer_reconnect_after_edit_save(fresh, second)
    assert prompts == [first, second]


def test_daemon_changed_edit_with_active_terminal_prompts_once():
    window = _MutationWindow()
    active, terminal = _active_daemon_terminal()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    dialog = _daemon_save_dialog(_daemon_generation=7)
    completed = []
    data = _basic_data(
        nickname="demo",
        hostname="changed.example",
        __changed_fields=("hostname",),
    )

    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: completed.append(ok)
    )
    operation, success, _failure = window.client_bridge.calls[0]
    operation()
    success(SimpleNamespace(connection_id="demo", generation=8, nickname="demo"))

    assert completed == [True]
    assert window.client.updated[0][0] == "demo"
    expected = window.connection_manager.get_connection_by_id("demo")
    assert prompts == [expected]
    assert window.active_terminals == {expected: terminal}
    assert terminal.connection is expected


def test_daemon_display_name_only_edit_with_active_terminal_prompts_once():
    """A metadata-only (display name) daemon edit still offers reconnection."""
    window = _MutationWindow()
    active, terminal = _active_daemon_terminal()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    dialog = _daemon_save_dialog(_daemon_generation=7)
    completed = []
    data = _basic_data(
        nickname="demo",
        display_name="Production Server",
        __changed_fields=("display_name",),
    )

    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: completed.append(ok)
    )
    operation, success, _failure = window.client_bridge.calls[0]
    operation()
    success(SimpleNamespace(connection_id="demo", generation=8, nickname="demo"))

    assert completed == [True]
    expected = window.connection_manager.get_connection_by_id("demo")
    assert prompts == [expected]
    assert window.active_terminals == {expected: terminal}
    assert terminal.connection is expected


def test_successful_daemon_edit_without_active_terminal_does_not_prompt():
    window = _MutationWindow()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {}
    window.terminal_manager = terminal_manager
    dialog = _daemon_save_dialog(_daemon_generation=7)
    completed = []
    data = _basic_data(
        nickname="demo",
        hostname="changed.example",
        __changed_fields=("hostname",),
    )

    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: completed.append(ok)
    )
    operation, success, _failure = window.client_bridge.calls[0]
    operation()
    success(SimpleNamespace(connection_id="demo", generation=8, nickname="demo"))

    assert completed == [True]
    assert prompts == []


def test_failed_daemon_edit_does_not_prompt():
    window = _MutationWindow()
    active, terminal = _active_daemon_terminal()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    dialog = _daemon_save_dialog(_daemon_generation=7)
    completed = []
    data = _basic_data(
        nickname="demo",
        hostname="changed.example",
        __changed_fields=("hostname",),
    )

    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: completed.append(ok)
    )
    _operation, _success, failure = window.client_bridge.calls[0]
    failure(SshPilotError(ErrorCode.PERSISTENCE_FAILED, "cannot persist", details={}))

    assert completed == [False]
    assert prompts == []


def test_retried_partial_daemon_edit_prompts_only_once():
    """A resumed partial save never offers the prompt twice for one Save."""
    window = _MutationWindow()
    active, terminal = _active_daemon_terminal()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    dialog = _daemon_save_dialog(_daemon_generation=7)
    metadata = {"tags": ["ops"]}
    completed = []

    def _fresh_data():
        return _basic_data(
            nickname="demo",
            hostname="changed.example",
            __changed_fields=("hostname",),
        )

    # Attempt 1: config commits, metadata fails -> no prompt yet.
    window.on_connection_saved(dialog, _fresh_data(), metadata, {},
                               lambda ok, *a, **k: completed.append(ok))
    mutation, mutation_ok, _ = window.client_bridge.calls[0]
    result = mutation()
    mutation_ok(result)
    assert prompts == []
    window.client_bridge.calls[1][2](RuntimeError("metadata unavailable"))
    assert completed == [False]
    assert prompts == []

    # Retry: resumes from the checkpoint, completes -> exactly one prompt.
    window.on_connection_saved(dialog, _fresh_data(), metadata, {},
                               lambda ok, *a, **k: completed.append(ok))
    metadata_retry, metadata_ok, _ = window.client_bridge.calls[2]
    metadata_retry()
    metadata_ok(True)

    assert completed == [False, True]
    expected = window.connection_manager.get_connection_by_id("demo")
    assert prompts == [expected]
    assert window.active_terminals == {expected: terminal}


def test_daemon_rename_prompts_terminal_opened_with_original_nickname():
    """Renaming the ssh alias still offers reconnect for the open terminal.

    The daemon returns the post-rename identity while the terminal's
    connection still carries the pre-rename nickname; the save flow re-keys
    the terminal to the authoritative post-save summary, so the prompt (and
    the later reconnect) use the exact alias the daemon holds.
    """
    window = _MutationWindow()
    active, terminal = _active_daemon_terminal()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    dialog = _daemon_save_dialog(_daemon_generation=7)
    completed = []
    data = _basic_data(
        nickname="renamed",
        hostname="demo.example",
        __changed_fields=("nickname",),
    )

    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: completed.append(ok)
    )
    operation, success, _failure = window.client_bridge.calls[0]
    operation()
    success(SimpleNamespace(connection_id="renamed", generation=8, nickname="renamed"))

    assert completed == [True]
    renamed = window.connection_manager.get_connection_by_id("renamed")
    assert prompts == [renamed]
    # The terminal was re-keyed to the post-rename identity the daemon has.
    assert window.active_terminals == {renamed: terminal}
    assert terminal.connection is renamed
    assert connection_id_for(renamed) == "renamed"


def test_second_rename_finds_terminal_rekeyed_by_first_save():
    """A second rename still finds the terminal: the first save re-keyed it
    to the fresh projection, so the pre-save identity of the second dialog
    matches directly — no per-terminal stash is needed."""
    window = _MutationWindow()
    active = _ActiveConn(id="old", nickname="old")
    terminal = _TerminalStub(is_connected=True)
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager

    # First rename: old -> renamed.
    dialog = _edit_dialog()
    dialog.connection = _ActiveConn(id="old", nickname="old")
    renamed = window._rebind_terminals_after_save(dialog, "renamed", "renamed")
    assert window.active_terminals == {renamed: terminal}
    assert terminal.connection is renamed
    assert prompts == []

    # Second rename: renamed -> renamed-again, editing the fresh projection.
    dialog.connection = _ActiveConn(id="renamed", nickname="renamed")
    renamed_again = window._rebind_terminals_after_save(
        dialog, "renamed-again", "renamed-again"
    )
    window._offer_reconnect_after_edit_save(dialog, renamed_again)
    assert prompts == [renamed_again]
    assert window.active_terminals == {renamed_again: terminal}
    assert terminal.connection is renamed_again


def test_reconnect_terminal_uses_canonical_connection_id(monkeypatch):
    """The replacement session opens under the canonical connection id.

    The save flow re-keys the terminal to the authoritative post-save summary,
    so reconnect_terminal derives the daemon alias from the (fresh) connection
    object.  A stale stash attribute, if one survived, is no longer consulted.
    """
    from sshpilot import terminal_manager as tm_module

    window = SimpleNamespace(
        active_terminals={},
        client=object(),
        client_bridge=object(),
    )
    manager = tm_module.TerminalManager(window)
    monkeypatch.setattr(
        manager,
        "_ensure_daemon_terminal_ready",
        lambda: SimpleNamespace(ready=True),
    )
    opened = []

    def _terminal(**attrs):
        terminal = SimpleNamespace(
            connection=SimpleNamespace(nickname="old", id="old"),
            _daemon_controller=None,
            _uninstall_daemon_backend_io=lambda: None,
            _hide_view_only_indicator=lambda: None,
            last_error_message=None,
            connection_state_reason="",
            _set_disconnected_banner_visible=lambda _v: None,
            _set_connecting_overlay_visible=lambda _v: None,
            start_daemon_session=lambda _c, _b, cid: opened.append(cid) or True,
            apply_theme=lambda: None,
            queue_terminal_draw=lambda: None,
            # Reconnect scrolls to the new session's output (6d531b5f).
            scroll_to_bottom=lambda: None,
        )
        for name, value in attrs.items():
            setattr(terminal, name, value)
        return terminal

    assert manager.reconnect_terminal(
        _terminal(_reconnect_connection_id="renamed")
    ) is True
    assert manager.reconnect_terminal(_terminal()) is True
    # Both sessions open under the canonical id derived from the connection;
    # the legacy stash is ignored.
    assert opened == ["old", "old"]


def test_reconnect_offer_prefers_original_identity_over_new_nickname():
    """A rename prompts the edited connection's terminal, never another
    terminal whose connection already holds the new nickname."""
    window = _MutationWindow()
    edited = _ActiveConn(id="old", nickname="old")
    other = _ActiveConn(id="new", nickname="new")
    other_terminal = _TerminalStub(is_connected=True)
    edited_terminal = _TerminalStub(is_connected=True)
    prompts, terminal_manager = _prompt_collector()
    # The colliding terminal comes first so a first-match-wins scan of the
    # post-save nickname would pick the wrong connection.
    window.active_terminals = {
        other: other_terminal,
        edited: edited_terminal,
    }
    window.terminal_manager = terminal_manager
    dialog = _edit_dialog()
    dialog.connection = _ActiveConn(id="old", nickname="old")

    resolved = window._rebind_terminals_after_save(dialog, "new", "new")
    window._offer_reconnect_after_edit_save(dialog, resolved)

    assert prompts == [resolved]
    assert window.active_terminals == {
        resolved: edited_terminal,
        other: other_terminal,
    }
    assert edited_terminal.connection is resolved
    assert not hasattr(other_terminal, "connection")


def test_rebind_rekeys_every_terminal_and_all_maps():
    """A rename re-keys every open terminal of the connection atomically.

    ``terminal.connection`` and all three lookup maps move together to the
    authoritative post-save summary; a second terminal for the same connection
    is re-keyed exactly like the active one.
    """
    window = _MutationWindow()
    old = _ActiveConn(id="old", nickname="old")
    active_terminal = _TerminalStub(is_connected=True)
    other_terminal = _TerminalStub(is_connected=True)
    window.active_terminals = {old: active_terminal}
    window.connection_to_terminals = {
        old: [active_terminal, other_terminal]
    }
    window.terminal_to_connection = {
        active_terminal: old,
        other_terminal: old,
    }
    dialog = _edit_dialog()
    dialog.connection = _ActiveConn(id="old", nickname="old")

    renamed = window._rebind_terminals_after_save(dialog, "renamed", "renamed")

    assert connection_id_for(renamed) == "renamed"
    assert window.active_terminals == {renamed: active_terminal}
    assert window.connection_to_terminals == {
        renamed: [active_terminal, other_terminal]
    }
    assert window.terminal_to_connection == {
        active_terminal: renamed,
        other_terminal: renamed,
    }
    assert active_terminal.connection is renamed
    assert other_terminal.connection is renamed


def test_unresolvable_post_save_summary_does_not_rebind_or_prompt():
    """If the refreshed store cannot resolve the authoritative post-save
    summary, terminal state is left untouched and no reconnect is offered."""
    window = _MutationWindow()
    active, terminal = _active_daemon_terminal()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    window.connection_manager.connections = {"demo": None}
    dialog = _edit_dialog()

    resolved = window._rebind_terminals_after_save(dialog, "demo", "demo")
    window._offer_reconnect_after_edit_save(dialog, resolved)

    assert resolved is None
    assert prompts == []
    assert window.active_terminals == {active: terminal}
    assert not hasattr(terminal, "connection")


def test_retried_partial_create_does_not_prompt():
    """A retried new-connection save must not offer reconnection.

    The config commit flips ``dialog.is_editing`` to True; the resumed save
    must still be treated as a create, so no reconnect offer fires even when
    a terminal matches the returned identity.
    """
    window = _MutationWindow()
    active, terminal = _active_daemon_terminal()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    dialog = SimpleNamespace(
        is_editing=False,
        connection=None,
        is_daemon_editor=lambda: True,
        _daemon_editor_loaded=True,
        _daemon_generation=None,
    )
    metadata = {"tags": ["ops"]}
    completed = []

    def _fresh_data():
        return _basic_data(nickname="new", hostname="new.example")

    # Attempt 1: create commits, metadata fails -> no prompt.
    window.on_connection_saved(dialog, _fresh_data(), metadata, {},
                               lambda ok, *a, **k: completed.append(ok))
    mutation, mutation_ok, _ = window.client_bridge.calls[0]
    result = mutation()
    mutation_ok(result)
    assert dialog.is_editing is True
    window.client_bridge.calls[1][2](RuntimeError("metadata unavailable"))
    assert completed == [False]
    assert prompts == []

    # Retry: resumes from the checkpoint, completes -> still no prompt.
    window.on_connection_saved(dialog, _fresh_data(), metadata, {},
                               lambda ok, *a, **k: completed.append(ok))
    metadata_retry, metadata_ok, _ = window.client_bridge.calls[2]
    metadata_retry()
    metadata_ok(True)

    assert completed == [False, True]
    assert prompts == []


def test_new_connection_save_does_not_prompt():
    """Creating a connection must not offer reconnection just because Save ran.

    The saved connection shares an identity with the open terminal, so this
    proves the offer is gated on the save being an edit, not on identity alone.
    """
    window = _MutationWindow()
    active, terminal = _active_daemon_terminal()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    completed = []
    data = _basic_data(
        nickname="new",
        hostname="new.example",
        __save_completion=lambda ok, *a, **k: completed.append(ok),
    )

    window.on_connection_saved(SimpleNamespace(is_editing=False, connection=None), data)

    create, create_ok, _failure = window.client_bridge.calls[0]
    result = create()
    create_ok(result)
    window.client_bridge.calls[1][1](True)

    assert completed == [True]
    assert prompts == []


def _group_dialog(change):
    dialog = SimpleNamespace(
        is_editing=False, connection=None, _initial_group_id="",
    )
    dialog.get_group_change = lambda: (
        None if change == dialog._initial_group_id else change
    )
    return dialog


def _save_new_with_group(change):
    window = _MutationWindow()
    moves = []
    window.move_connection_to_group = lambda nick, gid: moves.append((nick, gid))
    completed = []
    data = _basic_data(
        nickname="new",
        hostname="new.example",
        __save_completion=lambda ok, *a, **k: completed.append(ok),
    )
    dialog = _group_dialog(change)
    window.on_connection_saved(dialog, data)
    return window, dialog, moves, completed


def test_group_picked_in_dialog_is_applied_after_save():
    window, dialog, moves, completed = _save_new_with_group("g1")
    assert moves == []  # nothing moves before the daemon confirms the save

    create, create_ok, _failure = window.client_bridge.calls[0]
    create_ok(create())
    window.client_bridge.calls[1][1](True)

    assert completed == [True]
    assert moves == [("new", "g1")]
    # A resumed save completes again; the move must not repeat.
    window._apply_dialog_group_change(dialog, {"nickname": "new"})
    assert moves == [("new", "g1")]


def test_unchanged_dialog_group_leaves_membership_alone():
    window, _dialog, moves, completed = _save_new_with_group("")
    create, create_ok, _failure = window.client_bridge.calls[0]
    create_ok(create())
    window.client_bridge.calls[1][1](True)

    assert completed == [True]
    assert moves == []


def test_failed_save_does_not_apply_dialog_group():
    window, _dialog, moves, completed = _save_new_with_group("g1")
    window.client_bridge.calls[0][2](RuntimeError("boom"))

    assert completed == [False]
    assert moves == []


def test_unavailable_daemon_edit_does_not_mutate_local_state():
    """A missing daemon rejects SSH save instead of using local persistence."""
    window = _MutationWindow()
    window.client_bridge = None
    active = _ActiveConn(nickname="demo", id="demo")
    terminal = _TerminalStub(is_connected=True)
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    window.connection_manager = SimpleNamespace(
        apply_connection_update=lambda conn, data: (_ for _ in ()).throw(
            AssertionError("local persistence must not run")
        ),
        get_metadata=lambda name: {},
        refresh=lambda: None,
    )
    window.group_manager = SimpleNamespace(rename_connection=lambda *a, **k: None)
    dialog = SimpleNamespace(
        is_editing=True,
        connection=active,
        _saved_connection_id=None,
        is_daemon_editor=lambda: False,
    )
    completed = []
    data = _basic_data(nickname="demo", hostname="demo.example")

    window.on_connection_saved(dialog, data, None, None,
                               lambda ok, *a, **k: completed.append(ok))

    assert completed == [False]
    assert prompts == []


def test_prompt_reconnect_uses_neutral_wording_and_default_response(monkeypatch):
    """The reconnect prompt is neutral and keeps Reconnect as the default."""
    from sshpilot import terminal_manager as tm_module

    class _FakeResponseAppearance:
        SUGGESTED = "suggested"

    class _FakeAlertDialog:
        created = []

        def __init__(self, *, heading, body):
            self.heading = heading
            self.body = body
            self.responses = []
            self.appearance = {}
            self.default = None
            self.close = None
            self.connected = []
            _FakeAlertDialog.created.append(self)

        def add_response(self, response_id, label):
            self.responses.append((response_id, label))

        def set_response_appearance(self, response_id, appearance):
            self.appearance[response_id] = appearance

        def set_default_response(self, response_id):
            self.default = response_id

        def set_close_response(self, response_id):
            self.close = response_id

        def connect(self, *args):
            self.connected.append(args)

        def present(self, window):
            self.presented_window = window

    monkeypatch.setattr(tm_module.Adw, "ResponseAppearance", _FakeResponseAppearance)
    monkeypatch.setattr(tm_module.Adw, "AlertDialog", _FakeAlertDialog)

    window = SimpleNamespace(active_terminals={})
    manager = tm_module.TerminalManager(window)
    connection = SimpleNamespace(nickname="demo")

    manager.prompt_reconnect(connection)

    dialog = _FakeAlertDialog.created[-1]
    assert dialog.heading == "Reconnect?"
    assert dialog.body == "If you changed settings, you can reconnect to apply them."
    assert dialog.responses == [("cancel", "Cancel"), ("reconnect", "Reconnect")]
    assert dialog.appearance == {"reconnect": "suggested"}
    assert dialog.default == "reconnect"
    assert dialog.close == "cancel"
    assert dialog.connected[0][0] == "response"
    assert callable(dialog.connected[0][1])
    assert dialog.connected[0][2] is connection
    assert dialog.presented_window is window


def test_terminal_closed_before_offer_is_neutralized():
    """A terminal closed/disconnected mid-save never surfaces the prompt."""
    window = _MutationWindow()
    active = _ActiveConn(nickname="demo", id="demo")
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {}
    window.terminal_manager = terminal_manager
    dialog = _edit_dialog()
    window._offer_reconnect_after_edit_save(dialog, active)
    assert prompts == []


def test_quitting_suppresses_reconnect_offer():
    window = _MutationWindow()
    active, terminal = _active_daemon_terminal()
    prompts, terminal_manager = _prompt_collector()
    window.active_terminals = {active: terminal}
    window.terminal_manager = terminal_manager
    window._is_quitting = True
    dialog = _edit_dialog()
    window._offer_reconnect_after_edit_save(dialog, active)
    assert prompts == []


def test_reconnect_response_cancel_leaves_terminal_running():
    from sshpilot import terminal_manager as tm_module

    window = SimpleNamespace(active_terminals={})
    manager = tm_module.TerminalManager(window)
    connection = SimpleNamespace(nickname="demo")

    manager._on_reconnect_response(SimpleNamespace(), "cancel", connection)

    assert not hasattr(window, "_is_controlled_reconnect")
    assert not getattr(connection, "_terminal_instance", None)


def test_daemon_mutation_result_changed_field_controls_prompt():
    from sshpilot.api.models.connections import ConnectionMutationResult

    changed = ConnectionMutationResult("demo", "demo", 2, changed=True, changed_fields=("hostname",))
    unchanged = ConnectionMutationResult("demo", "demo", 2, changed=False)
    assert changed.changed is True
    assert unchanged.changed is False


def test_daemon_readiness_uses_transport_objects_not_selection_mode():
    window = _MutationWindow()
    assert window._daemon_ready() is True


def _basic_data(**overrides):
    data = {
        "protocol": "ssh",
        "nickname": "new",
        "hostname": "new.example",
        "username": "alice",
        "port": 22,
        "auth_method": 0,
        "keyfile": "",
        "identity_files": [],
        "certificate": "",
        "certificate_files": [],
        "key_select_mode": 0,
        "identity_agent": "",
        "add_keys_to_agent": "",
        "pkcs11_provider": "",
        "security_key_provider": "",
        "password": "",
        "password_changed": False,
        "x11_forwarding": False,
        "pubkey_auth_no": False,
        "proxy_jump": [],
        "forward_agent": False,
        "forwarding_rules": [],
        "pre_command": "",
        "local_command": "",
        "remote_command": "",
        "extra_ssh_config": "",
        "__meta": {
            "wol_mac": "",
            "wol_broadcast_ip": "",
            "wol_port": 9,
            "tags": [],
        },
    }
    data.update(overrides)
    return data


def _capture_idle(monkeypatch):
    import sshpilot.window as window_module

    queued = []
    monkeypatch.setattr(
        window_module.GLib,
        "idle_add",
        lambda callback, *args: queued.append((callback, args)),
    )

    def run_all():
        while queued:
            callback, args = queued.pop(0)
            callback(*args)

    return queued, run_all


def test_projection_reset_rebinds_groups_and_rebuilds_sidebar_once(monkeypatch):
    queued, run_idle = _capture_idle(monkeypatch)
    window = _ProjectionWindow()
    connections = (SimpleNamespace(id="one"), SimpleNamespace(id="two"))
    manager = SimpleNamespace(connections=connections)

    window.on_projection_reset(manager, None)

    # Groups follow the store at once; the row rebuild waits for idle.
    assert window.group_manager.bound == [connections]
    assert window.rebuilds == 0
    run_idle()
    assert window.rebuilds == 1


def test_a_burst_of_projection_resets_rebuilds_the_sidebar_once(monkeypatch):
    queued, run_idle = _capture_idle(monkeypatch)
    window = _ProjectionWindow()
    manager = SimpleNamespace(connections=())

    for _ in range(30):
        window.on_projection_reset(manager, None)

    assert len(window.group_manager.bound) == 30
    assert len(queued) == 1
    run_idle()
    assert window.rebuilds == 1

    # The next reset after the flush schedules a fresh rebuild.
    window.on_projection_reset(manager, None)
    run_idle()
    assert window.rebuilds == 2


def test_projection_rebuild_is_skipped_when_a_later_rebuild_already_ran(monkeypatch):
    queued, run_idle = _capture_idle(monkeypatch)
    window = _ProjectionWindow()
    manager = SimpleNamespace(connections=())

    window.on_projection_reset(manager, None)
    # A mutation's success callback rebuilds before the idle callback runs.
    window.rebuild_connection_list()
    run_idle()

    assert window.rebuilds == 1


def test_projection_reset_after_an_explicit_rebuild_still_rebuilds(monkeypatch):
    queued, run_idle = _capture_idle(monkeypatch)
    window = _ProjectionWindow()
    manager = SimpleNamespace(connections=())

    window.on_projection_reset(manager, None)
    window.rebuild_connection_list()
    # This reset carries newer state than the explicit rebuild showed.
    window.on_projection_reset(manager, None)
    run_idle()

    assert window.rebuilds == 2


def test_first_projection_reset_focuses_the_first_row_after_rebuilding(monkeypatch):
    queued, run_idle = _capture_idle(monkeypatch)
    window = _ProjectionWindow()
    manager = SimpleNamespace(connections=())

    window.on_projection_reset(manager, None)
    assert window.focus_calls == 0
    run_idle()
    assert window.focus_calls == 1
    assert window._initial_connection_list_focus_done is True

    window.on_projection_reset(manager, None)
    run_idle()
    assert window.focus_calls == 1


def test_daemon_create_waits_for_success_and_sends_create_dto_with_config_patch():
    window = _MutationWindow()
    completed = []
    data = _basic_data(proxy_jump=["jump.example.test"], __save_completion=lambda ok, *a, **k: completed.append(ok))
    dialog = SimpleNamespace(is_editing=False, connection=None)

    window.on_connection_saved(dialog, data)

    assert window.connection_manager.reloads == 0
    assert window.rebuilds == 0
    assert completed == []
    operation, success, _failure = window.client_bridge.calls[0]

    result = operation()
    assert window.client.created[0].nickname == "new"
    assert window.client.created[0].config_patch["proxy_jump"] == ["jump.example.test"]
    assert not hasattr(window.client.created[0], "password")
    assert completed == []

    success(result)
    assert len(window.client_bridge.calls) == 2
    window.client_bridge.calls[1][1](True)
    assert completed == [True]
    assert window.connection_manager.reloads == 1
    assert window.rebuilds == 1


def test_daemon_mutation_failure_keeps_ui_state_and_uses_safe_completion(caplog):
    window = _MutationWindow()
    completed = []
    data = _basic_data(__save_completion=lambda ok, *a, **k: completed.append(ok))
    dialog = SimpleNamespace(is_editing=False, connection=None)

    window.on_connection_saved(dialog, data)
    _operation, _success, failure = window.client_bridge.calls[0]
    error = SshPilotError(
        ErrorCode.PERSISTENCE_FAILED,
        "The connection state could not be stored",
        details={"field": "nickname"},
    )
    with caplog.at_level(logging.WARNING, logger="sshpilot.window"):
        failure(error)

    assert completed == [False]
    assert window.connection_manager.reloads == 0
    assert window.rebuilds == 0
    assert "persistence_failed" in caplog.text
    assert "The connection state could not be stored" in caplog.text


def test_metadata_retry_resumes_without_repeating_create():
    window = _MutationWindow()
    completed = []
    metadata = {"wol_port": 9, "tags": []}
    dialog = SimpleNamespace(is_editing=False, connection=None)

    window.on_connection_saved(
        dialog, _basic_data(), metadata, {},
        lambda ok, *args, **kwargs: completed.append(ok),
    )
    mutation, mutation_ok, _ = window.client_bridge.calls[0]
    result = mutation()
    mutation_ok(result)
    assert len(window.client.created) == 1

    # Metadata failed after create committed.  Saving again retries metadata
    # from the checkpoint instead of submitting another create operation.
    window.client_bridge.calls[1][2](RuntimeError("metadata unavailable"))
    assert completed == [False]
    window.on_connection_saved(
        dialog, _basic_data(), metadata, {},
        lambda ok, *args, **kwargs: completed.append(ok),
    )
    assert len(window.client_bridge.calls) == 3
    metadata_retry, metadata_ok, _ = window.client_bridge.calls[2]
    metadata_retry()
    metadata_ok(True)

    assert len(window.client.created) == 1
    assert completed == [False, True]


def test_metadata_false_is_failure_and_retry_does_not_repeat_create():
    window = _MutationWindow()
    completed = []
    metadata = {"tags": ["ops"]}
    dialog = SimpleNamespace(is_editing=False, connection=None)

    window.on_connection_saved(
        dialog, _basic_data(), metadata, {},
        lambda ok, result=None, meta_error=None: completed.append(
            (ok, result, meta_error)
        ),
    )
    create, create_ok, _ = window.client_bridge.calls[0]
    create_ok(create())
    window.client_bridge.calls[1][1](False)

    assert completed[0][0] is False
    assert completed[0][1].connection_id == "demo"
    assert completed[0][2]
    assert len(window.client.created) == 1


def test_changed_config_invalidates_partial_save_checkpoint():
    window = _MutationWindow()
    dialog = SimpleNamespace(is_editing=False, connection=None)
    metadata = {"tags": ["ops"]}

    window.on_connection_saved(dialog, _basic_data(), metadata, {}, lambda *_: None)
    create, create_ok, _ = window.client_bridge.calls[0]
    create_ok(create())
    window.client_bridge.calls[1][2](RuntimeError("metadata unavailable"))

    changed = _basic_data(hostname="corrected.example")
    window.on_connection_saved(dialog, changed, metadata, {}, lambda *_: None)
    update_existing = window.client_bridge.calls[2][0]
    update_existing()

    assert len(window.client.created) == 1
    assert len(window.client.updated) == 1
    assert window.client.updated[0][0] == "demo"
    assert window.client.updated[0][1].hostname == "corrected.example"


def test_changed_metadata_invalidates_only_metadata_checkpoint():
    window = _MutationWindow()
    dialog = SimpleNamespace(
        is_editing=False,
        connection=None,
        _resumable_save_active=True,
        _daemon_save_checkpoint=SimpleNamespace(connection_id="demo", generation=1),
        _daemon_config_fingerprint=MainWindow._normalise_daemon_editor_value({
            key: value for key, value in _basic_data().items()
            if not key.startswith('__')
        }),
        _daemon_metadata_saved=True,
        _daemon_metadata_fingerprint=MainWindow._normalise_daemon_editor_value(
            {"tags": ["old"]}
        ),
    )

    window.on_connection_saved(
        dialog, _basic_data(), {"tags": ["new"]}, {}, lambda *_: None
    )

    assert len(window.client.created) == 0
    metadata_operation = window.client_bridge.calls[0][0]
    assert metadata_operation() is True
    assert window.client.metadata == [("demo", {"tags": ["new"]})]


# Secret deletion idempotence is owned by DaemonConnectionSecretProvider and
# covered in tests/daemon/test_connection_secret_provider.py (including the
# non-empty absent key-passphrase path). The application service only delegates
# to the provider and never reinterprets its result.


def test_secret_plan_is_rejected_at_config_persistence_boundary():
    window = _MutationWindow()
    completed = []
    data = _basic_data()
    data["__secret_plan"] = {"password": "must-not-persist"}

    window.on_connection_saved(
        SimpleNamespace(is_editing=False, connection=None), data, {}, {},
        lambda ok: completed.append(ok),
    )

    assert completed == [False]
    assert window.client_bridge.calls == []
    assert window.client.created == []


def test_daemon_editor_save_path_never_sends_password():
    """Secrets never cross the daemon mutation wire.

    Drives the real save path (``on_connection_saved`` → bridge submission)
    with a password present in the collected form data, then asserts the
    password is stripped by ``prepare_connection_save_for_client`` and can
    never appear in the mutation request or its config patch.  Secrets go
    only through the dedicated secret-storage RPCs, never ``connections.*``.
    """
    window = _MutationWindow()
    dialog = _daemon_save_dialog()
    completed = []
    data = _basic_data(
        nickname="demo",
        hostname="demo.example",
        password="do-not-send",
        password_changed=True,
        __save_completion=lambda ok, *a, **k: completed.append(ok),
    )

    # First, the dialog's prepare step must accept the payload and strip the
    # secret before anything reaches the bridge.
    secret_problem = window.prepare_connection_save_for_client(dialog, data)
    assert secret_problem is None
    assert data["password"] == ""

    window.on_connection_saved(dialog, data)

    assert len(window.client_bridge.calls) == 1
    operation, success, _failure = window.client_bridge.calls[0]
    assert completed == []

    operation()
    request = window.client.updated[0][1]

    assert not hasattr(request, "password")
    assert "password" not in request.config_patch
    assert "do-not-send" not in repr(request)
    assert "do-not-send" not in repr(request.config_patch)

    success(SimpleNamespace(connection_id="demo", generation=8))
    assert len(window.client_bridge.calls) == 2
    window.client_bridge.calls[1][1](True)
    assert completed == [True]

    # Exactly two bridge submissions: the mutation and metadata. No secret RPC fired.
    assert len(window.client_bridge.calls) == 2


def test_daemon_editor_allows_config_patch_fields():
    window = _MutationWindow()
    dialog = SimpleNamespace(
        is_editing=False,
        connection=None,
        key_editor=None,
    )

    advanced_problem = window.prepare_connection_save_for_client(
        dialog,
        _basic_data(proxy_jump=["jump.example"]),
    )

    assert advanced_problem is None


def test_daemon_editor_handles_proxy_jump_string_and_list():
    window = _MutationWindow()
    dialog = SimpleNamespace(
        is_editing=True,
        connection=SimpleNamespace(nickname="Oracle", connection_id="Oracle"),
        key_editor=None,
    )

    data = _basic_data(
        nickname="Oracle",
        hostname="150.230.27.23",
        username="ubuntu",
        proxy_jump="ubuntu@150.230.27.23",
    )
    window._save_connection_via_client(dialog, data, lambda ok: None)

    assert len(window.client_bridge.calls) == 1
    operation, _success, _failure = window.client_bridge.calls[0]
    operation()
    updated_req = window.client.updated[0][1]
    assert updated_req.config_patch["proxy_jump"] == ["ubuntu@150.230.27.23"]



def test_daemon_delete_is_not_optimistic_and_disconnects_only_after_success():
    window = _MutationWindow()
    connection = SimpleNamespace(
        nickname="demo",
        protocol="ssh",
        connection_id="demo",
        uuid="demo",
    )

    window._delete_connections_via_client(
        [connection],
        close_terminals=True,
    )

    assert window.disconnected == []
    assert window.connection_manager.reloads == 0
    operation, success, _failure = window.client_bridge.calls[0]
    result = operation()
    assert len(window.client.deleted) == 1
    assert window.disconnected == []

    success(result)
    assert window.disconnected == [connection]
    assert window.connection_manager.reloads == 1
    assert window.rebuilds == 1


def _two_connections():
    return [
        SimpleNamespace(nickname=name, protocol="ssh", connection_id=name, uuid=name)
        for name in ("alpha", "beta")
    ]


def test_daemon_multi_delete_is_one_batch_request():
    window = _MutationWindow()
    connections = _two_connections()

    window._delete_connections_via_client(connections, close_terminals=True)

    assert len(window.client_bridge.calls) == 1
    operation, success, _failure = window.client_bridge.calls[0]
    result = operation()
    (request,) = window.client.deleted
    assert request.connection_ids == ("alpha", "beta")
    assert window.disconnected == []

    success(result)
    assert window.disconnected == connections
    assert window.connection_manager.reloads == 1
    assert window.rebuilds == 1
    assert window._deleting_connections_batch is False


def test_daemon_multi_delete_falls_back_to_serial_without_batch_method():
    window = _MutationWindow()
    window.client.delete_connections = None
    connections = _two_connections()

    window._delete_connections_via_client(connections)

    for _ in connections:
        operation, success, _failure = window.client_bridge.calls[-1]
        success(operation())
    assert [request.connection_id for request in window.client.deleted] == [
        "alpha", "beta",
    ]
    assert window.rebuilds == 1


def test_daemon_multi_delete_falls_back_when_daemon_lacks_the_method():
    window = _MutationWindow()
    connections = _two_connections()

    window._delete_connections_via_client(connections)
    _operation, _success, failure = window.client_bridge.calls[0]
    failure(SshPilotError(ErrorCode.UNSUPPORTED_METHOD, "no such method"))

    assert window.errors == []
    for _ in connections:
        operation, success, _failure = window.client_bridge.calls[-1]
        success(operation())
    assert [request.connection_id for request in window.client.deleted] == [
        "alpha", "beta",
    ]
    assert window.rebuilds == 1


def test_daemon_multi_delete_failure_reports_and_changes_nothing():
    window = _MutationWindow()
    connections = _two_connections()

    window._delete_connections_via_client(connections, close_terminals=True)
    _operation, _success, failure = window.client_bridge.calls[0]
    failure(SshPilotError(ErrorCode.CONNECTION_NOT_FOUND, "gone"))

    assert len(window.client_bridge.calls) == 1
    assert len(window.errors) == 1
    assert window.disconnected == []
    assert window.rebuilds == 0
    assert window._deleting_connections_batch is False


def test_daemon_group_move_failure_does_not_mutate_local_group_manager():
    from sshpilot.window import MainWindow

    class GroupTestWindow(_MutationWindow):
        def __init__(self):
            super().__init__()
            self.group_manager = SimpleNamespace(
                moved=[],
                move_connection=lambda nickname, group_id: self.group_manager.moved.append((nickname, group_id)),
            )
            self.connection_manager = SimpleNamespace(
                connections=[SimpleNamespace(nickname="demo", connection_id="demo")],
                load_ssh_config=lambda: None,
            )
            self._find_connection_id_for_nickname = MainWindow._find_connection_id_for_nickname.__get__(self)

    window = GroupTestWindow()
    def failing_assign(connection_id, target_group_id):
        raise SshPilotError(ErrorCode.INTERNAL_ERROR, "RPC error")

    window.client.assign_connection_to_group = failing_assign

    MainWindow.move_connection_to_group(window, "demo", "group-1")

    assert window.group_manager.moved == []


class _CancellableBridge(_ControlledBridge):
    def __init__(self, cancel_cb):
        super().__init__()
        self._cancel_cb = cancel_cb

    def submit(self, operation, *, on_success, on_error, **_kwargs):
        self.calls.append((operation, on_success, on_error))
        return SimpleNamespace(cancel=self._cancel_cb)


class _EditorDialog:
    """Minimal stand-in for the daemon-editor surface of ConnectionDialog."""

    def __init__(self, source="daemon"):
        self.source = source
        self._daemon_editor_loaded = False
        self._daemon_generation = None
        self._editor_load_failed = False
        self.handlers = []
        self.populated = []

    def connect(self, signal, handler):
        self.handlers.append((signal, handler))

    def is_daemon_editor(self):
        return self.source == "daemon"

    def set_editor_source(self, source):
        self.source = source

    def set_daemon_editor_loading(self):
        self._daemon_editor_loaded = False
        self._daemon_generation = None
        self._editor_load_failed = False

    def set_daemon_editor_load_failed(self):
        self._daemon_editor_loaded = False
        self._daemon_generation = None
        self._editor_load_failed = True

    def set_daemon_editor_loaded(self, generation):
        self._daemon_editor_loaded = True
        self._daemon_generation = generation
        self._editor_load_failed = False

    def populate_from_editor_details(self, details):
        self.populated.append(details)
        self._daemon_editor_loaded = True
        self._daemon_generation = getattr(details, "generation", None)
        self._editor_load_failed = False

    def show_daemon_editor_load_error(self, on_retry=None):
        self.load_error_shown = True
        self.load_error_on_retry = on_retry


def _run_editor_fetch(window, dialog):
    dialog.set_daemon_editor_loading()
    window._fetch_daemon_editor_generation(dialog, SimpleNamespace(nickname="demo"))
    assert len(window.client_bridge.calls) == 1
    operation, success, failure = window.client_bridge.calls[0]
    return operation, success, failure


def test_daemon_editor_success_populates_form_from_dto_and_enables_save():
    window = _MutationWindow()
    window.client.editor = SimpleNamespace(generation=7, nickname="demo")
    dialog = _EditorDialog()

    _operation, success, _failure = _run_editor_fetch(window, dialog)
    success(window.client.get_connection_editor("demo"))

    assert window.client.editor_calls == 1
    assert dialog.populated == [window.client.editor]
    assert dialog._daemon_generation == 7
    assert dialog._daemon_editor_loaded is True
    assert dialog._editor_load_failed is False


def test_daemon_editor_populates_from_dto_not_stale_local_connection():
    from sshpilot.api.models.connections import (
        AuthenticationMethod,
        ForwardingRule,
    )
    from sshpilot.connection_dialog import _editor_details_to_connection

    window = _MutationWindow()
    dto = SimpleNamespace(
        nickname="demo",
        hostname="dto.example",
        username="alice",
        port=2202,
        protocol="ssh",
        proxy_jump=("jump1", "jump2"),
        forward_agent=True,
        authentication_method=AuthenticationMethod.PASSWORD,
        identity_files=["/keys/id_ed25519"],
        certificate_files=["/keys/cert"],
        key_select_mode=1,
        x11_forwarding=True,
        extra_ssh_config="SetEnv A=1",
        pre_command="echo pre",
        local_command="echo local",
        remote_command="echo remote",
        forwarding_rules=[
            ForwardingRule(
                type="local",
                listen_port=8080,
                listen_addr="127.0.0.1",
                remote_host="app.internal",
                remote_port=80,
                enabled=True,
            ),
            ForwardingRule(
                type="remote",
                listen_port=2222,
                local_host="localhost",
                local_port=22,
                enabled=False,
            ),
        ],
        aliases=("a", "b"),
        source="dto",
        generation=5,
        data={},
    )
    window.client.editor = dto
    dialog = _EditorDialog()

    _operation, success, _failure = _run_editor_fetch(window, dialog)
    success(window.client.get_connection_editor("demo"))

    # The form source is the single daemon DTO, never a local Connection.
    assert dialog.populated == [dto]
    form = _editor_details_to_connection(dto)
    assert form.hostname == "dto.example"
    assert form.proxy_jump == ("jump1", "jump2")
    assert form.keyfile == "/keys/id_ed25519"
    assert form.remote_command == "echo remote"
    assert form.auth_method == 1
    assert form.generation == 5

    # Typed ForwardingRule objects from the DTO are normalized to the dict
    # schema the dialog UI and save handler consume (``rule.get("enabled")``).
    assert form.forwarding_rules == [
        {
            "type": "local",
            "listen_addr": "127.0.0.1",
            "listen_port": 8080,
            "enabled": True,
            "remote_host": "app.internal",
            "remote_port": 80,
        },
        {
            "type": "remote",
            "listen_addr": "",
            "listen_port": 2222,
            "enabled": False,
            "local_host": "localhost",
            "local_port": 22,
        },
    ]
    assert form.forwarding_rules[0].get("enabled", True) is True
    assert form.forwarding_rules[1].get("enabled", True) is False


def test_daemon_editor_generation_zero_is_valid_loaded_state():
    window = _MutationWindow()
    window.client.editor = SimpleNamespace(generation=0, nickname="demo")
    dialog = _EditorDialog()

    _operation, success, _failure = _run_editor_fetch(window, dialog)
    success(window.client.get_connection_editor("demo"))

    assert dialog._daemon_generation == 0
    assert dialog._daemon_editor_loaded is True
    assert dialog._editor_load_failed is False


def test_daemon_editor_pending_fetch_is_not_a_real_generation():
    window = _MutationWindow()
    window.client.editor = SimpleNamespace(generation=7, nickname="demo")
    dialog = _EditorDialog()

    _operation, _success, _failure = _run_editor_fetch(window, dialog)

    assert dialog._daemon_generation is None
    assert dialog._daemon_editor_loaded is False


def test_daemon_editor_retries_transport_churn_then_succeeds(monkeypatch):
    from sshpilot.window import GLib

    window = _MutationWindow()
    error = SshPilotError(
        ErrorCode.TRANSPORT_CLOSED,
        "The daemon transport closed unexpectedly",
        retryable=True,
    )
    window.client.editor = error
    dialog = _EditorDialog()
    run_now = []

    def _run_now(_ms, cb):
        run_now.append(cb)
        cb()

    monkeypatch.setattr(GLib, "timeout_add", _run_now)

    _operation, _success, failure = _run_editor_fetch(window, dialog)
    failure(error)

    assert run_now
    assert len(window.client_bridge.calls) == 2

    window.client.editor = SimpleNamespace(generation=9)
    retry_operation, retry_success, _retry_failure = window.client_bridge.calls[1]
    retry_success(retry_operation())

    assert dialog._daemon_generation == 9
    assert dialog._daemon_editor_loaded is True


def test_daemon_editor_retry_resolves_current_client_and_bridge(monkeypatch):
    from sshpilot.window import GLib

    window = _MutationWindow()
    error = SshPilotError(
        ErrorCode.TRANSPORT_CLOSED,
        "The daemon transport closed unexpectedly",
        retryable=True,
    )
    window.client.editor = error
    dialog = _EditorDialog()
    scheduled = []
    monkeypatch.setattr(GLib, "timeout_add", lambda _ms, cb: scheduled.append(cb))

    _operation, _success, failure = _run_editor_fetch(window, dialog)
    assert len(window.client_bridge.calls) == 1
    failure(error)
    assert len(scheduled) == 1

    # The daemon reconnected while the retry was pending: swap the live
    # client and bridge before the retry fires.
    new_client = _Client()
    new_client.editor = SimpleNamespace(generation=4)
    new_bridge = _ControlledBridge()
    window.client = new_client
    window.client_bridge = new_bridge

    scheduled[0]()

    assert len(new_bridge.calls) == 1
    retry_operation, retry_success, _retry_failure = new_bridge.calls[0]
    retry_success(retry_operation())

    assert new_client.editor_calls == 1
    assert dialog._daemon_generation == 4
    assert dialog._daemon_editor_loaded is True


def test_daemon_editor_exhausts_retries_then_disables_save(monkeypatch):
    from sshpilot.window import GLib

    window = _MutationWindow()
    error = SshPilotError(
        ErrorCode.TRANSPORT_CLOSED,
        "The daemon transport closed unexpectedly",
        retryable=True,
    )
    window.client.editor = error
    dialog = _EditorDialog()

    def _run_now(_ms, cb):
        cb()

    monkeypatch.setattr(GLib, "timeout_add", _run_now)

    _operation, _success, failure = _run_editor_fetch(window, dialog)
    for _ in range(4):
        failure(error)

    assert len(window.client_bridge.calls) == 4
    assert dialog._daemon_editor_loaded is False
    assert dialog._editor_load_failed is True
    assert dialog._daemon_generation is None


def test_daemon_editor_does_not_retry_non_transport_errors():
    window = _MutationWindow()
    window.client.editor = SshPilotError(ErrorCode.PERSISTENCE_FAILED, "safe")
    dialog = _EditorDialog()

    _operation, _success, failure = _run_editor_fetch(window, dialog)
    failure(SshPilotError(ErrorCode.PERSISTENCE_FAILED, "safe"))

    assert len(window.client_bridge.calls) == 1
    assert dialog._editor_load_failed is True
    assert dialog._daemon_editor_loaded is False
    assert dialog._daemon_generation is None


def test_daemon_editor_ignores_late_result_after_destroy():
    window = _MutationWindow()
    window.client.editor = SimpleNamespace(generation=7)
    dialog = _EditorDialog()

    _operation, success, _failure = _run_editor_fetch(window, dialog)
    handlers = dict(dialog.handlers)
    assert handlers.get("destroy") is not None
    handlers["destroy"](None)
    success(window.client.get_connection_editor("demo"))

    assert dialog.populated == []
    assert dialog._daemon_generation is None
    assert dialog._daemon_editor_loaded is False


def test_daemon_editor_close_cancels_pending_request(monkeypatch):
    from sshpilot.window import GLib

    cancelled = []

    def _cancel():
        cancelled.append(True)

    window = _MutationWindow()
    window.client_bridge = _CancellableBridge(_cancel)
    window.client.editor = SimpleNamespace(generation=7)
    dialog = _EditorDialog()
    monkeypatch.setattr(GLib, "timeout_add", lambda _ms, cb: object())

    _operation, success, failure = _run_editor_fetch(window, dialog)
    assert cancelled == []

    handlers = dict(dialog.handlers)
    handlers["destroy"](None)

    assert cancelled == [True]
    success(window.client.get_connection_editor("demo"))
    failure(SshPilotError(ErrorCode.TRANSPORT_CLOSED, "late", retryable=True))

    assert dialog.populated == []
    assert dialog._daemon_generation is None
    assert dialog._daemon_editor_loaded is False
    assert len(window.client_bridge.calls) == 1


def test_daemon_editor_close_with_retry_scheduled_submits_nothing(monkeypatch):
    from sshpilot.window import GLib

    window = _MutationWindow()
    error = SshPilotError(
        ErrorCode.TRANSPORT_CLOSED,
        "The daemon transport closed unexpectedly",
        retryable=True,
    )
    window.client.editor = error
    dialog = _EditorDialog()
    scheduled = []
    monkeypatch.setattr(GLib, "timeout_add", lambda _ms, cb: scheduled.append(cb))

    _operation, _success, failure = _run_editor_fetch(window, dialog)
    failure(error)
    assert len(scheduled) == 1

    handlers = dict(dialog.handlers)
    handlers["destroy"](None)

    scheduled[0]()

    assert len(window.client_bridge.calls) == 1
    assert dialog._daemon_generation is None
    assert dialog._editor_load_failed is False


def test_daemon_editor_fetch_requires_daemon_transport():
    window = _MutationWindow()
    window.client_bridge = None
    window.client.editor = SimpleNamespace(generation=7)
    dialog = _EditorDialog()

    window._fetch_daemon_editor_generation(dialog, SimpleNamespace(nickname="demo"))

    assert dialog._daemon_editor_loaded is False
    assert dialog._daemon_generation is None
    assert dialog._daemon_editor_loaded is False


def _daemon_save_dialog(**overrides):
    dialog = SimpleNamespace(
        is_editing=True,
        connection=SimpleNamespace(nickname="demo", connection_id="demo"),
        is_daemon_editor=lambda: True,
        _daemon_editor_loaded=True,
        _daemon_generation=None,
    )
    for key, value in overrides.items():
        setattr(dialog, key, value)
    return dialog


def test_daemon_editor_save_blocked_before_snapshot_arrives():
    window = _MutationWindow()
    dialog = _daemon_save_dialog(_daemon_editor_loaded=False, _daemon_generation=None)
    completed = []
    data = _basic_data(nickname="demo", hostname="demo.example")

    window._save_connection_via_client(dialog, data, lambda ok, *a, **k: completed.append(ok))

    assert completed == [False]
    assert window.client_bridge.calls == []
    assert window.client.updated == []


def test_name_only_daemon_edit_sends_no_ssh_fields():
    """A Name edit must use the sidecar-only backend mutation path."""
    from sshpilot.api.models.connections import UNSET

    window = _MutationWindow()
    dialog = _daemon_save_dialog(_daemon_generation=7)
    completed = []
    data = _basic_data(
        display_name="Production Server",
        __changed_fields=("display_name",),
    )

    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: completed.append(ok)
    )
    operation, _success, _failure = window.client_bridge.calls[0]
    operation()

    request = window.client.updated[0][1]
    assert request.nickname is UNSET
    assert request.hostname is UNSET
    assert request.username is UNSET
    assert request.port is UNSET
    assert request.config_patch == {}
    assert request.display_name == "Production Server"


def test_daemon_editor_success_sends_loaded_generation_in_update():
    window = _MutationWindow()
    window.client.editor = SimpleNamespace(generation=7, nickname="demo")
    dialog = _EditorDialog()
    _operation, success, _failure = _run_editor_fetch(window, dialog)
    success(window.client.get_connection_editor("demo"))

    save_dialog = _daemon_save_dialog(_daemon_generation=7)
    completed = []
    data = _basic_data(nickname="demo", hostname="demo.example")
    window._save_connection_via_client(save_dialog, data, lambda ok, *a, **k: completed.append(ok))

    operation, _success, _failure = window.client_bridge.calls[1]
    operation()
    request = window.client.updated[0][1]
    assert request.expected_generation == 7


def test_noop_save_succeeds_without_submitting_an_rpc():
    """Opening the editor and saving without edits must be a local no-op.

    Regression: the delta comparison once flagged the derived ``keyfile`` and
    ``certificate`` aliases as changed (they are absent from the baseline), so
    every no-op save built an empty update request and failed with
    "connection update must contain at least one field".
    """
    window = _MutationWindow()
    dialog = _daemon_save_dialog(_daemon_generation=7)
    completed = []
    data = _basic_data(
        nickname="demo",
        hostname="demo.example",
        __changed_fields=(),
    )

    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: completed.append(ok)
    )

    assert completed == [True]
    assert window.client_bridge.calls == []
    assert window.client.updated == []


def _assert_metadata_only_save(metadata):
    window = _MutationWindow()
    dialog = _daemon_save_dialog(_daemon_generation=7)
    completed = []
    data = _basic_data(
        nickname="demo",
        hostname="demo.example",
        __changed_fields=(),
    )

    window._save_connection_via_client(
        dialog,
        data,
        lambda ok, *args, **kwargs: completed.append(ok),
        pending_meta=metadata,
    )

    assert completed == []
    assert window.client.updated == []
    assert len(window.client_bridge.calls) == 1
    operation, on_success, _on_error = window.client_bridge.calls[0]
    assert operation() is True
    assert window.client.metadata == [("demo", metadata)]

    on_success(True)
    assert completed == [True]


def test_metadata_only_save_persists_tags_without_connection_update():
    _assert_metadata_only_save({"tags": ["ops"]})


def test_metadata_only_save_persists_explicitly_cleared_values():
    _assert_metadata_only_save({
        "tags": [],
        "wol_mac": "",
        "wol_broadcast_ip": "",
        "wol_port": 9,
    })


def test_noop_save_with_keyfile_succeeds_without_submitting_an_rpc():
    """A no-op save on a connection with an identity file must also be local."""
    window = _MutationWindow()
    dialog = _daemon_save_dialog(_daemon_generation=7)
    completed = []
    data = _basic_data(
        nickname="demo",
        hostname="demo.example",
        keyfile="~/.ssh/id_rsa",
        identity_files=["~/.ssh/id_rsa"],
        certificate="/keys/cert",
        certificate_files=["/keys/cert"],
        __changed_fields=(),
    )

    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: completed.append(ok)
    )

    assert completed == [True]
    assert window.client_bridge.calls == []
    assert window.client.updated == []


def test_daemon_editor_second_save_carries_refreshed_generation_and_surfaces_stale():
    window = _MutationWindow()
    window.client.editor = SimpleNamespace(generation=7, nickname="demo")
    dialog = _EditorDialog()
    _operation, success, _failure = _run_editor_fetch(window, dialog)
    success(window.client.get_connection_editor("demo"))

    save_dialog = _daemon_save_dialog(_daemon_generation=7)
    first_done = []
    data = _basic_data(nickname="demo", hostname="demo.example")
    window._save_connection_via_client(save_dialog, data, lambda ok, *a, **k: first_done.append(ok))
    op1, ok1, _fail1 = window.client_bridge.calls[1]
    op1()
    ok1(SimpleNamespace(connection_id="demo", generation=8))

    assert first_done == [True]
    assert save_dialog._daemon_generation == 8

    # A competing edit advanced the daemon generation; our next save is stale.
    second_done = []
    window._save_connection_via_client(save_dialog, data, lambda ok, *a, **k: second_done.append(ok))
    op2, _ok2, fail2 = window.client_bridge.calls[2]
    op2()
    assert window.client.updated[1][1].expected_generation == 8
    fail2(SshPilotError(ErrorCode.STALE_EDITOR, "stale editor", details={}))

    assert second_done == [False]


class _FakeDialog:
    """Stand-in ConnectionDialog recording what show_connection_dialog drives."""

    def __init__(self, *args, **kwargs):
        self.source = None
        self.loading = False
        self.presented = False
        self._daemon_generation = None
        self._daemon_editor_loaded = False
        self._editor_load_failed = False
        self.is_editing = False
        self.connection = None
        self.load_error_shown = False
        self.load_calls = 0
        self.handlers = []

    def connect(self, signal, handler):
        self.handlers.append((signal, handler))
        return None

    def set_editor_source(self, source):
        self.source = source

    def set_daemon_editor_loading(self):
        self.loading = True
        self._daemon_editor_loaded = False
        self._editor_load_failed = False

    def set_daemon_editor_load_failed(self):
        self._editor_load_failed = True
        self._daemon_editor_loaded = False

    def set_daemon_editor_loaded(self, generation):
        self.loading = False
        self._daemon_editor_loaded = True
        self._daemon_generation = generation
        self._editor_load_failed = False

    def show_daemon_editor_load_error(self, on_retry=None):
        self.load_error_shown = True
        self.load_error_on_retry = on_retry

    def load_connection_data(self):
        self.load_calls += 1

    def is_daemon_editor(self):
        return self.source == "daemon"

    def populate_from_editor_details(self, details):
        self._daemon_editor_loaded = True
        self._daemon_generation = getattr(details, "generation", None)
        self._editor_load_failed = False

    def present(self):
        self.presented = True


def _patch_dialog(monkeypatch):
    from sshpilot import connection_dialog as connection_dialog_module

    created = []
    original = connection_dialog_module.ConnectionDialog

    class _Patched(_FakeDialog):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(connection_dialog_module, "ConnectionDialog", _Patched)
    return created, original


def test_daemon_new_connection_dialog_is_local_and_save_works(monkeypatch):
    """Opening the blank New Connection dialog in daemon mode must not enter
    the daemon snapshot flow or permanently disable Save."""
    window = _MutationWindow()
    created, _original = _patch_dialog(monkeypatch)

    window.show_connection_dialog(connection=None)

    assert len(created) == 1
    dialog = created[0]
    assert dialog.source == "local"
    assert dialog.loading is False
    assert dialog._editor_load_failed is False
    assert dialog.presented is True
    # No daemon editor fetch was started.
    assert window.client_bridge.calls == []

    # After valid form input, a normal create succeeds end-to-end.
    completed = []
    data = _basic_data(
        nickname="new",
        hostname="new.example",
        __save_completion=lambda ok, *a, **k: completed.append(ok),
    )
    window.on_connection_saved(dialog, data)
    operation, success, _failure = window.client_bridge.calls[0]
    operation()
    assert window.client.created[0].nickname == "new"
    success(SimpleNamespace(connection_id="new", generation=1))
    assert len(window.client_bridge.calls) == 2
    window.client_bridge.calls[1][1](True)
    assert completed == [True]


def test_daemon_as_new_dialog_is_local_not_gated(monkeypatch):
    window = _MutationWindow()
    created, _original = _patch_dialog(monkeypatch)

    window.show_connection_dialog(
        connection=SimpleNamespace(nickname="demo", connection_id="demo"),
        as_new=True,
    )

    dialog = created[0]
    assert dialog.source == "local"
    assert dialog.loading is False
    assert window.client_bridge.calls == []


def test_daemon_edit_dialog_uses_daemon_snapshot_flow(monkeypatch):
    window = _MutationWindow()
    window.client.editor = SimpleNamespace(generation=7, nickname="demo")
    created, _original = _patch_dialog(monkeypatch)

    window.show_connection_dialog(
        connection=SimpleNamespace(nickname="demo", connection_id="demo"),
    )

    dialog = created[0]
    assert dialog.source == "daemon"
    assert dialog.loading is True
    assert len(window.client_bridge.calls) == 1
    operation, success, _failure = window.client_bridge.calls[0]
    success(operation())
    assert dialog._daemon_generation == 7
    assert dialog._daemon_editor_loaded is True


def test_daemon_editor_submit_runtime_error_retried_with_replacement_bridge(
    monkeypatch,
):
    from sshpilot.window import GLib

    window = _MutationWindow()
    window.client.editor = SimpleNamespace(generation=3)
    dialog = _EditorDialog()
    scheduled = []
    monkeypatch.setattr(GLib, "timeout_add", lambda _ms, cb: scheduled.append(cb))

    class _RaisingBridge:
        def submit(self, *_args, **_kwargs):
            raise RuntimeError("bridge shutting down")

    window.client_bridge = _RaisingBridge()

    dialog.set_daemon_editor_loading()
    window._fetch_daemon_editor_generation(dialog, SimpleNamespace(nickname="demo"))

    # A submit() RuntimeError is transport churn: retryable, so a retry is
    # scheduled rather than terminal failure.
    assert len(scheduled) == 1
    assert dialog._editor_load_failed is False

    new_bridge = _ControlledBridge()
    window.client_bridge = new_bridge
    scheduled[0]()

    assert len(new_bridge.calls) == 1
    retry_operation, retry_success, _retry_failure = new_bridge.calls[0]
    retry_success(retry_operation())
    assert dialog._daemon_generation == 3
    assert dialog._daemon_editor_loaded is True


def test_daemon_editor_terminal_failure_offers_retry_that_works(monkeypatch):
    from sshpilot.window import GLib

    window = _MutationWindow()
    error = SshPilotError(
        ErrorCode.TRANSPORT_CLOSED,
        "The daemon transport closed unexpectedly",
        retryable=True,
    )
    window.client.editor = error
    dialog = _EditorDialog()

    def _run_now(_ms, cb):
        cb()

    monkeypatch.setattr(GLib, "timeout_add", _run_now)

    _operation, _success, failure = _run_editor_fetch(window, dialog)
    for _ in range(4):
        failure(error)

    # Terminal failure: Save off AND a Retry/Close error is offered.
    assert dialog._editor_load_failed is True
    assert getattr(dialog, "load_error_shown", False) is True
    on_retry = dialog.load_error_on_retry
    assert callable(on_retry)

    # The Retry action re-runs the load against the now-available daemon.
    before = len(window.client_bridge.calls)
    window.client.editor = SimpleNamespace(generation=11)
    on_retry()

    assert len(window.client_bridge.calls) == before + 1
    retry_operation, retry_success, _retry_failure = window.client_bridge.calls[-1]
    retry_success(retry_operation())
    assert dialog._daemon_generation == 11
    assert dialog._daemon_editor_loaded is True
    assert dialog._editor_load_failed is False


def test_plugin_edit_dialog_gates_save_until_hydrate(monkeypatch):
    """Plugin edits must reuse the daemon loading gate (Save off until fields arrive)."""
    window = _MutationWindow()
    window.client.editor = SimpleNamespace(
        nickname="board",
        hostname="",
        host="board",
        port=22,
        protocol="serial",
        plugin_data={"device": "/dev/ttyUSB0", "baud": "9600"},
        generation=0,
    )
    created, _original = _patch_dialog(monkeypatch)

    window.show_connection_dialog(
        connection=SimpleNamespace(
            nickname="board",
            connection_id="board",
            protocol="serial",
        ),
    )

    dialog = created[0]
    assert dialog.source == "daemon"
    assert dialog.loading is True
    assert dialog._daemon_editor_loaded is False
    assert len(window.client_bridge.calls) == 1

    operation, success, _failure = window.client_bridge.calls[0]
    success(operation())

    assert dialog._daemon_editor_loaded is True
    assert dialog.load_calls == 1
    assert dialog.connection is not None
    assert dialog.connection.data.get("device") == "/dev/ttyUSB0"


def test_plugin_hydrate_ignores_late_callback_after_close():
    window = _MutationWindow()
    window.client.editor = SimpleNamespace(
        nickname="board",
        hostname="",
        host="board",
        port=22,
        protocol="serial",
        plugin_data={"device": "/dev/ttyUSB0"},
    )
    dialog = _EditorDialog(source="daemon")
    dialog.set_daemon_editor_loading = lambda: None
    dialog.set_daemon_editor_loaded = lambda generation: setattr(
        dialog, "_daemon_editor_loaded", True
    ) or setattr(dialog, "_daemon_generation", generation)
    dialog.load_connection_data = lambda: setattr(
        dialog, "load_calls", getattr(dialog, "load_calls", 0) + 1
    )
    dialog.show_daemon_editor_load_error = lambda on_retry=None: None

    window._hydrate_plugin_connection_editor(
        dialog,
        SimpleNamespace(nickname="board", connection_id="board", protocol="serial"),
    )
    assert len(window.client_bridge.calls) == 1
    _operation, success, _failure = window.client_bridge.calls[0]

    # Simulate dialog close before the fetch returns.
    for signal, handler in dialog.handlers:
        if signal in ("closed", "destroy"):
            handler(dialog)
            break

    success(window.client.get_connection("board"))
    assert getattr(dialog, "load_calls", 0) == 0
    assert dialog._daemon_editor_loaded is False


def test_plugin_hydrate_failure_keeps_save_disabled():
    window = _MutationWindow()
    dialog = _EditorDialog(source="daemon")
    dialog.load_error_shown = False

    def _show_error(on_retry=None):
        dialog.load_error_shown = True
        dialog.load_error_on_retry = on_retry

    dialog.show_daemon_editor_load_error = _show_error
    dialog.set_daemon_editor_loading()

    window._hydrate_plugin_connection_editor(
        dialog,
        SimpleNamespace(nickname="board", connection_id="board", protocol="serial"),
    )
    _operation, _success, failure = window.client_bridge.calls[0]
    failure(SshPilotError(ErrorCode.TRANSPORT_CLOSED, "closed"))

    assert dialog._editor_load_failed is True
    assert dialog._daemon_editor_loaded is False
    assert dialog.load_error_shown is True


def test_plugin_hydrate_without_transport_reports_instead_of_raising():
    """The daemon-unavailable case must land in the failed state, not escape.

    Retry is offered precisely because the daemon was unavailable, so it can
    fire while it still is.  Letting the missing bridge raise would leave the
    dialog stuck in ``loading`` with Save disabled and no error or Retry.
    """
    window = _MutationWindow()
    window.client_bridge = None
    window.client = None
    assert not window._daemon_ready()

    dialog = _EditorDialog(source="daemon")
    dialog.load_error_shown = False

    def _show_error(on_retry=None):
        dialog.load_error_shown = True
        dialog.load_error_on_retry = on_retry

    dialog.show_daemon_editor_load_error = _show_error
    dialog.set_daemon_editor_loading()

    window._hydrate_plugin_connection_editor(
        dialog,
        SimpleNamespace(nickname="board", connection_id="board", protocol="serial"),
    )

    assert dialog._editor_load_failed is True
    assert dialog._daemon_editor_loaded is False
    assert dialog.load_error_shown is True
    assert callable(dialog.load_error_on_retry)


def test_plugin_editor_retry_while_daemon_still_down_stays_recoverable():
    """Pressing Retry against a still-unavailable daemon must not wedge Save."""
    window = _MutationWindow()
    window.client_bridge = None
    window.client = None

    dialog = _EditorDialog(source="daemon")

    def _show_error(on_retry=None):
        dialog.load_error_on_retry = on_retry

    dialog.show_daemon_editor_load_error = _show_error
    dialog.set_daemon_editor_loading()
    window._hydrate_plugin_connection_editor(
        dialog,
        SimpleNamespace(nickname="board", connection_id="board", protocol="serial"),
    )

    # The daemon is still down when the user presses Retry.
    dialog.load_error_on_retry()

    assert dialog._editor_load_failed is True
    assert dialog._daemon_editor_loaded is False
    assert callable(dialog.load_error_on_retry)


def test_plugin_editor_dialog_opens_failed_when_daemon_unavailable(monkeypatch):
    """Opening a plugin editor with no daemon shows the error, not a blank form."""
    window = _MutationWindow()
    window.client_bridge = None
    window.client = None
    created, _original = _patch_dialog(monkeypatch)

    window.show_connection_dialog(
        connection=SimpleNamespace(
            nickname="board", connection_id="board", protocol="serial"
        ),
    )

    dialog = created[0]
    assert dialog.source == "daemon"
    assert dialog._daemon_editor_loaded is False
    assert dialog._editor_load_failed is True
    assert dialog.load_error_shown is True


def test_plugin_hydrate_keeps_live_connection_for_row_refresh(monkeypatch):
    """The sidebar keys rows by the live record, not the daemon DTO adapter."""
    window = _MutationWindow()
    window.client.editor = SimpleNamespace(
        nickname="board",
        hostname="",
        host="board",
        port=22,
        protocol="serial",
        plugin_data={"device": "/dev/ttyUSB0"},
        generation=0,
    )
    created, _original = _patch_dialog(monkeypatch)
    live = SimpleNamespace(nickname="board", connection_id="board", protocol="serial")

    window.show_connection_dialog(connection=live)

    dialog = created[0]
    operation, success, _failure = window.client_bridge.calls[0]
    success(operation())

    assert dialog.connection is not live
    assert dialog.connection.data.get("device") == "/dev/ttyUSB0"
    assert dialog._plugin_source_connection is live


def test_ssh_editor_retry_while_daemon_still_down_stays_recoverable(monkeypatch):
    """Retry against a still-unavailable daemon must report, not wedge.

    ``_retry_daemon_editor_load`` puts the dialog back into ``loading`` before
    re-fetching, so a loader that bailed out early on an unavailable daemon
    left Save disabled with no error and no Retry — unrecoverable without
    reopening the editor.
    """
    from sshpilot.window import GLib

    def _run_now(_ms, cb):
        cb()

    monkeypatch.setattr(GLib, "timeout_add", _run_now)

    window = _MutationWindow()
    window.client_bridge = None
    window.client = None
    assert not window._daemon_ready()

    dialog = _EditorDialog()
    dialog.load_error_shown = False

    def _show_error(on_retry=None):
        dialog.load_error_shown = True
        dialog.load_error_on_retry = on_retry

    dialog.show_daemon_editor_load_error = _show_error

    dialog.set_daemon_editor_loading()
    window._fetch_daemon_editor_generation(dialog, SimpleNamespace(nickname="demo"))

    # An absent transport exhausts the retry loop and then reports.
    assert dialog._editor_load_failed is True
    assert dialog.load_error_shown is True
    assert callable(dialog.load_error_on_retry)

    # Pressing Retry while the daemon is still down must end the same way,
    # never leaving the dialog stuck in the loading state.
    dialog.load_error_shown = False
    dialog.load_error_on_retry()

    assert dialog._editor_load_failed is True
    assert dialog._daemon_editor_loaded is False
    assert dialog.load_error_shown is True

    # And once the daemon returns, Retry recovers.
    window.client_bridge = _ControlledBridge()
    window.client = _Client()
    window.client.editor = SimpleNamespace(generation=5)
    dialog.load_error_on_retry()

    operation, success, _failure = window.client_bridge.calls[-1]
    success(operation())
    assert dialog._daemon_editor_loaded is True
    assert dialog._daemon_generation == 5
    assert dialog._editor_load_failed is False


def test_ssh_editor_dialog_opens_recoverable_when_daemon_unavailable(monkeypatch):
    """Opening an SSH editor with no daemon must still offer a working Retry."""
    from sshpilot.window import GLib

    monkeypatch.setattr(GLib, "timeout_add", lambda _ms, cb: cb())

    window = _MutationWindow()
    window.client_bridge = None
    window.client = None
    created, _original = _patch_dialog(monkeypatch)

    window.show_connection_dialog(connection=SimpleNamespace(nickname="demo"))

    dialog = created[0]
    assert dialog.source == "daemon"
    assert dialog._daemon_editor_loaded is False
    assert dialog._editor_load_failed is True
    assert dialog.load_error_shown is True
    assert callable(dialog.load_error_on_retry)


# -- login profile link applied around the save ----------------------------------

class _ProfileClient(_Client):
    def __init__(self):
        super().__init__()
        self.assignments = []

    def assign_login_profile(self, request):
        self.assignments.append((request.connection_ids, request.mode, request.profile_id))
        return True


def test_profile_link_is_applied_after_the_config_save_commits():
    from sshpilot.api.models.login_profiles import LoginProfileLinkMode

    window = _MutationWindow()
    window.client = _ProfileClient()
    dialog = _daemon_save_dialog(_daemon_generation=7)
    dialog._login_profile_change = (LoginProfileLinkMode.EXPLICIT, "lp-aaaaaaaaaaaaaaaa")
    completed = []
    data = _basic_data(nickname="demo", hostname="demo.example", __changed_fields=("hostname",))

    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: completed.append((ok, kwargs))
    )
    operation, success, _failure = window.client_bridge.calls[0]
    operation()
    assert window.client.assignments == []  # nothing before the config write
    success(SimpleNamespace(connection_id="demo", generation=8, nickname="demo"))

    assign_op, assign_ok, _assign_err = window.client_bridge.calls[1]
    assign_ok(assign_op())
    assert window.client.assignments == [
        (("demo",), LoginProfileLinkMode.EXPLICIT, "lp-aaaaaaaaaaaaaaaa")
    ]
    assert completed[0][0] is True
    assert dialog._login_profile_applied is True


def test_unlinking_runs_before_the_config_write():
    window = _MutationWindow()
    window.client = _ProfileClient()
    dialog = _daemon_save_dialog(_daemon_generation=7)
    dialog._login_profile_change = (None, None)
    order = []
    original_update = window.client.update_connection

    def _update(connection_id, request):
        order.append("update")
        return original_update(connection_id, request)

    window.client.update_connection = _update
    original_assign = window.client.assign_login_profile

    def _assign(request):
        order.append("unlink")
        return original_assign(request)

    window.client.assign_login_profile = _assign
    completed = []
    data = _basic_data(nickname="demo", hostname="demo.example", __changed_fields=("hostname",))
    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: completed.append(ok)
    )
    operation, success, _failure = window.client_bridge.calls[0]
    success(operation())

    assert order == ["unlink", "update"]
    assert window.client.assignments == [(("demo",), None, None)]
    assert completed == [True]
    assert len(window.client_bridge.calls) == 1  # no second assignment


def test_failed_profile_link_still_completes_the_save_with_a_warning():
    from sshpilot.api.models.login_profiles import LoginProfileLinkMode

    window = _MutationWindow()
    window.client = _ProfileClient()
    dialog = _daemon_save_dialog(_daemon_generation=7)
    dialog._login_profile_change = (LoginProfileLinkMode.INHERIT, None)
    completed = []
    data = _basic_data(nickname="demo", hostname="demo.example", __changed_fields=("hostname",))
    window._save_connection_via_client(
        dialog, data, lambda ok, *args, **kwargs: completed.append((ok, kwargs))
    )
    operation, success, _failure = window.client_bridge.calls[0]
    operation()
    success(SimpleNamespace(connection_id="demo", generation=8, nickname="demo"))
    _op, _ok, assign_err = window.client_bridge.calls[1]
    assign_err(RuntimeError("boom"))

    assert completed[0][0] is True
    assert "login profile" in completed[0][1]["meta_error"]


def test_plugin_meta_keeps_the_port_knock_and_its_mode():
    """The dialog offers the knock half to telnet/mosh/rdp. The plugin save
    must persist every pre-connection key, not a hand-kept subset of them."""
    from sshpilot.api.models.pre_command import PRE_COMMAND_METADATA_KEYS

    calls = []
    window = SimpleNamespace(
        client=SimpleNamespace(
            update_connection_metadata=lambda nickname, values: calls.append(
                (nickname, values)
            )
        )
    )
    meta = {
        "tags": ["lab"],
        "wol_mac": "",
        "pre_command": "",
        "pre_command_knock": "7000 8000 9000",
        "pre_command_mode": "knock",
        "pre_command_timeout": 10,
        "pre_command_abort": False,
    }

    MainWindow._apply_saved_connection_meta(window, "router", meta)

    [(nickname, values)] = calls
    assert nickname == "router"
    assert values["pre_command_knock"] == "7000 8000 9000"
    assert values["pre_command_mode"] == "knock"
    assert set(PRE_COMMAND_METADATA_KEYS) <= set(values)


class _DeferredBridge:
    """Queues work the way GtkClientBridge does: nothing runs on submit."""

    def __init__(self):
        self.pending = []

    def submit(self, operation, *, on_success, on_error, on_discard=None):
        self.pending.append((operation, on_success, on_error))

    def run(self):
        operation, on_success, on_error = self.pending.pop(0)
        try:
            result = operation()
        except Exception as error:
            on_error(error)
        else:
            on_success(result)


def _plugin_save_window(services):
    calls = []
    window = SimpleNamespace(
        client_bridge=_DeferredBridge(),
        plugin_connection_services=services,
        client=SimpleNamespace(
            update_connection_metadata=lambda nickname, values: calls.append(
                ("meta", nickname)
            )
        ),
        rebuild_connection_list=lambda: calls.append("rebuild"),
        _error_dialog=lambda *args: calls.append("error_dialog"),
        toast_overlay=None,
    )
    window._apply_saved_connection_meta = (
        MainWindow._apply_saved_connection_meta.__get__(window)
    )
    return window, calls


def test_a_plugin_save_never_calls_the_daemon_on_the_main_loop():
    """Creating a telnet connection is a daemon round trip. Like the SSH save,
    it runs on the client bridge; the dialog completes from the main loop."""
    calls = []
    services = SimpleNamespace(
        add_connection_from_data=lambda data: calls.append(("create", data["nickname"])) or True
    )
    window, ui = _plugin_save_window(services)
    dialog = SimpleNamespace(is_editing=False, connection=None)
    done = []

    MainWindow._on_plugin_connection_saved(
        window, dialog, {"nickname": "lab", "protocol": "telnet"},
        done.append, {"tags": ["x"]},
    )

    assert calls == [] and ui == [] and done == []
    window.client_bridge.run()
    assert calls == [("create", "lab")]
    assert ui == [("meta", "lab"), "rebuild"]
    assert done == [True]


def test_a_plugin_save_whose_metadata_failed_is_not_a_success():
    """The dialog gets the failure (so it stays open and connects nothing),
    and the retry updates the created connection instead of adding another."""
    calls = []
    created = SimpleNamespace(id="lab", nickname="lab", protocol="telnet")
    services = SimpleNamespace(
        add_connection_from_data=lambda data: calls.append("create") or created,
        update_connection=lambda old, data: calls.append(("update", old.nickname)) or True,
    )
    window, _ui = _plugin_save_window(services)
    window._rows_for_connection = lambda _connection: []
    window.connection_manager = SimpleNamespace(get_metadata=lambda _n: {})
    store = window.client.update_connection_metadata

    def refuse(*_args):
        raise RuntimeError("metadata refused")

    window.client.update_connection_metadata = refuse
    dialog = SimpleNamespace(is_editing=False, connection=None)

    def adopt(connection):
        dialog.connection = connection
        dialog.is_editing = True

    dialog.adopt_created_connection = adopt
    done = []

    def save():
        MainWindow._on_plugin_connection_saved(
            window, dialog, {"nickname": "lab", "protocol": "telnet"},
            lambda *args: done.append(args), {"tags": ["x"]},
        )
        window.client_bridge.run()

    save()
    ok, _result, meta_error = done[0]
    assert ok is False and meta_error

    window.client.update_connection_metadata = store
    save()
    assert calls == ["create", ("update", "lab")]
    assert done[1] == (True,)


def test_a_failed_plugin_save_reports_from_the_main_loop():
    def fail(_data):
        raise RuntimeError("daemon gone")

    window, ui = _plugin_save_window(SimpleNamespace(add_connection_from_data=fail))
    done = []

    MainWindow._on_plugin_connection_saved(
        window, SimpleNamespace(is_editing=False, connection=None),
        {"nickname": "lab", "protocol": "telnet"}, done.append, None,
    )
    window.client_bridge.run()

    assert done == [False]
    assert ui == ["error_dialog"]


class _RecordingController:
    def __init__(self):
        self.client = _GroupClient()
        self.runs = []

    def run(self, operation, *, on_success, on_error, refresh_after=True):
        self.runs.append(operation)
        on_success(operation())

    def run_sequence(self, steps, *, on_success, on_error):
        raise AssertionError("ungrouping must not run one step per connection")


class _GroupClient:
    def __init__(self):
        self.calls = []

    def move_connections(self, request):
        self.calls.append(("move_connections", request))
        return True

    def assign_connection_to_group(self, connection_id, group_id):
        self.calls.append(("assign_connection_to_group", connection_id, group_id))
        return True


def _ungroup_window(memberships):
    controller = _RecordingController()
    window = SimpleNamespace(
        group_manager=SimpleNamespace(
            controller=controller,
            get_connection_groups=lambda nickname: list(memberships.get(nickname, [])),
        ),
        _context_menu_row=None,
        rebuilds=0,
    )
    window.rebuild_connection_list = lambda: setattr(
        window, "rebuilds", window.rebuilds + 1
    )
    window._simple_dialog = lambda *args: (_ for _ in ()).throw(AssertionError(args))
    return window, controller


def test_ungrouping_a_selection_is_one_move_request():
    window, controller = _ungroup_window({"a": ["g1"], "b": ["g2", "g3"], "c": []})
    selection = [SimpleNamespace(nickname=name) for name in ("a", "b", "c")]
    window._get_target_connections = lambda prefer_context=False: selection

    MainWindow.on_move_to_ungrouped_action(window, None)

    assert len(controller.runs) == 1
    ((name, request),) = controller.client.calls
    assert name == "move_connections"
    # "c" is already ungrouped and keeps its place.
    assert request.connection_ids == ("a", "b")
    assert request.target_group_id is None
    assert request.mode.value == "exclusive"
    assert window.rebuilds == 1


def test_ungrouping_one_connection_keeps_the_single_assignment():
    window, controller = _ungroup_window({"a": ["g1"]})
    window._get_target_connections = (
        lambda prefer_context=False: [SimpleNamespace(nickname="a")]
    )

    MainWindow.on_move_to_ungrouped_action(window, None)

    assert controller.client.calls == [("assign_connection_to_group", "a", "")]


def test_projection_rebuild_does_nothing_once_the_window_is_quitting(monkeypatch):
    queued, run_idle = _capture_idle(monkeypatch)
    window = _ProjectionWindow()
    manager = SimpleNamespace(connections=())

    window.on_projection_reset(manager, None)
    window._is_quitting = True
    run_idle()

    assert window.rebuilds == 0
    assert window.focus_calls == 0
    assert window._projection_rebuild_pending is False


# ---------------------------------------------------------------------------
# Read-only SSH config (#1373: NixOS Home Manager links into /nix/store)
# ---------------------------------------------------------------------------


class _ReadOnlyAwareDialog(_FakeDialog):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.config_read_only = None
        self.config_unavailable = None

    def set_config_read_only(self, read_only, unavailable=False):
        self.config_read_only = read_only
        self.config_unavailable = unavailable


def _patch_read_only_dialog(monkeypatch):
    from sshpilot import connection_dialog as connection_dialog_module

    created = []

    class _Patched(_ReadOnlyAwareDialog):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(connection_dialog_module, "ConnectionDialog", _Patched)
    return created


def _read_only_body():
    from sshpilot.gtk.ssh_config_access_messages import read_only_body

    return read_only_body()


def test_edit_of_read_only_connection_opens_view_only(monkeypatch):
    window = _MutationWindow()
    window.client.editor = SimpleNamespace(generation=3, nickname="demo")
    created = _patch_read_only_dialog(monkeypatch)

    window.show_connection_dialog(
        connection=SimpleNamespace(
            nickname="demo", connection_id="demo", config_read_only=True
        ),
    )

    assert created[0].config_read_only is True
    assert created[0].presented is True


def test_edit_of_writable_connection_is_not_gated(monkeypatch):
    window = _MutationWindow()
    window.client.editor = SimpleNamespace(generation=3, nickname="demo")
    created = _patch_read_only_dialog(monkeypatch)

    window.show_connection_dialog(
        connection=SimpleNamespace(nickname="demo", connection_id="demo"),
    )

    assert created[0].config_read_only is None


def test_new_connection_follows_the_root_config_state(monkeypatch):
    window = _MutationWindow()
    window.connection_manager.snapshot = lambda: SimpleNamespace(
        ssh_config_read_only=True
    )
    created = _patch_read_only_dialog(monkeypatch)

    window.show_connection_dialog(connection=None)
    window.show_connection_dialog(
        connection=SimpleNamespace(
            nickname="demo", connection_id="demo", config_read_only=False
        ),
        as_new=True,
    )

    assert [dialog.config_read_only for dialog in created] == [True, True]


def test_save_rejected_as_read_only_explains_why():
    window = _MutationWindow()
    completed = []
    data = _basic_data(
        __save_completion=lambda ok, result=None, meta_error=None: completed.append(
            (ok, meta_error)
        )
    )
    window.on_connection_saved(SimpleNamespace(is_editing=False, connection=None), data)
    _operation, _success, failure = window.client_bridge.calls[0]

    failure(SshPilotError(ErrorCode.SSH_CONFIG_READ_ONLY, "read-only"))

    assert completed == [(False, _read_only_body())]


def test_delete_of_read_only_connection_explains_instead_of_confirming():
    class _DeleteWindow(_MutationWindow):
        _prompt_delete_connections = MainWindow._prompt_delete_connections

    window = _DeleteWindow()
    connections = _two_connections()
    connections[1].config_read_only = True

    window._prompt_delete_connections(connections)

    from sshpilot.gtk.ssh_config_access_messages import read_only_heading

    assert window.errors == [(read_only_heading(), _read_only_body())]
    assert window.client_bridge.calls == []


def test_delete_rejected_as_read_only_explains_why():
    window = _MutationWindow()
    connections = _two_connections()

    window._delete_connections_via_client(connections)
    _operation, _success, failure = window.client_bridge.calls[0]
    failure(SshPilotError(ErrorCode.SSH_CONFIG_READ_ONLY, "read-only"))

    assert [message for _title, message in window.errors] == [_read_only_body()]


def test_dialog_blocks_save_only_while_ssh_is_selected():
    from sshpilot.connection_dialog import ConnectionDialog

    class _Dialog:
        _config_read_only_active = ConnectionDialog._config_read_only_active
        _sync_config_read_only_ui = ConnectionDialog._sync_config_read_only_ui
        _refresh_save_sensitivity = ConnectionDialog._refresh_save_sensitivity
        set_config_read_only = ConnectionDialog.set_config_read_only

        def __init__(self):
            self.protocol = "ssh"
            self.validation_results = {}
            self.revealed = None
            self.sensitive = None
            dialog = self

            class _Banner:
                def set_revealed(self, value):
                    dialog.revealed = value

            class _Button:
                def set_sensitive(self, value):
                    dialog.sensitive = value

            self._read_only_banner = _Banner()
            self._save_buttons = [_Button()]

        def _selected_protocol_id(self):
            return self.protocol

        def is_daemon_editor(self):
            return False

    dialog = _Dialog()
    dialog.set_config_read_only(True)
    assert (dialog.revealed, dialog.sensitive) == (True, False)

    # A plugin protocol (docker, serial, ...) saves to the daemon's own
    # state, which a read-only SSH config does not affect.
    dialog.protocol = "docker"
    dialog._sync_config_read_only_ui()
    assert (dialog.revealed, dialog.sensitive) == (False, True)

    # While the SSH config can't be read the daemon refuses every change,
    # so every protocol is view-only.
    dialog.set_config_read_only(True, unavailable=True)
    assert (dialog.revealed, dialog.sensitive) == (True, False)


def test_editor_is_view_only_for_any_protocol_while_config_is_unreadable(monkeypatch):
    window = _MutationWindow()
    window._ssh_config_unavailable = ("permission_denied", "/home/me/.ssh")
    window.connection_manager.snapshot = lambda: SimpleNamespace(
        ssh_config_read_only=True
    )
    created = _patch_read_only_dialog(monkeypatch)

    window.show_connection_dialog(connection=None)

    assert (created[0].config_read_only, created[0].config_unavailable) == (True, True)


def test_unreadable_config_explains_a_refused_save_without_blaming_home_manager():
    from sshpilot.gtk.ssh_config_access_messages import read_only_body

    window = _MutationWindow()
    window._ssh_config_unavailable = ("sandbox_hidden", "/home/me/.ssh")
    completed = []
    data = _basic_data(
        __save_completion=lambda ok, result=None, meta_error=None: completed.append(
            (ok, meta_error)
        )
    )
    window.on_connection_saved(SimpleNamespace(is_editing=False, connection=None), data)
    _operation, _success, failure = window.client_bridge.calls[0]

    failure(SshPilotError(ErrorCode.SSH_CONFIG_READ_ONLY, "read-only"))

    assert completed == [(False, read_only_body(True))]
    assert "Home Manager" not in read_only_body(True)


def test_main_window_explains_a_linked_config_it_cannot_see(monkeypatch):
    from sshpilot.gtk import ssh_config_access_messages as messages
    from sshpilot.platform import detect

    class _Widget:
        def __init__(self):
            self.visible = None
            self.revealed = None
            self.title = None

        def set_visible(self, value):
            self.visible = value

        def set_revealed(self, value):
            self.revealed = value

        def set_title(self, value):
            self.title = value

    class _NoticeWindow:
        _sync_ssh_config_link_notice = MainWindow._sync_ssh_config_link_notice

    window = _NoticeWindow()
    window.ssh_config_banner_container = _Widget()
    window.ssh_config_link_banner = _Widget()
    state = {"reason": "dangling_link", "path": "/nix/store/abc-hm/.ssh/config"}
    manager = SimpleNamespace(
        snapshot=lambda: SimpleNamespace(
            ssh_config_unavailable=state["reason"],
            ssh_config_unavailable_path=state["path"],
        )
    )
    monkeypatch.setattr(detect, "is_flatpak", lambda: True)

    window._sync_ssh_config_link_notice(manager)
    banner = window.ssh_config_link_banner
    assert (banner.revealed, window.ssh_config_banner_container.visible) == (True, True)
    assert banner.title == messages.unavailable_banner_title("dangling_link", True)
    assert "Flatpak sandbox can't follow" in banner.title
    assert window._ssh_config_unavailable == ("dangling_link", state["path"])

    # A locked ~/.ssh reuses the same notice with its own wording.
    state.update(reason="permission_denied", path="/home/me/.ssh")
    window._sync_ssh_config_link_notice(manager)
    assert banner.title == messages.unavailable_banner_title("permission_denied", True)
    assert "isn't allowed" in banner.title

    # Access granted and SSH Pilot restarted: the next snapshot has no reason.
    state.update(reason=None, path="")
    window._sync_ssh_config_link_notice(manager)
    assert (banner.revealed, window.ssh_config_banner_container.visible) == (False, False)


def test_flatpak_details_offer_the_read_only_override_for_the_nix_store():
    from pathlib import Path

    from sshpilot.gtk.ssh_config_access_messages import (
        fix_command,
        flatpak_override_command,
        unavailable_details_body,
    )

    command = flatpak_override_command(
        Path("/nix/store/bkl8yxnzx2ish3fjgrkn89k29zcpmzhn-home-manager-files/.ssh/config")
    )
    assert command.startswith("flatpak override --user --filesystem=/nix/store:ro ")
    target = "/nix/store/x/.ssh/config"
    assert fix_command("dangling_link", target, True) == flatpak_override_command(target)
    body = unavailable_details_body("dangling_link", target, True)
    assert flatpak_override_command(target) in body and target in body
    # Outside the Flatpak a dangling link is just broken: no command.
    assert fix_command("dangling_link", target, False) == ""


def test_access_details_offer_a_fix_only_where_one_is_safe(monkeypatch):
    from sshpilot.gtk.ssh_config_access_messages import (
        fix_command,
        unavailable_details_body,
    )

    monkeypatch.setenv("HOME", "/home/me")
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    # The Flatpak's own ~/.ssh permission was removed: restore it.
    assert fix_command("sandbox_hidden", "/home/me/.ssh", True) == (
        "flatpak override --user --filesystem=~/.ssh:create io.github.mfat.sshpilot"
    )
    # A refused ~/.ssh or a file in it can be given back to the user.
    assert fix_command("permission_denied", "/home/me/.ssh", False) == (
        'sudo chown -R "$USER": /home/me/.ssh && chmod 700 /home/me/.ssh'
    )
    assert fix_command("permission_denied", "/home/me/.ssh/config", False) == (
        'sudo chown "$USER": /home/me/.ssh/config && chmod 600 /home/me/.ssh/config'
    )
    # Never a recursive chown of a home directory or a system folder.
    assert fix_command("permission_denied", "/home/me", False) == ""
    assert fix_command("permission_denied", "/srv", False) == ""
    body = unavailable_details_body("permission_denied", "/home/me", False)
    assert "/home/me" in body and "AppArmor" in body and "chown" not in body
    # An unreadable include or a parse error has nothing to run.
    assert fix_command("unreadable", "/home/me/.ssh/extra", True) == ""
    assert fix_command("invalid", "/home/me/.ssh/config", True) == ""
    for reason in ("unreadable", "invalid", "sandbox_hidden"):
        assert "/home/me/.ssh" in unavailable_details_body(reason, "/home/me/.ssh", True)


def test_window_and_daemon_log_give_the_same_flatpak_command():
    from sshpilot.core.connections import ssh_config_store as core_side
    from sshpilot.gtk import ssh_config_access_messages as gtk_side

    for target in (
        "/nix/store/bkl8-home-manager-files/.ssh/config",
        "/home/me/dotfiles/ssh/config",
        "/home/me/my dotfiles/config",
    ):
        assert gtk_side.flatpak_override_command(target) == (
            core_side.flatpak_override_command(target)
        )


def _unlink_save(client, changed_fields=()):
    from sshpilot.api.models.login_profiles import LoginProfileLinkMode

    window = _MutationWindow()
    window.client = client
    dialog = _daemon_save_dialog(_daemon_generation=7)
    dialog._login_profile_change = (None, None)
    dialog.saved_login_profile_link = lambda: (
        LoginProfileLinkMode.EXPLICIT, "lp-aaaaaaaaaaaaaaaa")
    completed = []
    window._save_connection_via_client(
        dialog,
        _basic_data(nickname="demo", hostname="demo.example",
                    __changed_fields=changed_fields),
        lambda ok, *args, **kwargs: completed.append(ok),
    )
    return window, dialog, completed


def test_unlinking_as_the_only_change_is_sent():
    window, dialog, completed = _unlink_save(_ProfileClient())
    operation, success, _failure = window.client_bridge.calls[0]
    assert completed == []
    success(operation())
    assert window.client.assignments == [(("demo",), None, None)]
    assert completed == [True] and dialog._login_profile_applied is True
    assert len(window.client_bridge.calls) == 1


def test_a_failed_edit_puts_the_unlinked_profile_back():
    import pytest

    from sshpilot.api.models.login_profiles import LoginProfileLinkMode

    client = _ProfileClient()

    def _refuse(_connection_id, _request):
        raise RuntimeError("stale")

    client.update_connection = _refuse
    window, dialog, completed = _unlink_save(client, ("hostname",))
    operation, _success, failure = window.client_bridge.calls[0]
    with pytest.raises(RuntimeError) as caught:
        operation()
    failure(caught.value)
    assert client.assignments == [
        (("demo",), None, None),
        (("demo",), LoginProfileLinkMode.EXPLICIT, "lp-aaaaaaaaaaaaaaaa"),
    ]
    assert completed == [False] and dialog._login_profile_applied is False
