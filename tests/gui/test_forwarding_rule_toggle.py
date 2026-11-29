"""Real GTK forwarding-list controls; run only with run-gui-tests.sh."""
import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()
pytestmark = pytest.mark.gui


def _walk(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from _walk(child)
        child = child.get_next_sibling()


def test_disabled_rule_is_visible_and_can_be_enabled():
    from sshpilot.connection_dialog_port_forwarding import ConnectionDialogPortForwardingMixin

    class Editor(ConnectionDialogPortForwardingMixin):
        def __init__(self):
            self.rules_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            self.placeholder = Gtk.Label(label="No rules")
            self.forwarding_rules = [{"type": "dynamic", "listen_addr": "localhost",
                                      "listen_port": 1080, "enabled": False}]

    editor = Editor()
    editor.load_port_forwarding_rules()
    labels = [w.get_label() for w in _walk(editor.rules_list) if isinstance(w, Gtk.Label)]
    assert "Off" in labels
    toggle = next(w for w in _walk(editor.rules_list) if isinstance(w, Gtk.Switch))
    assert toggle.get_active() is False
    toggle.set_active(True)
    assert editor.forwarding_rules[0]["enabled"] is True
    assert "Off" not in [w.get_label() for w in _walk(editor.rules_list) if isinstance(w, Gtk.Label)]
    toggle = next(w for w in _walk(editor.rules_list) if isinstance(w, Gtk.Switch))
    toggle.set_active(False)
    assert editor.forwarding_rules[0]["enabled"] is False
