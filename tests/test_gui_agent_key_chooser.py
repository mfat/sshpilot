"""Adding a key from the "In agent" tab of the key chooser (issue #1455).

The real connection dialog, its SSH Keys "Add" button, the real chooser and a
real ssh-agent: checking an agent key and pressing Add must put an identity
file on the host whose public key is that agent key. A key that left the
agent in the meantime must say so instead of closing silently.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.helpers.real_ssh_agent import start_real_agent
from tests.test_gui_auth_section_widgets import gtk_fixture  # noqa: F401 - fixture
from tests.test_gui_connection_dialog_overrides import _Manager, _pump

pytestmark = pytest.mark.gui


@pytest.fixture
def agent(tmp_path):
    agent, stop = start_real_agent(tmp_path / "agent", comments=("work laptop key",))
    if agent is None:
        pytest.skip("OpenSSH agent tools are not installed")
    yield agent
    stop()


def _client_with_agent(agent, pins):
    """The editor rig's client plus the daemon's real agent-key service."""
    from sshpilot.core.identity_service import IdentityStateService
    from sshpilot.daemon.identity_service import DaemonIdentityService
    from sshpilot.daemon.key_service import DaemonKeyService
    from sshpilot.daemon.operation_runtime import OperationRuntime
    from tests.editor_answer_rig import RealConfigClient

    client = RealConfigClient("Host web\n    HostName web.example.com\n")
    identity = DaemonIdentityService(
        IdentityStateService(client.folder / "identity.json", environ=agent.environ),
        DaemonKeyService(lambda scope: client.folder / "keys"),
        OperationRuntime(),
        popen=subprocess.Popen,
        environ=agent.environ,
        agent_key_dir=pins,
    )
    client.list_agent_keys = identity.list_agent_keys
    client.pin_agent_key = identity.pin_agent_key
    client.identity = identity
    return client


def _dialog(client):
    from gi.repository import Gtk

    from sshpilot.connection_dialog import ConnectionDialog
    from sshpilot.connection_model import Connection
    from sshpilot.plugins.loader import ensure_builtin_protocols

    ensure_builtin_protocols()
    parent = Gtk.Window()
    parent.connection_manager = _Manager()
    parent._daemon_ready = lambda: True
    parent.client = client
    connection = Connection({
        "nickname": "web", "host": "web", "hostname": "web.example.com",
        "__authored_directives": ("hostname",),
    })
    dialog = ConnectionDialog(
        parent, connection=connection, connection_manager=parent.connection_manager
    )
    blank = dialog.auth_policy.policy
    _pump(lambda: dialog.auth_policy.policy is not blank)
    assert dialog.auth_policy.policy is not blank, "the connection never loaded"
    return parent, dialog


def _toplevels(kind):
    from gi.repository import Gtk

    return [w for w in Gtk.Window.list_toplevels() if isinstance(w, kind) and w.get_visible()]


def _walk(widget):
    child = widget.get_first_child()
    while child is not None:
        yield child
        yield from _walk(child)
        child = child.get_next_sibling()


def _open_chooser(dialog):
    from sshpilot.connection_dialog import KeyChooserDialog

    add_button = dialog.key_editor._add_rows[0]._add_button
    add_button.emit("clicked")
    _pump(lambda: _toplevels(KeyChooserDialog))
    choosers = _toplevels(KeyChooserDialog)
    assert len(choosers) == 1, "Add did not open the key chooser"
    return choosers[0]


def _check_agent_row(chooser, title):
    from gi.repository import Adw, Gtk

    chooser.stack.set_visible_child_name("agent")
    page = chooser.stack.get_child_by_name("agent")
    row = next(
        w for w in _walk(page)
        if isinstance(w, Adw.ActionRow) and w.get_title() == title
    )
    check = next(w for w in _walk(row) if isinstance(w, Gtk.CheckButton))
    check.set_active(True)
    assert chooser.add_btn.get_sensitive()


def _close(*windows):
    for window in windows:
        if window.get_mapped() or window.get_visible():
            window.destroy()
    _pump(lambda: False, seconds=0.1)


def test_agent_key_add_puts_its_public_key_on_the_host(gtk, tmp_path, agent):
    from sshpilot.connection_dialog import KeyChooserDialog

    pins = tmp_path / "config dir" / "agent_keys"
    parent, dialog = _dialog(_client_with_agent(agent, pins))
    try:
        assert dialog.key_editor.get_paths() == []
        chooser = _open_chooser(dialog)
        _check_agent_row(chooser, "work laptop key")
        chooser.add_btn.emit("clicked")
        _pump(lambda: not _toplevels(KeyChooserDialog))

        paths = dialog.key_editor.get_paths()
        assert len(paths) == 1, f"the agent key was not added: {paths}"
        pinned = Path(paths[0])
        assert pinned.parent == pins
        line, fingerprint = agent.keys["work laptop key"]
        assert pinned.read_text() == line + "\n"
        assert subprocess.run(
            ["ssh-keygen", "-lf", str(pinned)], capture_output=True, text=True,
            check=True,
        ).stdout.split()[1] == fingerprint
        # What the dialog would save for the host.
        assert dialog._collect_identity_files() == [str(pinned)]

        # Choosing it again does not add a second line.
        chooser = _open_chooser(dialog)
        _check_agent_row(chooser, "work laptop key")
        chooser.add_btn.emit("clicked")
        _pump(lambda: not _toplevels(KeyChooserDialog))
        assert dialog.key_editor.get_paths() == [str(pinned)]
    finally:
        _close(dialog, parent)


def test_agent_key_gone_from_agent_says_so(gtk, tmp_path, agent):
    from gi.repository import Adw

    from sshpilot.connection_dialog import KeyChooserDialog

    client = _client_with_agent(agent, tmp_path / "pins")
    parent, dialog = _dialog(client)
    try:
        chooser = _open_chooser(dialog)
        _check_agent_row(chooser, "work laptop key")
        # The user removes the key from the agent while the chooser is open.
        subprocess.run(["ssh-add", "-D"], env=agent.environ, check=True,
                       capture_output=True)
        before = set(_toplevels(Adw.MessageDialog))
        chooser.add_btn.emit("clicked")
        _pump(lambda: set(_toplevels(Adw.MessageDialog)) - before)

        assert dialog.key_editor.get_paths() == []
        assert not _toplevels(KeyChooserDialog)
        errors = list(set(_toplevels(Adw.MessageDialog)) - before)
        assert len(errors) == 1, "no error was shown"
        assert errors[0].get_body() == "This key is no longer loaded in the SSH agent."
        assert not (tmp_path / "pins").exists()
        _close(*errors)
    finally:
        _close(dialog, parent)
