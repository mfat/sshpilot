"""Save and Connect in the real connection dialog.

Save is a split button whose arrow offers Save and Connect; that saves the
same way Save does, with the choice recorded, and reports the finished save
(``save-finished``) right before the dialog closes.
"""
from __future__ import annotations

import pytest

from tests.test_gui_auth_section_widgets import gtk_fixture  # noqa: F401 - fixture
from tests.test_gui_connection_dialog_overrides import _dialog, _pump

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
    _pump(lambda: dialog.save_button.get_sensitive())
    trigger()
    _pump(lambda: seen["finished"])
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
    _pump(lambda: False, seconds=0.3)
    assert not dialog.save_button.get_sensitive()
    assert not dialog._save_connect_action.get_enabled()
