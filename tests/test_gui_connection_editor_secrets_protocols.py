"""The editor controls the SSH contracts cannot cover, through the real app.

``test_gui_connection_editor_contracts.py`` compares the saved ``Host`` block
with ``ssh -G``. Three controls have no line there, and each was a listed gap:

* the password field -- what is stored, and under which host, user and port;
* the protocol choice, with every field of every built-in protocol;
* the group choice.

Each test drives the live editor, saves through the daemon and opens the
editor again, as a user checking their own change would.

Needs a Secret Service: ``scripts/run-gui-tests.sh`` provides a mock one.
"""
from __future__ import annotations

import itertools

import pytest

from tests.test_gui_connection_editor_contracts import (  # noqa: F401
    _block,
    _open,
    root_fixture,
)
from tests.test_gui_editor_openssh_roundtrip import _editors, _find, _save
from tests.waiting import pump_for, pump_until

pytestmark = pytest.mark.gui

_names = itertools.count()


def _password(gui, name):
    """The login password the daemon would answer ssh's question with."""
    from sshpilot.api.errors import SshPilotError

    try:
        return bytes(gui.window.client.reveal_connection_password(name)).decode()
    except SshPilotError:
        return None


def _messages():
    """What any open message says (the dialog's errors open one)."""
    from gi.repository import Adw, Gtk

    found = []
    for window in Gtk.Window.list_toplevels():
        if isinstance(window, Adw.MessageDialog) and window.get_visible():
            found.append(f"{window.get_heading()}: {window.get_body()}")
            window.close()
    return found


def _closed(dialog):
    assert pump_until(lambda: not dialog.get_visible()), (
        f"Save did not finish; the app says: {_messages() or 'nothing'}"
    )


def _ssh_host(root, gui, *lines):
    name = f"secret{next(_names)}"
    body = "".join(f"    {line}\n" for line in lines)
    root.write_text(root.read_text() + f"\nHost {name}\n{body}" if root.exists()
                    else f"Host {name}\n{body}")
    assert pump_until(lambda: _find(gui.window, name) is not None)
    return name


def _set_password(gui, name, password):
    dialog = _open(gui, name)
    dialog.password_row.set_text(password)
    _save(dialog)
    _closed(dialog)


def _open_with_password(gui, name, password):
    dialog = _open(gui, name)
    assert pump_until(lambda: dialog.password_row.get_text() == password), (
        "the editor does not show the saved password"
    )
    return dialog


# -- the password field ------------------------------------------------------

@pytest.mark.parametrize("port", [None, 2222], ids=["port 22", "port 2222"])
def test_password_is_saved_shown_replaced_and_cleared(gui, root, port):
    lines = ["HostName 192.0.2.40", "User alice"] + ([f"Port {port}"] if port else [])
    name = _ssh_host(root, gui, *lines)
    before = _block(root, name)

    _set_password(gui, name, "first-pw")
    assert _password(gui, name) == "first-pw"
    assert "first-pw" not in root.read_text()

    dialog = _open_with_password(gui, name, "first-pw")
    dialog.password_row.set_text("second-pw")
    _save(dialog)
    _closed(dialog)
    assert _password(gui, name) == "second-pw"

    dialog = _open_with_password(gui, name, "second-pw")
    dialog.password_row.set_text("")
    _save(dialog)
    _closed(dialog)
    assert not _password(gui, name)
    assert _block(root, name) == before, "a password edit changed the Host block"


EDITS = {
    "port 22 to 2222": (None, lambda d: d.port_row.set_text("2222")),
    "port 2222 to 22": (2222, lambda d: d.port_row.set_text("22")),
    "port 2222 to 2223": (2222, lambda d: d.port_row.set_text("2223")),
    "host": (None, lambda d: d.hostname_row.set_text("192.0.2.42")),
    "user": (None, lambda d: d.username_row.set_text("bob")),
    "an unrelated setting": (2222, lambda d: d.x11_row.set_active(True)),
}


@pytest.mark.parametrize("edit", EDITS, ids=list(EDITS))
def test_editing_the_connection_keeps_the_password_its_field_shows(gui, root, edit):
    """A saved password is filed under host, user and port; an edit that moved
    one of them left it behind, and the next login asked for it again."""
    port, change = EDITS[edit]
    lines = ["HostName 192.0.2.41", "User alice"] + ([f"Port {port}"] if port else [])
    name = _ssh_host(root, gui, *lines)
    _set_password(gui, name, "kept-pw")

    dialog = _open_with_password(gui, name, "kept-pw")
    change(dialog)
    _save(dialog)
    _closed(dialog)
    assert pump_until(lambda: _password(gui, name) == "kept-pw"), "the password was lost"
    _open_with_password(gui, name, "kept-pw")
    _set_password(gui, name, "")


def test_two_servers_on_one_address_keep_their_own_passwords(gui, root):
    one = _ssh_host(root, gui, "HostName 192.0.2.43", "User alice")
    two = _ssh_host(root, gui, "HostName 192.0.2.43", "User alice", "Port 2222")
    _set_password(gui, one, "pw-one")
    _set_password(gui, two, "pw-two")
    assert (_password(gui, one), _password(gui, two)) == ("pw-one", "pw-two")
    _set_password(gui, one, "")
    assert (_password(gui, one) or None, _password(gui, two)) == (None, "pw-two")
    _set_password(gui, two, "")


# -- every field of every built-in protocol ----------------------------------

PROTOCOLS = ("telnet", "mosh", "serial", "docker", "k8s", "rdp")

# Fields whose value has to make sense to the backend's own validation.
VALUES = {
    "host": "192.0.2.50", "device": "/dev/ttyUSB7", "baud": "9600",
    "mosh_port": "60000:60010", "server_path": "/opt/bin/mosh-server",
    "extra_ssh_opts": "-o Compression=yes", "extra_rdp_args": "/network:auto",
    "size": "1600x900", "docker_host": "tcp://192.0.2.51:2375",
    "workdir": "/srv/app", "gateway": "gw.example:443", "logfile": "~/serial.log",
}


# Docker takes a context or a daemon host, never both.
LEFT_ALONE = {("docker", "docker_context")}


def _changed_value(spec):
    """A valid value that is not the field's default."""
    if spec.kind == "int":
        return 4022
    if spec.kind == "switch":
        return not bool(spec.default)
    if spec.kind == "choice":
        return next(v for v, _label in reversed(spec.choices) if v != spec.default)
    if spec.kind == "file":
        return "/tmp/chosen-file"
    return VALUES.get(spec.key, f"my-{spec.key.replace('_', '-')}")


def _new_dialog(gui):
    before = set(map(id, _editors()))
    gui.window.on_add_connection_clicked(None)
    assert pump_until(lambda: [d for d in _editors() if id(d) not in before])
    return next(d for d in _editors() if id(d) not in before)


def _choose_protocol(dialog, protocol):
    for index in range(dialog.protocol_row.get_model().get_n_items()):
        dialog.protocol_row.set_selected(index)
        pump_for(0.05)
        backend = dialog._selected_protocol_backend()
        if backend is not None and backend.protocol_id == protocol:
            return
    offered = [b.protocol_id for b in dialog._protocol_backends]
    pytest.fail(f"the protocol choice offers {offered}, not {protocol}")


def _shown(dialog):
    return {key: getter() for key, (_spec, _row, getter, _setter)
            in dialog._plugin_field_widgets.items()}


def _open_plugin(gui, name):
    before = set(map(id, _editors()))
    gui.window.show_connection_dialog(_find(gui.window, name))
    assert pump_until(lambda: [d for d in _editors() if id(d) not in before])
    dialog = next(d for d in _editors() if id(d) not in before)
    # Saving earlier is refused ("Connection is still loading").
    assert pump_until(lambda: getattr(dialog, "_daemon_editor_loaded", False))
    return dialog


def test_every_offered_protocol_is_covered_here(gui, root):
    dialog = _new_dialog(gui)
    assert {b.protocol_id for b in dialog._protocol_backends} == {"ssh", *PROTOCOLS}


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_every_protocol_field_saves_and_reopens(gui, root, protocol):
    client = gui.window.client
    known = {str(c.id) for c in client.list_connections()}
    dialog = _new_dialog(gui)
    _choose_protocol(dialog, protocol)
    fields = dict(dialog._plugin_field_widgets)
    assert fields, f"{protocol} shows no fields"
    defaults = _shown(dialog)
    wanted = {
        key: defaults[key] if (protocol, key) in LEFT_ALONE else _changed_value(spec)
        for key, (spec, *_rest) in fields.items()
    }
    for key, (_spec, _row, getter, setter) in fields.items():
        setter(wanted[key] or "")
        assert (getter() or "") == (wanted[key] or ""), f"{key} did not take the value"
    dialog.on_save_clicked()
    _closed(dialog)
    created = {str(c.id) for c in client.list_connections()} - known
    assert len(created) == 1
    name = created.pop()
    try:
        assert client.get_connection(name).protocol == protocol
        reopened = _open_plugin(gui, name)
        assert pump_until(lambda: _shown(reopened) == wanted), (
            {k: (v, _shown(reopened)[k]) for k, v in wanted.items()
             if _shown(reopened)[k] != v}
        )
        # Back to the defaults (a required field keeps its value).
        back = {key: wanted[key] if spec.required else defaults[key]
                for key, (spec, *_rest) in fields.items()}
        for key, (_spec, _row, _getter, setter) in reopened._plugin_field_widgets.items():
            setter(back[key] if back[key] is not None else "")
        reopened.on_save_clicked()
        _closed(reopened)
        again = _open_plugin(gui, name)
        pump_for(1)
        assert _shown(again) == back
        again.close()
    finally:
        from sshpilot.api.models.connections import DeleteConnectionRequest

        client.delete_connection(DeleteConnectionRequest(connection_id=name))


@pytest.mark.parametrize("protocol", ["rdp", "mosh"])
def test_a_moved_protocol_connection_keeps_its_password(gui, root, protocol):
    client = gui.window.client
    known = {str(c.id) for c in client.list_connections()}
    dialog = _new_dialog(gui)
    _choose_protocol(dialog, protocol)
    for key, value in (("host", "192.0.2.60"), ("username", "carol"),
                       ("password", "desk-pw")):
        dialog._plugin_field_widgets[key][3](value)
    dialog.on_save_clicked()
    _closed(dialog)
    name = ({str(c.id) for c in client.list_connections()} - known).pop()
    try:
        for key, value in (("port", 4001), ("port", 4002), ("host", "192.0.2.61"),
                           ("username", "dave")):
            dialog = _open_plugin(gui, name)
            assert pump_until(lambda: _shown(dialog)["password"] == "desk-pw"), key
            dialog._plugin_field_widgets[key][3](value)
            dialog.on_save_clicked()
            _closed(dialog)
            assert _password(gui, name) == "desk-pw", f"lost after changing {key}"
    finally:
        from sshpilot.api.models.connections import DeleteConnectionRequest

        client.delete_connection(DeleteConnectionRequest(connection_id=name))


# -- the group choice --------------------------------------------------------

def _group_of(gui, name):
    snapshot = gui.window.client.get_connection_store_snapshot()
    return next((g.name for g in snapshot.groups if name in map(str, g.connection_ids)), None)


def _pick_group(dialog, name):
    model = dialog.group_row.get_model()
    titles = [model.get_string(i) for i in range(model.get_n_items())]
    index = next(i for i, title in enumerate(titles) if title.strip().endswith(name))
    dialog.group_row.set_selected(index)


def test_the_group_choice_moves_the_connection_and_back(gui, root):
    client = gui.window.client
    client.create_group("Contract group")
    name = _ssh_host(root, gui, "HostName 192.0.2.70")
    before = _block(root, name)
    manager = gui.window.group_manager
    assert pump_until(lambda: any(g.get("name") == "Contract group"
                             for g in manager.groups.values()))

    dialog = _open(gui, name)
    ungrouped = dialog.group_row.get_selected()
    _pick_group(dialog, "Contract group")
    _save(dialog)
    _closed(dialog)
    assert pump_until(lambda: _group_of(gui, name) == "Contract group")

    dialog = _open(gui, name)
    item = dialog.group_row.get_selected_item()
    assert item.get_string().strip().endswith("Contract group")
    dialog.group_row.set_selected(ungrouped)
    _save(dialog)
    _closed(dialog)
    assert pump_until(lambda: _group_of(gui, name) is None)
    assert _block(root, name) == before
