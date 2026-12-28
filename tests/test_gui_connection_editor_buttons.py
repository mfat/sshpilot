"""Every button of the connection editor does what it says, through the real app.

``test_gui_connection_editor_contracts.py`` holds the editor's *value*
controls to a contract; a button holds no value, so nothing noticed one that
did nothing. Here each is pressed the way a click does (its own ``clicked``)
and its effect is read back from the editor, the store or the window it opens.

``test_every_editor_button_is_accounted_for`` walks the live widget tree and
fails on a button that is neither pressed here nor in ``COVERED_ELSEWHERE``.
"""
from __future__ import annotations

import pytest

from tests.test_gui_connection_editor_contracts import (  # noqa: F401
    TESTS_DIR,
    _block,
    _host,
    _open,
    root_fixture,
)
from tests.test_gui_editor_openssh_roundtrip import _editors, _find, _save
from tests.waiting import pump_for, pump_until

pytestmark = pytest.mark.gui

RICH_HOST = (
    "IdentityFile ~/.ssh/id_x",
    "CertificateFile ~/.ssh/id_x-cert.pub",
    "LocalForward 8080 intranet:80",
    "ProxyJump first-hop",
)


# -- finding and pressing ----------------------------------------------------

def _text(widget):
    for getter in ("get_tooltip_text", "get_label", "get_icon_name"):
        try:
            text = getattr(widget, getter)()
        except Exception:
            continue
        if text:
            return text
    child = widget.get_child() if hasattr(widget, "get_child") else None
    return child.get_label() if hasattr(child, "get_label") else ""


def _walk(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from _walk(child)
        child = child.get_next_sibling()


def _buttons(root_widget, text=None):
    from gi.repository import Gtk

    return [w for w in _walk(root_widget)
            if type(w) is Gtk.Button and (text is None or _text(w) == text)]


def _press(root_widget, text):
    found = _buttons(root_widget, text)
    assert found, f"no button {text!r}; there are {sorted(map(_text, _buttons(root_widget)))}"
    found[0].emit("clicked")


def _windows():
    from gi.repository import Gtk

    return [w for w in Gtk.Window.list_toplevels() if w.get_visible()]


def _opened_by(action, label):
    # The windows themselves, held: a freed wrapper's id() is given out again,
    # and a window that was already there then counts as the new one.
    before = _windows()
    action()
    assert pump_until(lambda: [w for w in _windows() if w not in before]), (
        f"{label} opened nothing"
    )
    return next(w for w in _windows() if w not in before)


def _close(window):
    """Close it and wait: a message still closing is a window to the next test."""
    window.close()
    assert pump_until(lambda: window not in _windows()), "a window did not close"


def _popover(dialog):
    from gi.repository import Gtk

    assert pump_until(lambda: [w for w in _walk(dialog)
                          if isinstance(w, Gtk.Popover) and w.get_visible()])
    return next(w for w in _walk(dialog) if isinstance(w, Gtk.Popover) and w.get_visible())


def _rows(popover, attr):
    from gi.repository import Gtk

    box = next(w for w in _walk(popover) if isinstance(w, Gtk.ListBox))
    return box, {getattr(getattr(w, attr), "nickname", getattr(w, attr)): w
                 for w in _walk(box) if hasattr(w, attr)}


@pytest.fixture
def editor(gui, root):
    return _open(gui, _host(root, gui, RICH_HOST))


# -- one test per button -----------------------------------------------------

@pytest.mark.parametrize("button, row", [
    ("Browse for provider library", "pkcs11_provider_row"),
    ("Browse for agent socket", "identity_agent_path_row"),
])
def test_browse_fills_the_field_beside_it(editor, monkeypatch, tmp_path, button, row):
    from gi.repository import Gio, Gtk

    chosen = tmp_path / "chosen"
    chosen.write_text("x")
    monkeypatch.setattr(Gtk.FileDialog, "open",
                        lambda self, parent, cancel, done, *a: done(self, None))
    monkeypatch.setattr(Gtk.FileDialog, "open_finish",
                        lambda self, _result: Gio.File.new_for_path(str(chosen)))
    fields = {}
    for found in _buttons(editor, button):
        before = {k: v.get_text() for k, v in vars(editor).items()
                  if hasattr(v, "get_text") and hasattr(v, "get_title")}
        found.emit("clicked")
        pump_for(0.2)
        changed = [k for k, old in before.items() if getattr(editor, k).get_text() != old]
        assert len(changed) == 1, f"{button} changed {changed}"
        fields[changed[0]] = getattr(editor, changed[0]).get_text()
    assert len(fields) == len(_buttons(editor, button)), "two buttons fill one field"
    assert set(fields.values()) == {str(chosen)}


def test_removing_a_key_and_a_certificate_removes_their_lines(gui, root, editor):
    name = editor.nickname_row.get_text()
    for owner in (editor.key_editor, editor.cert_editor):
        assert len(owner.get_paths()) == 1
        _press(owner, "Remove")
        assert owner.get_paths() == []
    _save(editor)
    assert pump_until(lambda: not [line for line in _block(root, name) if "File" in line])


def test_add_offers_keys(editor):
    window = _opened_by(
        lambda: editor.key_editor._add_buttons[0].emit("clicked")
        if editor.key_editor._add_buttons
        else editor.key_editor._add_rows[0]._add_button.emit("clicked"),
        "Add key",
    )
    _close(window)


def test_show_password_reveals_and_hides(editor):
    from gi.repository import Gtk

    editor.password_row.set_text("visible?")
    toggle = next(w for w in _walk(editor.password_row)
                  if isinstance(w, Gtk.Button) and _text(w) in ("Show Password", "Hide Password"))

    def shown():
        return next(w for w in _walk(editor.password_row)
                    if isinstance(w, Gtk.Text)).get_visibility()
    assert not shown()
    toggle.emit("clicked")
    assert shown()
    toggle.emit("clicked")
    assert not shown()


def test_jump_host_picker_lists_only_ssh_hosts_and_appends(gui, root, editor):
    from sshpilot.api.models.connections import (
        CreateConnectionRequest,
        DeleteConnectionRequest,
    )

    client = gui.window.client
    client.create_connection(CreateConnectionRequest(
        nickname="picker-rdp", hostname="192.0.2.9", username="", port=3389, protocol="rdp"))
    root.write_text(root.read_text() + "\nHost picker-hop\n    HostName 192.0.2.8\n")
    try:
        assert pump_until(lambda: _find(gui.window, "picker-hop") and _find(gui.window, "picker-rdp"))
        _press(editor, "Pick from inventory")
        box, rows = _rows(_popover(editor), "_conn")
        assert "picker-hop" in rows and "picker-rdp" not in rows
        assert editor.nickname_row.get_text() not in rows
        box.emit("row-activated", rows["picker-hop"])
        assert editor.proxy_jump_row.get_text() == "first-hop,picker-hop"
    finally:
        client.delete_connection(DeleteConnectionRequest(connection_id="picker-rdp"))


def test_the_cross_on_a_jump_host_removes_that_hop(gui, root):
    name = _host(root, gui, ("ProxyJump first-hop,second-hop,third-hop",))
    editor = _open(gui, name)

    def crosses():
        return _buttons(editor, "Remove this jump host")
    assert pump_until(lambda: len(crosses()) == 3)
    crosses()[1].emit("clicked")
    # Removed from an idle callback, and the strip is drawn again without it.
    assert pump_until(lambda: editor.proxy_jump_row.get_text() == "first-hop,third-hop"), (
        editor.proxy_jump_row.get_text()
    )
    assert pump_until(lambda: len(crosses()) == 2)
    crosses()[0].emit("clicked")
    assert pump_until(lambda: editor.proxy_jump_row.get_text() == "third-hop")
    _save(editor)
    assert pump_until(lambda: "ProxyJump third-hop" in _block(root, name)), _block(root, name)


def test_tag_picker_adds_a_tag_once(gui, root, editor):
    from sshpilot.api.models.connections import UpdateConnectionMetadataRequest

    other = "tagged-host"
    root.write_text(root.read_text() + f"\nHost {other}\n    HostName 192.0.2.7\n")
    assert pump_until(lambda: _find(gui.window, other))
    client = gui.window.client
    try:
        client.update_connection_metadata(other, {"tags": ["prod"]})
    except TypeError:
        client.update_connection_metadata(
            UpdateConnectionMetadataRequest(connection_id=other, values={"tags": ["prod"]}))
    assert pump_until(lambda: "prod" in editor._tag_candidates())
    for _ in range(2):
        _press(editor, "Pick from existing tags")
        popover = _popover(editor)
        box, rows = _rows(popover, "_tag")
        box.emit("row-activated", rows["prod"])
        assert editor.tags_row.get_text() == "prod"
        assert pump_until(lambda: not popover.get_visible())


# Forwarding rules: add, edit, refuse, delete --------------------------------

def _rule_rows(window):
    from gi.repository import Adw

    rows = {w.get_title(): w for w in _walk(window) if isinstance(w, Adw.EntryRow)}
    kind = next(w for w in _walk(window) if isinstance(w, Adw.ComboRow))
    return kind, rows


RULES = {
    0: ({"Local Port": "9001", "Target Host": "db.lan", "Target Port": "5432"},
        "LocalForward localhost:9001 db.lan:5432"),
    1: ({"Remote port": "9002", "Destination host": "127.0.0.1", "Destination port": "22"},
        "RemoteForward 9002 127.0.0.1:22"),
    2: ({"Local port": "9003"}, "DynamicForward localhost:9003"),
    3: ({"Remote port": "9004"}, "RemoteForward 9004"),
}


@pytest.mark.parametrize("kind", RULES, ids=["local", "remote", "dynamic", "remote socks"])
def test_add_rule_writes_its_line(gui, root, kind):
    name = _host(root, gui)
    editor = _open(gui, name)
    window = _opened_by(
        lambda: _press(editor, "Add a new port forwarding rule"), "Add rule")
    combo, _rows_before = _rule_rows(window)
    combo.set_selected(kind)
    values, line = RULES[kind]
    _combo, rows = _rule_rows(window)
    for title, value in values.items():
        rows[title].set_text(value)
    _press(window, "Save")
    assert pump_until(lambda: not window.get_visible()), "the rule was not accepted"
    _save(editor)
    assert pump_until(lambda: line in _block(root, name)), _block(root, name)


def test_edit_rule_changes_it_and_cancel_does_not(gui, root, editor):
    name = editor.nickname_row.get_text()
    window = _opened_by(lambda: _press(editor, "Edit Rule"), "Edit Rule")
    _kind, rows = _rule_rows(window)
    assert rows["Target Host"].get_text() == "intranet"
    rows["Target Host"].set_text("cancelled")
    _press(window, "Cancel")
    assert editor.forwarding_rules[0]["remote_host"] == "intranet"

    window = _opened_by(lambda: _press(editor, "Edit Rule"), "Edit Rule")
    _kind, rows = _rule_rows(window)
    rows["Target Host"].set_text("changed")
    _press(window, "Save")
    _save(editor)
    assert pump_until(lambda: "LocalForward 8080 changed:80" in _block(root, name))


@pytest.mark.parametrize("address", ["${DB}", "a b", "fe80::1%eth0"])
def test_a_rule_the_save_would_refuse_is_refused_in_its_editor(editor, address):
    window = _opened_by(lambda: _press(editor, "Edit Rule"), "Edit Rule")
    _kind, rows = _rule_rows(window)
    rows["Target Host"].set_text(address)
    message = _opened_by(lambda: _press(window, "Save"), "a refused rule")
    assert "address" in message.get_body()
    assert window.get_visible()
    assert editor.forwarding_rules[0]["remote_host"] == "intranet"
    _close(message)
    _close(window)


def test_delete_rule_removes_its_line(gui, root, editor):
    name = editor.nickname_row.get_text()
    _press(editor, "Delete Rule")
    assert editor.forwarding_rules == []
    _save(editor)
    assert pump_until(lambda: not [x for x in _block(root, name) if "Forward" in x])


def test_port_information_opens(editor):
    _close(_opened_by(lambda: _press(
        editor, "View information about currently used ports and potential conflicts"),
        "Port information"))


# Commands and Wake-on-LAN ---------------------------------------------------

@pytest.mark.parametrize("command, says", [("echo it-ran", "it-ran"), ("", "Enter a command")])
def test_pre_connect_test_runs_what_is_typed(editor, command, says):
    editor.pre_command_command_radio.set_active(True)
    editor.pre_command_view.get_buffer().set_text(command)
    _press(editor, "Test")
    assert pump_until(lambda: says in (editor._pre_command_result.get_text() or "")), (
        editor._pre_command_result.get_text()
    )
    assert editor.pre_command_test_button.get_sensitive()


def test_detect_mac_fills_the_address(editor, monkeypatch):
    from sshpilot import connection_dialog_field_helpers as helpers

    asked = []
    monkeypatch.setattr(helpers.wol, "get_mac_from_arp",
                        lambda host, **kw: asked.append(host) or "02:00:00:00:00:01")
    _press(editor, "Detect MAC")
    assert pump_until(lambda: editor.wol_mac_row.get_text() == "02:00:00:00:00:01")
    assert asked == ["192.0.2.30"]


# The window's own buttons ---------------------------------------------------

def test_advanced_configuration_and_profiles_open_over_the_editor(editor):
    for label, action in (
        ("Advanced Configuration", lambda: editor.advanced_config_button.emit("activated")),
        ("Login profiles", lambda: _press(editor, "Manage Profiles…")),
    ):
        window = _opened_by(action, label)
        if hasattr(window, "get_body"):
            pytest.fail(f"{label}: the app says {window.get_heading()!r}: {window.get_body()!r}")
        # The editor is modal: what it opens is its child, or in a window
        # group of its own, or it could not be used.
        assert window.get_transient_for() is editor or (
            window.get_group() is not editor.get_group()
        ), f"{label} cannot be used while the editor is open"
        _close(window)


@pytest.mark.parametrize("typed", ["one two", "web-*"])
def test_names_the_editor_cannot_save_move_to_advanced_configuration(
    gui, root, typed, monkeypatch
):
    opened = []
    real = gui.window.open_advanced_config
    monkeypatch.setattr(gui.window, "open_advanced_config",
                        lambda **kw: opened.append((kw, real(**kw))) or opened[-1][1])
    _host(root, gui)  # the store has a configuration to open
    before = set(map(id, _editors()))
    gui.window.on_add_connection_clicked(None)
    assert pump_until(lambda: [d for d in _editors() if id(d) not in before])
    dialog = next(d for d in _editors() if id(d) not in before)
    assert not dialog.host_line_offer_row.get_visible()
    dialog.nickname_row.set_text(typed)
    dialog.hostname_row.set_text("192.0.2.77")
    assert pump_until(lambda: dialog.host_line_offer_row.get_visible())
    written = root.read_text()
    _press(dialog, "Open Advanced Configuration")
    assert pump_until(lambda: not dialog.get_visible()), "the editor stayed open"
    [(request, view)] = opened
    assert view is not None
    host_line, options = request["new_block"]
    assert host_line == typed
    assert ("HostName", "192.0.2.77") in [tuple(option) for option in options]
    assert root.read_text() == written, "nothing is written before Advanced Configuration saves"


def test_save_writes_the_change_and_closes(gui, root, editor):
    name = editor.nickname_row.get_text()
    editor.hostname_row.set_text("192.0.2.98")
    assert pump_until(editor.effective_settled)
    _press(editor, "Save")
    assert pump_until(lambda: not editor.get_visible()), "Save did not complete"
    assert pump_until(lambda: "HostName 192.0.2.98" in _block(root, name)), _block(root, name)


def test_cancel_saves_nothing(gui, root, editor):
    name = editor.nickname_row.get_text()
    before = _block(root, name)
    editor.hostname_row.set_text("192.0.2.99")
    _press(editor, "Cancel")
    assert pump_until(lambda: not editor.get_visible())
    assert _block(root, name) == before
    reopened = _open(gui, name)
    assert reopened.hostname_row.get_text() == "192.0.2.30"


# -- the inventory guard -----------------------------------------------------

PRESSED_HERE = {
    "Browse for provider library", "Browse for agent socket", "Remove", "Pick from inventory",
    "Pick from existing tags", "Add a new port forwarding rule", "Edit Rule", "Delete Rule",
    "View information about currently used ports and potential conflicts", "Test",
    "Remove this jump host", "Detect MAC", "Open Advanced Configuration", "Manage Profiles…",
    "Save", "Cancel", "Show Password", "Hide Password",
}
# Pressed in another file: it has to emit a click itself, a test that calls the
# handler would stay green with the button disconnected.
COVERED_ELSEWHERE = {
    "Use authentication order set by OpenSSH configuration":
        ("test_gui_connection_editor_contracts.py", 'reset_button.emit("clicked")'),
    "Check": ("gui/test_connection_dialog_login_check.py",
              'accepted_methods_button.emit("clicked")'),
}
# Drawn by GTK or libadwaita themselves: the hidden "apply" of every entry
# row, the steppers of a spin row, the window and navigation controls.
TOOLKIT = {"Apply", "value-decrease-symbolic", "value-increase-symbolic",
           "window-close-symbolic", "go-previous-symbolic", "window-minimize-symbolic",
           "window-maximize-symbolic"}


def test_every_editor_button_is_accounted_for(editor):
    for text, (filename, click) in COVERED_ELSEWHERE.items():
        assert click in (TESTS_DIR / filename).read_text(), f"{filename} does not press {text!r}"
    adds = {id(b) for owner in (editor.key_editor, editor.cert_editor)
            for b in (*owner._add_buttons, *(r._add_button for r in owner._add_rows))}
    unknown = sorted({
        _text(b) or f"(unnamed, {b.get_parent()})" for b in _buttons(editor)
        if id(b) not in adds and _text(b) not in PRESSED_HERE | TOOLKIT | set(COVERED_ELSEWHERE)
    })
    assert not unknown, f"editor buttons no test presses: {unknown}"
    assert not _editors() == []
