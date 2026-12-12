"""Tests for pasteboard-safe internal DnD payloads.

macOS crashes when Gtk.DragSource advertises GObject.TYPE_PYOBJECT (see
GitHub #704/#847/#876). These tests pin the encode/decode contract used by
sidebar, split-view, and command-block drags.

They also pin that string payloads get a custom drag icon on macOS so AppKit
does not render the JSON beside the cursor.
"""

import json
from unittest.mock import MagicMock

from sshpilot.dnd_payload import (
    DND_FORMAT,
    decode_dnd_payload,
    encode_dnd_payload,
    set_internal_drag_icon,
)
from sshpilot.split_view import _connections_from_drop_payload


def test_encode_wraps_payload_with_format():
    raw = encode_dnd_payload({"type": "group", "group_id": "g1"})
    container = json.loads(raw)
    assert container["format"] == DND_FORMAT
    assert container["payload"] == {"group_id": "g1", "type": "group"}


def test_decode_encoded_string():
    encoded = encode_dnd_payload({"type": "connection", "connection_nickname": "a"})
    assert decode_dnd_payload(encoded) == {
        "type": "connection",
        "connection_nickname": "a",
    }


def test_decode_bare_dict_for_tests():
    payload = {"type": "connection", "connection_nicknames": ["a"]}
    assert decode_dnd_payload(payload) == payload


def test_decode_rejects_garbage():
    assert decode_dnd_payload(None) is None
    assert decode_dnd_payload("not-json") is None
    assert decode_dnd_payload(42) is None
    assert decode_dnd_payload({"format": DND_FORMAT, "payload": "bad"}) is None
    assert decode_dnd_payload({"format": "other", "payload": {"type": "x"}}) is None
    assert decode_dnd_payload({"no": "type"}) is None


def test_connections_from_encoded_json_string():
    encoded = encode_dnd_payload(
        {"type": "connection", "connection_nicknames": ["a", "b"]}
    )
    assert _connections_from_drop_payload(encoded) == ["a", "b"]


def test_connections_from_encoded_group_returns_empty():
    encoded = encode_dnd_payload({"type": "group", "group_id": "g1"})
    assert _connections_from_drop_payload(encoded) == []


def test_connections_plain_string_still_empty():
    # Invalid / non-payload strings must not be treated as nicknames.
    assert _connections_from_drop_payload("nick") == []


def test_set_internal_drag_icon_uses_widget_paintable_on_macos(monkeypatch):
    import sshpilot.dnd_payload as dnd

    source = MagicMock()
    widget = MagicMock()
    paintable = object()
    monkeypatch.setattr(
        "sshpilot.platform_utils.is_macos", lambda: True
    )
    monkeypatch.setattr(
        dnd.Gtk.WidgetPaintable,
        "new",
        staticmethod(lambda w: paintable),
    )

    set_internal_drag_icon(source, widget, drag=object(), icon_name="computer-symbolic")

    source.set_icon.assert_called_once_with(paintable, 0, 0)


def test_set_internal_drag_icon_uses_dragicon_off_macos(monkeypatch):
    import sshpilot.dnd_payload as dnd

    source = MagicMock()
    widget = MagicMock()
    drag = object()
    icon = MagicMock()
    image = MagicMock()

    monkeypatch.setattr(
        "sshpilot.platform_utils.is_macos", lambda: False
    )
    monkeypatch.setattr(
        dnd.Gtk.DragIcon,
        "get_for_drag",
        staticmethod(lambda d: icon),
    )
    monkeypatch.setattr(
        dnd.Gtk.Image,
        "new_from_icon_name",
        staticmethod(lambda name: image),
    )
    # Avoid IconSize attribute lookup issues in environments without full GTK.
    if not hasattr(dnd.Gtk, "IconSize"):
        dnd.Gtk.IconSize = MagicMock(LARGE=2)
    else:
        monkeypatch.setattr(dnd.Gtk.IconSize, "LARGE", 2, raising=False)

    set_internal_drag_icon(
        source, widget, drag=drag, icon_name="computer-symbolic"
    )

    source.set_icon.assert_not_called()
    icon.set_child.assert_called_once_with(image)
    image.set_icon_size.assert_called_once()



def test_set_internal_drag_icon_label_builds_ellipsized_chip(monkeypatch):
    # A bare symbolic icon vanishes over a terminal matching the app's
    # foreground; the labelled chip carries its own accent background.
    import sshpilot.dnd_payload as dnd

    source = MagicMock()
    icon = MagicMock()
    chip = MagicMock()
    image = MagicMock()
    text = MagicMock()
    monkeypatch.setattr("sshpilot.platform_utils.is_macos", lambda: False)
    monkeypatch.setattr(
        dnd.Gtk.DragIcon, "get_for_drag", staticmethod(lambda d: icon)
    )
    monkeypatch.setattr(
        dnd.Gtk.Image, "new_from_icon_name", staticmethod(lambda name: image)
    )
    monkeypatch.setattr(dnd.Gtk, "Box", MagicMock(return_value=chip))
    monkeypatch.setattr(dnd.Gtk, "Label", MagicMock(return_value=text))

    name = "a-very-long-production-database-hostname.example.internal"
    set_internal_drag_icon(
        source, MagicMock(), drag=object(), icon_name="computer-symbolic",
        label=name,
    )

    icon.set_child.assert_called_once_with(chip)
    chip.add_css_class.assert_called_once_with("drag-chip")
    assert [c.args[0] for c in chip.append.call_args_list] == [image, text]
    dnd.Gtk.Label.assert_called_once_with(label=name)
    text.set_ellipsize.assert_called_once_with(dnd.Pango.EllipsizeMode.END)
    text.set_max_width_chars.assert_called_once_with(dnd.DRAG_CHIP_MAX_CHARS)


def test_claimed_drop_target_runs_ahead_and_takes_only_in_app_strings():
    # PyXterm's WebKit view swallows string drops, so the terminal/pane target
    # must run in CAPTURE — but only for our own drags, so external text still
    # reaches the terminal.
    from gi.repository import GObject, Gtk
    from sshpilot.dnd_payload import (
        _accept_in_app_string_drop,
        claim_in_app_drops_ahead_of_children,
    )

    target = MagicMock()
    claim_in_app_drops_ahead_of_children(target)
    target.set_propagation_phase.assert_called_once_with(Gtk.PropagationPhase.CAPTURE)
    target.connect.assert_called_once_with("accept", _accept_in_app_string_drop)

    for drag, has_string, expected in (
        (object(), True, True),
        (None, True, False),
        (object(), False, False),
    ):
        drop = MagicMock()
        drop.get_drag.return_value = drag
        drop.get_formats.return_value.contain_gtype.side_effect = (
            lambda gtype, s=has_string: s and gtype == GObject.TYPE_STRING
        )
        assert _accept_in_app_string_drop(target, drop) is expected


def test_accept_only_in_app_drops_wires_the_in_app_check():
    from sshpilot.dnd_payload import (
        _accept_in_app_string_drop,
        accept_only_in_app_drops,
    )

    target = MagicMock()
    accept_only_in_app_drops(target)
    target.connect.assert_called_once_with("accept", _accept_in_app_string_drop)
    target.set_propagation_phase.assert_not_called()


def test_every_internal_drop_target_refuses_drags_from_other_apps(monkeypatch):
    # ANT-2026-DOWN96XB: TYPE_STRING targets took text/plain from any app,
    # and text shaped like our payload opened sessions (welcome page, add-pane
    # strip) or ran a Command Block in a terminal.
    from gi.repository import Gtk
    from sshpilot.dnd_payload import (
        _accept_in_app_string_drop,
        accept_only_in_app_drops,
        new_internal_drop_target,
    )

    created = MagicMock()
    monkeypatch.setattr(Gtk.DropTarget, "new", lambda **_kw: created)
    target = new_internal_drop_target()
    assert target is created
    created.connect.assert_called_once_with("accept", _accept_in_app_string_drop)
    assert created._sshpilot_in_app_only is True
    accept_only_in_app_drops(target)            # no second handler
    created.connect.assert_called_once()


def test_external_text_shaped_like_a_command_block_is_not_accepted():
    from gi.repository import GObject
    from sshpilot.dnd_payload import _accept_in_app_string_drop

    drop = MagicMock()
    drop.get_drag.return_value = None           # started in another process
    drop.get_formats.return_value.contain_gtype.side_effect = (
        lambda gtype: gtype == GObject.TYPE_STRING
    )
    assert _accept_in_app_string_drop(MagicMock(), drop) is False
