"""Save and Connect in the real connection dialog.

Save is a split button whose arrow offers Save and Connect; that saves the
same way Save does, with the choice recorded, and reports the finished save
(``save-finished``) right before the dialog closes.
"""
from __future__ import annotations

import pytest

from tests.test_gui_auth_section_widgets import gtk_fixture  # noqa: F401 - fixture
from tests.test_gui_connection_dialog_overrides import _dialog, _parent
from tests.waiting import pump_for, pump_until

pytestmark = pytest.mark.gui


def _menu_items(model):
    items = []
    for index in range(model.get_n_items()):
        section = model.get_item_link(index, "section")
        if section is not None:
            items.extend(_menu_items(section))
            continue
        label = model.get_item_attribute_value(index, "label", None)
        action = model.get_item_attribute_value(index, "action", None)
        items.append((label.get_string(), action.get_string()))
    return items


def _save_through(dialog, trigger):
    """Run *trigger*, answer the save as the window would, and return what
    the dialog reported: (connect flag at save time, save-finished seen)."""
    seen = {"saved": None, "finished": False}

    def on_saved(dlg, data, metadata, secret_plan, request):
        seen["saved"] = dlg.connect_after_save
        request.claim()
        dlg._saved_connection_id = data["nickname"]
        request.complete(True)

    def on_finished(dlg):
        seen["finished"] = True

    dialog.connect("connection-saved", on_saved)
    dialog.connect("save-finished", on_finished)
    dialog.hostname_row.set_text("web.example.com")
    pump_until(lambda: dialog.save_button.get_sensitive())
    trigger()
    pump_until(lambda: seen["finished"])
    return seen


def test_save_button_offers_save_and_connect(gtk):
    from gi.repository import Adw

    dialog = _dialog()
    assert isinstance(dialog.save_button, Adw.SplitButton)
    assert dialog.save_button.get_label() == "Save"
    assert _menu_items(dialog.save_button.get_menu_model()) == [
        ("Save and Connect", "editor.save-connect"),
    ]


def test_save_and_connect_saves_and_reports_the_choice(gtk):
    dialog = _dialog()
    dialog.present()
    seen = _save_through(
        dialog, lambda: dialog.activate_action("editor.save-connect", None)
    )
    assert seen == {"saved": True, "finished": True}
    assert dialog._saved_connection_id == "web"


def test_plain_save_reports_no_connect(gtk):
    dialog = _dialog()
    dialog.present()
    seen = _save_through(dialog, lambda: dialog.save_button.emit("clicked"))
    assert seen == {"saved": False, "finished": True}


def test_save_and_connect_is_off_while_save_is(gtk):
    dialog = _dialog(nickname="")
    pump_for(0.3)
    assert not dialog.save_button.get_sensitive()
    assert not dialog._save_connect_action.get_enabled()


def test_retry_after_failed_metadata_updates_the_created_connection(gtk):
    """A telnet connection is created but its tags are refused: the dialog
    stays open without reporting a finished save, and the next save is an
    edit of that connection under the same ID."""
    from types import SimpleNamespace

    from sshpilot.connection_dialog import _editor_details_to_connection

    dialog = _dialog(nickname="")
    dialog.present()
    pump_for(0.3)
    index = next(i for i, backend in enumerate(dialog._protocol_backends)
                 if backend.protocol_id == "telnet")
    dialog.protocol_row.set_selected(index)
    dialog.display_name_row.set_text("Lab")
    _spec, _row, _getter, setter = dialog._plugin_field_widgets["host"]
    setter("lab.example.com")
    errors, finished, saves = [], [], []
    dialog.show_error = lambda text, **_kw: errors.append(text)
    dialog.connect("save-finished", lambda *_a: finished.append(True))

    def on_saved(dlg, data, _metadata, _secrets, request):
        saves.append((data["nickname"], dlg.is_editing))
        request.claim()
        if len(saves) == 1:
            dlg.adopt_created_connection(_editor_details_to_connection(SimpleNamespace(
                nickname=data["nickname"], protocol="telnet", hostname="lab.example.com",
            )))
            request.complete(False, None, "tags refused")
        else:
            request.complete(True)

    dialog.connect("connection-saved", on_saved)
    dialog.save_and_connect()
    assert errors == ["tags refused"]
    assert finished == [] and dialog.get_visible()
    dialog.save_and_connect()
    assert saves == [("lab", False), ("lab", True)]
    assert finished == [True]


def test_what_is_typed_right_after_opening_is_kept(gtk):
    """The form is filled once, before it is shown. A second fill used to run
    when the app went idle, and put the old values back over fresh typing."""
    from sshpilot.connection_dialog import ConnectionDialog
    from sshpilot.connection_model import Connection

    parent = _parent()
    source = Connection({
        "nickname": "web", "host": "web", "hostname": "web.example.com",
        "username": "alice", "port": 1, "port_explicit": True,
    })
    dialog = ConnectionDialog(
        parent, connection=source, connection_manager=parent.connection_manager,
        as_new=True,
    )
    assert dialog.port_row.get_text() == "1"
    dialog.port_row.set_text("2222")
    dialog.username_row.set_text("bob")
    dialog.present()
    # Long enough for everything already queued to run, at any speed.
    done = []
    from gi.repository import GLib
    GLib.idle_add(lambda: done.append(True) and False, priority=GLib.PRIORITY_LOW)
    pump_until(lambda: done)
    assert done
    assert (dialog.port_row.get_text(), dialog.username_row.get_text()) == ("2222", "bob")
