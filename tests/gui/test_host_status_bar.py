"""Real GTK: what the host status bar shows for each kind of tab.

    scripts/run-gui-tests.sh tests/gui/test_host_status_bar.py
"""

from types import SimpleNamespace

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui

from sshpilot import host_status_monitor, status_bar  # noqa: E402
from sshpilot.api.errors import ErrorCode, SshPilotError  # noqa: E402
from sshpilot.api.models.host_info import (  # noqa: E402
    HostInfoFailure,
    HostInfoFailureCode,
    HostInfoProbe,
    HostInfoSnapshot,
)
from sshpilot.connection_model import ConnectionState  # noqa: E402


class _Controller:
    calls: list = []

    def __init__(self, _client):
        pass

    def start(self, _cid, probe, on_result, on_error, on_started=None, *, interactive=True):
        self.calls.append((probe, on_result, on_error))

    def close(self):
        pass


@pytest.fixture
def bar(monkeypatch):
    from sshpilot.plugins.loader import ensure_builtin_protocols

    ensure_builtin_protocols()
    monkeypatch.setattr(_Controller, "calls", [])
    monkeypatch.setattr(host_status_monitor, "HostInfoController", _Controller)
    monkeypatch.setattr(host_status_monitor, "connection_id_for", lambda c: c.nickname)
    window = SimpleNamespace(
        client=object(), config=None, tab_view=None, terminal_to_connection={},
        get_mapped=lambda: False, is_active=lambda: True,
        connect=lambda *_a: 1, disconnect=lambda *_a: None,
    )
    widget = status_bar.HostStatusBar(window)
    widget._show_name = widget._show_status = True
    yield widget
    widget.shutdown()


def _connection(name="web", protocol="ssh"):
    return SimpleNamespace(nickname=name, host=name, protocol=protocol)


def _pump():
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)


class _Terminal(SimpleNamespace):
    __hash__ = object.__hash__


def _terminal(connection, *, connected, state):
    return _Terminal(
        connection=connection, is_connected=connected, connection_state=state,
        backend=SimpleNamespace(get_size=lambda: (24, 80)),
    )


def _show(bar, terminal):
    bar._apply_status(status_bar._describe_terminal(bar._window, terminal))


def test_a_connecting_terminal_is_not_called_disconnected(bar):
    terminal = _terminal(_connection(), connected=False, state=ConnectionState.CONNECTING)
    _show(bar, terminal)
    assert bar._host_note.get_text() == "Connecting…"
    assert not bar._message.get_visible()
    assert not bar._dot.has_css_class("connected")
    assert _Controller.calls == []

    terminal.connection_state = ConnectionState.DISCONNECTED
    _show(bar, terminal)
    assert bar._host_note.get_text() == "disconnected"
    assert bar._message_label.get_text() == "Sampling paused"

    terminal.is_connected = True
    terminal.connection_state = ConnectionState.CONNECTED
    _show(bar, terminal)
    assert not bar._host_note.get_visible()
    assert bar._dot.has_css_class("connected")
    assert [call[0] for call in _Controller.calls] == [HostInfoProbe.FULL]


@pytest.mark.parametrize("protocol", ["telnet", "serial"])
def test_a_terminal_without_remote_commands_shows_no_stats(bar, protocol):
    terminal = _terminal(
        _connection(protocol=protocol), connected=True, state=ConnectionState.CONNECTED
    )
    _show(bar, terminal)
    assert _Controller.calls == []
    assert not bar._stats_scroller.get_visible()
    assert not bar._dashboard.get_visible()
    assert bar._host_label.get_text() == "web"
    assert bar._context.get_text() == "80×24"


def test_the_dot_waits_for_an_answer_where_the_tab_cannot_tell(bar):
    status = status_bar.TabStatus(connection=_connection())
    bar._apply_status(status)
    assert not bar._dot.get_visible()

    _probe, on_result, _on_error = _Controller.calls[0]
    on_result(SimpleNamespace(
        snapshot=HostInfoSnapshot(hostname="h"), live=None, failure=None, counters=()
    ))
    _pump()
    assert bar._dot.get_visible() and bar._dot.has_css_class("connected")

    bar._monitor._fail("")
    assert not bar._dot.get_visible()


def test_no_error_where_background_sampling_is_impossible(bar):
    terminal = _terminal(_connection(), connected=True, state=ConnectionState.CONNECTED)
    _show(bar, terminal)
    _Controller.calls[0][2](SshPilotError(ErrorCode.UNSUPPORTED_CAPABILITY, "no"))
    _pump()
    assert not bar._message.get_visible()
    assert bar._dashboard.get_visible()


def test_a_long_host_name_does_not_widen_the_window(bar):
    bar._apply_status(status_bar.TabStatus(connection=_connection("h" * 200)))
    minimum, _natural, _, _ = bar.measure(Gtk.Orientation.HORIZONTAL, -1)
    assert minimum < 300


def test_the_selection_is_counted_without_listing_the_folder(monkeypatch):
    from sshpilot.file_manager.common import FileEntry
    from sshpilot.file_manager.pane import FilePane

    pane = FilePane("Local")
    pane.show_entries("/", [
        FileEntry(name=f"f{i}", is_dir=False, size=i, modified=1700000000.0)
        for i in range(20)
    ])
    _pump()
    pane._selection_model.unselect_all()
    pane._selection_model.select_item(3, False)
    pane._selection_model.select_item(7, False)
    assert pane.get_selected_count() == len(pane.get_selected_entries()) == 2

    monkeypatch.setattr(pane, "get_selected_entries", lambda: pytest.fail("listed"))
    controller = SimpleNamespace(_connection=_connection(), _left_pane=pane)
    status = status_bar._describe_file_manager(SimpleNamespace(_controller=controller))
    assert status.context == "2 selected"


def test_logging_in_again_allows_one_more_background_login(bar):
    connection = _connection()
    terminal = _terminal(connection, connected=True, state=ConnectionState.CONNECTED)
    _show(bar, terminal)
    _Controller.calls[0][1](SimpleNamespace(
        snapshot=None, live=None, counters=(), failure=HostInfoFailure(
            HostInfoFailureCode.LOGIN_FAILED, ErrorCode.REMOTE_COMMAND_FAILED
        ),
    ))
    _pump()
    assert "Could not log in" in bar._message_label.get_text()
    for _ in range(3):
        _show(bar, terminal)
    assert len(_Controller.calls) == 1

    terminal.is_connected = False
    _show(bar, terminal)
    terminal.is_connected = True
    _show(bar, terminal)
    _show(bar, terminal)
    assert len(_Controller.calls) == 2

    bar._monitor._fail("", login_failed=True)
    bar.connection_edited(connection)
    assert len(_Controller.calls) == 3


def test_hostname_and_connection_status_are_separate_and_off_by_default(bar):
    settings = {}
    config = SimpleNamespace(get_setting=lambda key, default: settings.get(key, default))
    terminal = _terminal(_connection(), connected=False, state=ConnectionState.DISCONNECTED)
    bar.sync = lambda: _show(bar, terminal)

    def shown():
        bar._on_setting_changed(config, "ui.status_bar_show_hostname", None)
        assert bar._host_separator.get_visible() is bar._host.get_visible()
        return (
            bar._host.get_visible(), bar._host_label.get_visible(),
            bar._dot.get_visible(), bar._host_note.get_visible(),
        )

    assert shown() == (False, False, False, False)
    settings["ui.status_bar_show_hostname"] = True
    assert shown() == (True, True, False, False)
    settings["ui.status_bar_show_connection_status"] = True
    assert shown() == (True, True, True, True)
    settings["ui.status_bar_show_hostname"] = False
    assert shown() == (True, False, True, True)


def test_the_file_manager_button(bar):
    settings = {}
    config = SimpleNamespace(get_setting=lambda key, default: settings.get(key, default))
    opened = []
    bar._window._open_manage_files_for_connection = opened.append
    connection = _connection()
    terminal = _terminal(connection, connected=True, state=ConnectionState.CONNECTED)
    bar.sync = lambda: _show(bar, terminal)

    bar.sync()
    assert bar._files.get_visible()
    assert bar._files.get_next_sibling() is bar._dashboard
    bar._files.emit("clicked")
    assert opened == [connection]

    settings["ui.status_bar_show_file_manager_button"] = False
    bar._on_setting_changed(config, "ui.status_bar_show_file_manager_button", False)
    assert not bar._files.get_visible() and bar._dashboard.get_visible()

    settings.clear()
    terminal.connection = _connection(protocol="telnet")
    bar._on_setting_changed(config, "ui.status_bar_show_file_manager_button", True)
    assert not bar._files.get_visible()


def test_monospace_and_icons_are_on_by_default(bar):
    settings = {}
    config = SimpleNamespace(get_setting=lambda key, default: settings.get(key, default))
    bar._on_setting_changed(config, "ui.status_bar_monospace", None)
    assert bar.has_css_class("monospace") and bar.has_css_class("icons")
    for caption in bar._captions:
        assert caption.get_visible() and caption._icon.get_visible()
        assert not caption._label.get_visible()
        assert caption._icon.get_tooltip_text()

    settings["ui.status_bar_monospace"] = settings["ui.status_bar_use_icons"] = False
    bar._on_setting_changed(config, "ui.status_bar_use_icons", None)
    cpu, uptime = bar._captions[0], bar._captions[-1]
    assert not bar.has_css_class("monospace") and not bar.has_css_class("icons")
    assert cpu._label.get_visible() and not cpu._icon.get_visible()
    assert not uptime.get_visible(), "uptime has no word in front of it"


def test_the_icons_are_the_bundled_ones():
    from sshpilot import icon_utils

    for name in ("processor", "memory", "drive-harddisk", "speedometer", "clock", "network"):
        path = icon_utils._ICON_RESOURCE_MAP[f"{name}-symbolic"]
        assert Gio.resources_lookup_data(path, Gio.ResourceLookupFlags.NONE).get_size()


def _ready_bar(bar):
    """``bar`` on a connected terminal, every reading reported and shown."""
    settings = {f"ui.status_bar_show_{name}": True for name in status_bar.MONITORS}
    config = SimpleNamespace(get_setting=lambda key, default: settings.get(key, default))
    terminal = _terminal(_connection(), connected=True, state=ConnectionState.CONNECTED)
    bar.sync = lambda: _show(bar, terminal)
    bar.sync()
    _Controller.calls[0][1](SimpleNamespace(
        snapshot=HostInfoSnapshot(hostname="h"), live=None, failure=None, counters=()
    ))
    _pump()
    gauge = {"text": "42%", "fraction": 0.42, "severity": "ok"}
    bar._monitor.payload = lambda: {
        "cpu": gauge,
        "memory": {**gauge, "detail": "1 GiB / 2 GiB"},
        "disk": {**gauge, "mount": "/"},
        "load": {"text": "0.10", "detail": "load", "severity": "critical"},
        "network": {"rx": "1 B/s", "tx": "2 B/s"},
        "uptime": "up 3 days",
    }

    def change(key, value):
        settings[key] = value
        bar._on_setting_changed(config, key, value)

    bar._on_setting_changed(config, "ui.status_bar_show_cpu", True)
    change.settings = settings
    return change


def _readings(bar):
    return {
        "cpu": bar._cpu.box, "memory": bar._memory.box, "disk": bar._disk.box,
        "load": bar._load, "network": bar._network, "uptime": bar._uptime,
    }


def test_only_cpu_memory_and_disk_are_shown_by_default(bar):
    change = _ready_bar(bar)
    change.settings.clear()
    change("ui.status_bar_monospace", True)
    shown = [name for name, widget in _readings(bar).items() if widget.get_visible()]
    assert shown == ["cpu", "memory", "disk"]


def test_each_monitor_can_be_hidden(bar):
    change = _ready_bar(bar)
    readings = _readings(bar)
    assert tuple(readings) == status_bar.MONITORS
    assert all(widget.get_visible() for widget in readings.values())
    for name in readings:
        change(f"ui.status_bar_show_{name}", False)
        assert [n for n, w in readings.items() if not w.get_visible()] == [name]
        change(f"ui.status_bar_show_{name}", True)
        assert readings[name].get_visible()


def test_without_monitors_the_host_is_not_sampled(bar):
    change = _ready_bar(bar)
    for name in status_bar.MONITORS:
        change(f"ui.status_bar_show_{name}", False)
    assert bar._monitor is None
    assert not bar._stats_scroller.get_visible() and bar._spacer.get_visible()
    assert bar._dashboard.get_visible()

    # A tab that cannot tell still needs the host to answer for its dot.
    status = status_bar.TabStatus(connection=_connection())
    bar._apply_status(status)
    assert bar._monitor is None
    bar._show_status = True
    bar._apply_status(status)
    assert bar._monitor is not None and not bar._stats_scroller.get_visible()


@pytest.mark.parametrize("icons", [True, False])
def test_numbers_can_be_hidden(bar, icons):
    change = _ready_bar(bar)
    change("ui.status_bar_use_icons", icons)
    assert bar._cpu.value.get_visible()
    assert bar._memory.box.get_tooltip_text() == "1 GiB / 2 GiB"

    change("ui.status_bar_show_numbers", False)
    for gauge in (bar._cpu, bar._memory, bar._disk):
        assert gauge.bar.get_visible() and not gauge.value.get_visible()
    assert not bar._load_value.get_visible() and not bar._uptime_value.get_visible()
    assert not bar._network_value.get_visible()
    # Every reading keeps something to point at, and tells its value there.
    assert all(widget.get_visible() for widget in _readings(bar).values())
    for caption in bar._captions:
        assert caption.get_visible()
        assert caption._icon.get_visible() is icons
        assert caption._label.get_visible() is not icons
        assert caption._icon.get_tooltip_text() is None
    assert bar._cpu.box.get_tooltip_text() == "CPU · 42%"
    assert bar._memory.box.get_tooltip_text() == "MEM · 42% · 1 GiB / 2 GiB"
    assert bar._load.get_tooltip_text() == "load"
    assert bar._load_caption.has_css_class("usage-critical")
    assert bar._network.get_tooltip_text() == "↓ 1 B/s  ↑ 2 B/s"
    assert bar._uptime.get_tooltip_text() == "up 3 days"

    change("ui.status_bar_show_numbers", True)
    assert bar._load_value.get_visible() and bar._uptime_value.get_visible()
    assert bar._network_value.get_visible()
    assert bar._network_value.get_text() == "↓ 1 B/s  ↑ 2 B/s"
    assert not bar._load_caption.has_css_class("usage-critical")


def test_osd_style_is_optional_and_keeps_the_height(bar):
    change = _ready_bar(bar)
    assert not bar.has_css_class("osd")
    _minimum, plain, _, _ = bar.measure(Gtk.Orientation.VERTICAL, -1)
    change("ui.status_bar_osd", True)
    assert bar.has_css_class("osd")
    _minimum, osd, _, _ = bar.measure(Gtk.Orientation.VERTICAL, -1)
    assert osd == plain
    change("ui.status_bar_osd", False)
    assert not bar.has_css_class("osd")


def test_dimming_can_be_turned_off(bar):
    change = _ready_bar(bar)
    assert bar.has_css_class("faint-details")
    # libadwaita's own classes would fade the buttons and bars as well.
    assert not bar.has_css_class("dimmed") and not bar.has_css_class("dim-label")
    change("ui.status_bar_dimmed", False)
    assert not bar.has_css_class("faint-details")
    # Every opacity rule of the bar answers to that class.
    for rule in status_bar._CSS.decode().split("}"):
        if "opacity" in rule:
            assert ".host-status-bar.faint-details" in rule


def test_a_dashboard_tab_does_not_repeat_its_readings(bar):
    _ready_bar(bar)
    page = Gtk.Box()
    page._sshpilot_machine_info = SimpleNamespace(connection=_connection())
    status = status_bar.describe_tab(bar._window, page)
    bar._show_status = False
    bar._apply_status(status)
    assert bar.get_visible() and bar._files.get_visible()
    assert not bar._stats_scroller.get_visible() and bar._monitor is None

    # Back on the host's terminal the readings return.
    bar.sync()
    assert bar._stats_scroller.get_visible() and bar._cpu.caption.get_visible()


def test_a_tab_shown_full_screen_hides_the_bar(bar):
    fullscreen = SimpleNamespace(terminal_presentation_active=True)
    bar._window.fullscreen_controller = fullscreen
    status = status_bar.TabStatus(label="Remote desktop", stats=False)

    bar._apply_status(status)
    assert not bar.get_visible()

    fullscreen.terminal_presentation_active = False
    bar._apply_status(status)
    assert bar.get_visible()


def test_a_file_manager_tab_has_no_file_manager_button(bar):
    controller = SimpleNamespace(_connection=_connection())
    bar._apply_status(
        status_bar._describe_file_manager(SimpleNamespace(_controller=controller))
    )
    assert not bar._files.get_visible()
    assert bar._dashboard.get_visible() and bar._stats_scroller.get_visible()


def test_the_bar_waits_until_the_terminal_has_logged_in(bar):
    """At a password prompt the session is up but not logged in yet; a
    background login then would fail, or count as a failed login."""
    logged_in = []
    terminal = _terminal(_connection(), connected=True, state=ConnectionState.CONNECTED)
    terminal._has_connected_status_evidence = lambda: bool(logged_in)
    _show(bar, terminal)
    assert _Controller.calls == []
    assert bar._host_note.get_text() == "Connecting…"
    assert not bar._message.get_visible() and not bar._cpu.box.get_visible()

    logged_in.append(True)
    _show(bar, terminal)
    assert [call[0] for call in _Controller.calls] == [HostInfoProbe.FULL]
    assert bar._dot.has_css_class("connected")
