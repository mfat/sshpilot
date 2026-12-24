"""The GTK diagnostics tally and snapshot behind Help > Export Diagnostics."""

import logging
import threading

from sshpilot import gtk_diagnostics as g


def _record(level, message):
    return logging.LogRecord("gtk", level, __file__, 1, message, None, None)


def test_tally_groups_repeats_and_uses_glib_level_names():
    tally = g.GtkMessageTally()
    # main._install_gtk_log_capture logs a GLib critical as ERROR.
    tally.handle(_record(logging.ERROR,
                         "(sshpilot:1234): Gtk-CRITICAL **: 12:00:01.123: "
                         "gtk_box_remove: assertion failed on 0x55d0c0ffee00"))
    tally.handle(_record(logging.ERROR,
                         "(sshpilot:1234): Gtk-CRITICAL **: 12:00:09.456: "
                         "gtk_box_remove: assertion failed on 0x55d0deadbeef"))
    tally.handle(_record(logging.WARNING, "Gdk: surface lost"))
    tally.handle(_record(logging.CRITICAL, "GLib: fatal"))
    tally.handle(_record(logging.INFO, "Gtk: chatter"))  # below the tally

    summary = tally.summary()
    assert summary["total"] == 4
    assert summary["by_level"] == {"critical": 2, "warning": 1, "error": 1}
    top = summary["messages"][0]
    assert top["count"] == 2
    assert top["level"] == "critical"
    assert top["message"] == "Gtk-CRITICAL **: gtk_box_remove: assertion failed on 0x…"


def test_tally_caps_distinct_messages_but_keeps_counting():
    tally = g.GtkMessageTally()
    tally.MAX_DISTINCT = 3
    for index in range(5):
        tally.handle(_record(logging.WARNING, "Gtk: message %d" % index))
    summary = tally.summary()
    assert summary["total"] == 5
    assert summary["distinct"] == 3
    assert summary["not_grouped"] == 2


def test_install_attaches_once_to_the_gtk_logger(monkeypatch):
    monkeypatch.setattr(g, "_tally", None)
    gtk_logger = logging.getLogger("gtk")
    first = g.install_message_tally()
    try:
        assert g.install_message_tally() is first
        assert gtk_logger.handlers.count(first) == 1
        first.reset()
        gtk_logger.warning("Gtk: probe")
        assert g.message_summary()["total"] == 1
    finally:
        gtk_logger.removeHandler(first)


def test_renderer_summary_names_backend_renderer_driver_and_override():
    snapshot = {
        "display": {"type": "GdkMacosDisplay"},
        "windows": [{"renderer": "GskGLRenderer"}, {"renderer": "GskGLRenderer"}],
        "gl": {"renderer": "Apple M1"},
        "environment": {"GSK_RENDERER": "gl"},
    }
    assert g.renderer_summary(snapshot) == (
        "GdkMacosDisplay · GskGLRenderer · Apple M1 · GSK_RENDERER=gl")


def test_gl_is_not_brought_up_for_a_session_drawing_without_it():
    info = g._gl_info(object(), ["GskCairoRenderer", "GskVulkanRenderer", None])
    assert info == {"probed": False, "reason": "no window draws with GL"}


def test_snapshot_from_a_worker_waits_for_the_main_loop(monkeypatch):
    """Off the main thread the collection is handed to GLib.idle_add."""
    calls = []
    monkeypatch.setattr(g, "_on_main_thread", lambda: False)
    monkeypatch.setattr(g, "collect_gtk_snapshot",
                        lambda: calls.append(threading.current_thread()) or {"display": None})

    from gi.repository import GLib
    queued = []
    monkeypatch.setattr(GLib, "idle_add", lambda fn, *a: queued.append(fn) or 1)

    result = {}
    worker = threading.Thread(target=lambda: result.update(s=g.gtk_snapshot(timeout=5)))
    worker.start()
    while not queued:
        pass
    queued[0]()  # the "main loop" runs the callback
    worker.join(60)
    assert result["s"]["display"] is None
    assert calls == [threading.main_thread()]
    assert "messages" in result["s"]


def test_snapshot_reports_a_main_loop_that_never_answers(monkeypatch):
    monkeypatch.setattr(g, "_on_main_thread", lambda: False)
    from gi.repository import GLib
    monkeypatch.setattr(GLib, "idle_add", lambda fn, *a: 1)
    snapshot = g.gtk_snapshot(timeout=0.05)
    assert "did not answer" in snapshot["error"]


def test_window_corners_offered_on_macos_only_and_default_on():
    from sshpilot import window_corners as wc

    assert wc.supported("darwin") and not wc.supported("linux")

    class _Config:
        def __init__(self, data):
            self.data = data

        def get_setting(self, key, default=None):
            return self.data.get(key, default)

    assert wc.enabled_in(_Config({})) is True
    assert wc.enabled_in(_Config({wc.CONFIG_KEY: False})) is False
