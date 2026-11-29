"""Real-GTK coverage for the experimental daemon terminal widget."""

import os
import sys
import time

import pytest

from tests._gui_harness import requires_gui

Gtk, _Adw, _Gio, _GLib = requires_gui()

try:
    import gi

    gi.require_version("Vte", "3.91")
    from gi.repository import Vte  # noqa: F401
except Exception as error:  # pragma: no cover - environment dependent
    pytest.skip(f"VTE unavailable: {error}", allow_module_level=True)

pytestmark = pytest.mark.gui


def _find_button(widget, label):
    if isinstance(widget, Gtk.Button) and widget.get_label() == label:
        return widget
    child = widget.get_first_child()
    while child is not None:
        found = _find_button(child, label)
        if found is not None:
            return found
        child = child.get_next_sibling()
    return None


def _pump_until(gui, predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        gui.pump(10)
        if predicate():
            return True
    return False


def test_daemon_terminal_streams_without_blocking_gtk(gui, tmp_path):
    from sshpilot.core.connection_application_service import ConnectionApplicationService
    from sshpilot.api import DaemonClient
    from sshpilot.api.models import (
        ConfirmationPrompt,
        InteractionState,
        InteractionType,
    )
    from sshpilot.daemon import DaemonServer
    from sshpilot.daemon.pty_runner import PtySessionProcessRunner
    from sshpilot.daemon.session_runtime import SessionRuntime
    from sshpilot.daemon_terminal_widget import DaemonTerminalWidget
    from sshpilot.gtk_client_bridge import GtkClientBridge

    script = (
        "import os,tty;tty.setraw(0);"
        "os.write(1,b'READY\\n');"
        "data=os.read(0,1);os.write(1,b'ECHO:'+data)"
    )
    runner = PtySessionProcessRunner(
        lambda _spec: (
            (sys.executable, "-u", "-c", script),
            {"PATH": os.environ.get("PATH", "")},
        )
    )
    from tests.helpers.fake_connection_repository import _record, make_test_repository

    repository = make_test_repository(
        _record("TerminalTest", hostname="terminal.test", username="tester")
    )
    socket_path = tmp_path / "runtime" / "sshpilotd.sock"
    socket_path.parent.mkdir(mode=0o700)
    server = DaemonServer(
        lambda: ConnectionApplicationService(repository, client_name="sshpilotd"),
        socket_path=socket_path,
        session_runtime_factory=lambda core: SessionRuntime(
            core,
            runner=runner,
        ),
    )
    server.start_in_thread()
    client = DaemonClient(socket_path=socket_path)
    bridge = GtkClientBridge()
    widget = DaemonTerminalWidget(
        client,
        bridge,
        client.list_connections()[0].id,
    )
    window = Gtk.Window()
    window.set_child(widget)
    window.present()
    widget.start()
    try:
        heartbeat = []
        _GLib.idle_add(lambda: heartbeat.append(True) and False)
        # Output streams in while GTK keeps running its idle callbacks. Both
        # are awaited: the first bytes can land before the first idle runs.
        assert _pump_until(
            gui,
            lambda: widget.received_bytes >= len(b"READY\n") and bool(heartbeat),
        )
        assert widget._controller.tab_state.session_id is not None
        assert client.threads_alive()["reader"]
        # A prompt for this session reaches the terminal's own dialogs and its
        # answer gets back to the daemon. A yes/no confirmation: password
        # prompts go through the shared password dialog, covered by
        # tests/gui/test_phase14_auth_dialogs.py.
        interaction = server._interaction_broker.create(
            session_id=widget._controller.tab_state.session_id,
            connection_id=widget._controller.tab_state.connection_id,
            interaction_type=InteractionType.CONFIRMATION,
            prompt=ConfirmationPrompt(text="Continue the terminal test?"),
        )
        assert _pump_until(
            gui,
            lambda: interaction.id in widget._interaction_dialogs._dialogs,
        )
        dialog = widget._interaction_dialogs._dialogs[interaction.id]
        # Press the real button, so libadwaita runs its own response path.
        yes_button = _find_button(dialog, "Yes")
        assert yes_button is not None, "the confirmation has no Yes button"
        yes_button.emit("clicked")
        assert _pump_until(
            gui,
            lambda: server._interaction_broker.get(
                interaction.id,
                client._client_id,
            ).state
            is InteractionState.ANSWERED,
        )
        result = server._interaction_broker.wait_for_result(interaction.id)
        assert result is not None
        assert bytes(result.secret or b"") == b"yes"
        result.clear()
        before = widget.received_bytes
        widget._on_commit(widget._terminal, "x", 1)
        assert _pump_until(gui, lambda: widget.received_bytes > before)
        widget._on_size_changed(widget._terminal)
    finally:
        widget.close()
        window.close()
        bridge.shutdown()
        client.close()
        server.shutdown()
        assert server.wait_stopped()
        runner.close()
