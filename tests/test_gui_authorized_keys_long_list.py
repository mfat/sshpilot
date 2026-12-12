"""Every key of a long authorized_keys file can be reached, a new one at once."""
from unittest.mock import MagicMock

import pytest

from tests._gui_harness import requires_gui

requires_gui()

pytestmark = pytest.mark.gui


def _key(number):
    import base64

    blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + number.to_bytes(32, "big")
    return f"ssh-ed25519 {base64.b64encode(blob).decode()} key-{number}"


@pytest.fixture
def window(gui, monkeypatch):
    from sshpilot import authorized_keys_window as module
    from sshpilot.authorized_keys_parser import parse_file

    monkeypatch.setattr(module, "_MAX_ROWS_SHOWN", 20)
    monkeypatch.setattr(module.AuthorizedKeysWindow, "_reload", lambda self: None)

    monkeypatch.setattr(module, "DaemonAuthorizedKeysService", MagicMock())
    built = module.AuthorizedKeysWindow(gui.window, client=gui.window.client, local=True)
    built._rows_shown = 20
    built._items = parse_file("".join(_key(n) + "\n" for n in range(50)))
    built._refresh_list()
    yield built
    built._dirty = False
    built.destroy()


def _titles(window):
    out, row = [], window._list_box.get_first_child()
    while row is not None:
        out.append(row.get_title())
        row = row.get_next_sibling()
    return out


def _row(window, title):
    row = window._list_box.get_first_child()
    while row is not None and row.get_title() != title:
        row = row.get_next_sibling()
    return row


def test_show_more_reaches_every_key(window):
    assert _titles(window) == [f"key-{n}" for n in range(20)] + ["Show more (30 keys not shown)"]
    _row(window, "Show more (30 keys not shown)").emit("activated")
    assert len(_titles(window)) == 41
    _row(window, "Show more (10 keys not shown)").emit("activated")
    assert _titles(window) == [f"key-{n}" for n in range(50)]


def test_a_pasted_key_is_listed_and_can_be_removed(window, monkeypatch):
    from gi.repository import Adw

    before = list(window._items)
    window._append_pubkey_text(_key(99))
    assert _titles(window)[-2:] == ["key-99", "Show more (30 keys not shown)"]

    asked = []
    monkeypatch.setattr(Adw.MessageDialog, "present", lambda self: asked.append(self))
    window._on_delete_clicked(None, window._added_items[0])
    asked[0].emit("response", "delete")
    assert "key-99" not in _titles(window)
    assert window._items == before


def test_removing_a_pasted_duplicate_keeps_the_original(window, monkeypatch):
    from gi.repository import Adw

    before = list(window._items)
    original = before[3]
    window._append_pubkey_text(_key(3))
    window._added_items[0].dirty = False  # equal to the original in every field
    asked = []
    monkeypatch.setattr(Adw.MessageDialog, "present", lambda self: asked.append(self))
    window._on_delete_clicked(None, window._added_items[0])
    asked[0].emit("response", "delete")
    assert any(item is original for item in window._items)
    assert window._items == before
