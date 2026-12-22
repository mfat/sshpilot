"""The guard in tests/conftest.py that fails a GUI test over GTK errors."""

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def test_misuse_and_style_errors_are_noticed(_no_gtk_errors):
    Gtk.Box().remove(Gtk.Label())
    Gtk.CssProvider().load_from_data(b"button { cursor: text; }", -1)
    found, _no_gtk_errors.found = _no_gtk_errors.found, []
    assert any("gtk_box_remove" in text for text in found), found
    assert any('No property named "cursor"' in text for text in found), found


def test_a_known_message_counts_when_it_comes_from_elsewhere(_no_gtk_errors):
    GLib.log_variant("GLib-GObject", GLib.LogLevelFlags.LEVEL_CRITICAL, GLib.Variant("a{sv}", {
        "MESSAGE": GLib.Variant("s", "g_object_unref: assertion 'G_IS_OBJECT (object)' failed"),
        "GLIB_DOMAIN": GLib.Variant("s", "GLib-GObject"),
    }))
    found, _no_gtk_errors.found = _no_gtk_errors.found, []
    assert len(found) == 1, found


def test_failure_screenshots_show_the_open_windows(tmp_path, monkeypatch):
    from tests._gui_failure_evidence import save_screenshots

    window = Gtk.Window(child=Gtk.Label(label="shown"), default_width=200, default_height=100)
    window.present()
    context = GLib.MainContext.default()
    deadline = GLib.get_monotonic_time() + 60_000_000
    while not window.get_width() and GLib.get_monotonic_time() < deadline:
        context.iteration(False)
    monkeypatch.setenv("SSHPILOT_GUI_ARTIFACTS", str(tmp_path))
    try:
        saved = save_screenshots("a/test[x]")
    finally:
        window.destroy()
    assert saved and all(path.read_bytes().startswith(b"\x89PNG") for path in saved)


@pytest.fixture(scope="module")
def guarded_module():
    """Fixtures wider than function scope must run inside the guard too."""
    import logging

    from tests._gui_failure_evidence import GtkMessages

    def active():
        return any(isinstance(h, GtkMessages) for h in logging.getLogger("gtk").handlers)

    assert active()
    yield
    assert active()


@pytest.mark.parametrize("phase", ["setup", "call", "teardown"])
def test_guard_reports_in_the_originating_phase(request, guarded_module, phase, monkeypatch):
    from tests import _gui_failure_evidence

    screenshots = []
    monkeypatch.setenv("SSHPILOT_GUI_ARTIFACTS", "enabled")
    monkeypatch.setattr(_gui_failure_evidence, "save_screenshots",
                        lambda name: screenshots.append(name) or [])
    Gtk.Box().remove(Gtk.Label())
    call = pytest.CallInfo.from_call(lambda: None, when=phase)
    report = request.node.ihook.pytest_runtest_makereport(item=request.node, call=call)
    assert report.failed
    assert "gtk_box_remove" in str(report.longrepr)
    assert screenshots == ([] if phase == "teardown" else [request.node.name])
