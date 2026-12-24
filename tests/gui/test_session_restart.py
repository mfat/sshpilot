"""Tabs come back after a real restart: "Restore previous session" and "Open a
saved session".

Every run is a process of its own that starts and quits as the app does
(``_session_restart_child.py``), with its own background service and a real
SSH server. What is on disk between two runs is all the second one knows.

    scripts/run-gui-tests.sh tests/gui/test_session_restart.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tests._gui_harness import requires_gui

requires_gui()

# After the skip: the fixture needs POSIX modules, and Windows collects this file.
from tests.fixtures.temporary_openssh import require_temporary_openssh  # noqa: E402

pytestmark = pytest.mark.gui

REPO = Path(__file__).resolve().parents[2]
CHILD = Path(__file__).with_name("_session_restart_child.py")

#: What the first run opens, as the session file keeps it.
ALPHA = {"nickname": "Alpha", "connection_id": "Alpha"}
BETA = {"nickname": "Beta", "connection_id": "Beta"}
TABS = [
    {"type": "ssh", **ALPHA, "custom_title": "My Alpha"},
    {"type": "local"},
    {"type": "split", "layout": "vertical", "custom_title": None,
     "panes": [[BETA], [{"type": "local"}]]},
    {"type": "files", **BETA},
    {"type": "ssh", **BETA, "custom_title": None},
]
PROVEN = ["Alpha", "local", "Beta", "local", "files", "Beta"]


class Machine:
    """One user's folders, kept from run to run."""

    def __init__(self, work: Path, openssh, *, isolated: bool = False):
        from sshpilot.core.settings.defaults import CONFIG_VERSION

        self.work, self.openssh, self.isolated = work, openssh, isolated
        for sub in ("home", "config/sshpilot", "data", "state", "cache", "run", "ssh"):
            (work / sub).mkdir(parents=True)
        (work / "run").chmod(0o700)
        (work / "ssh").chmod(0o700)
        self.config_dir = work / "config/sshpilot"
        (self.config_dir / "config.json").write_text(json.dumps(
            {"config_version": CONFIG_VERSION, "ssh": {"use_isolated_config": isolated}}))
        self.write_hosts("Alpha", "Beta")

    def write_hosts(self, *names):
        ssh = self.openssh
        path = self.config_dir / "ssh_config" if self.isolated else self.work / "ssh/config"
        path.write_text("\n".join(
            f"Host {name}\n    HostName 127.0.0.1\n    Port {ssh.port}\n"
            f"    User {ssh.username}\n    IdentityFile {ssh.plain_key_path}\n"
            f"    IdentitiesOnly yes\n    UserKnownHostsFile {ssh.known_hosts}\n"
            for name in names
        ))
        path.chmod(0o600)

    @property
    def sessions_file(self) -> Path:
        return self.config_dir / ("sessions-isolated.json" if self.isolated else "sessions.json")

    def previous(self):
        return json.loads(self.sessions_file.read_text())["previous"]["tabs"]

    def run(self, scenario: str, expect=None) -> dict:
        """Start the app, drive it through ``scenario``, quit it."""
        result = self.work / "result.json"
        for name in ("result.json", "daemon-held", "daemon-may-start"):
            (self.work / name).unlink(missing_ok=True)
        (self.work / "expected.json").write_text(json.dumps(expect))
        app_id = "io.github.mfat.sshpilot.sessionrestart"
        env = {
            **os.environ,
            # Not what an earlier test left: in the Flatpak a local shell runs
            # on the host and starts here, so the host has to see it too.
            "HOME": str(self.work / "home"),
            "XDG_CONFIG_HOME": str(self.work / "config"),
            "XDG_DATA_HOME": str(self.work / "data"),
            "XDG_STATE_HOME": str(self.work / "state"),
            "XDG_CACHE_HOME": str(self.work / "cache"),
            "XDG_RUNTIME_DIR": str(self.work / "run"),
            "SSHPILOT_SSH_DIR": str(self.work / "ssh"),
            "SSHPILOT_APP_ID": app_id,
            "GSK_RENDERER": "cairo",
        }
        for name in ("SSH_AUTH_SOCK", "SSH_AGENT_PID", "SSHPILOT_DAEMON_SOCKET", "G_DEBUG"):
            env.pop(name, None)
        log = self.work / f"{scenario}.log"
        with log.open("w") as out:
            proc = subprocess.run(
                [sys.executable, str(CHILD), str(REPO), str(self.work), scenario],
                env=env, stdout=out, stderr=subprocess.STDOUT, timeout=400,
            )
        found = json.loads(result.read_text()) if result.exists() else {}
        tail = log.read_text(errors="replace")[-4000:]
        assert "error" not in found, f"{scenario}: {found['error']}\n{tail}"
        assert proc.returncode == 0 and found, f"{scenario}: exit {proc.returncode}\n{tail}"
        assert found["gtk_messages"] == [], scenario
        return found


@pytest.fixture(scope="module")
def openssh(tmp_path_factory):
    server = require_temporary_openssh(tmp_path_factory.mktemp("sshd"))
    yield server
    server.destroy()


@pytest.fixture
def machine(openssh):
    # A short path: the background service's socket lives under it.
    with tempfile.TemporaryDirectory(prefix="sr", ignore_cleanup_errors=True) as work:
        yield Machine(Path(work), openssh)


@pytest.fixture
def isolated_machine(openssh):
    with tempfile.TemporaryDirectory(prefix="sr", ignore_cleanup_errors=True) as work:
        yield Machine(Path(work), openssh, isolated=True)


def _seed_previous_session(machine):
    """What ``_leave_previous_session`` leaves on disk, without the run."""
    machine.sessions_file.write_text(json.dumps(
        {"sessions": {}, "previous": {"tabs": TABS}, "connection_identity_version": 1}))
    path = machine.config_dir / "config.json"
    path.write_text(json.dumps(
        {**json.loads(path.read_text()), "app-startup-behavior": "previous-session"}))


def _leave_previous_session(machine):
    first = machine.run("open_and_restore_previous")
    assert first["tabs"] == TABS
    assert first["proven"] == PROVEN
    assert machine.previous() == TABS


def _assert_all_back(run):
    assert run["tabs"] == TABS
    assert run["titles"][0] == "My Alpha"
    assert run["proven"] == PROVEN


def test_previous_session_comes_back_and_connects(machine):
    _leave_previous_session(machine)
    _assert_all_back(machine.run("start_again", expect=TABS))
    # And the restored tabs are what the next start gets.
    assert machine.previous() == TABS


def test_previous_session_comes_back_in_isolated_mode(isolated_machine):
    """Isolated Mode keeps its sessions in a file of its own."""
    _leave_previous_session(isolated_machine)
    _assert_all_back(isolated_machine.run("start_again", expect=TABS))
    assert isolated_machine.previous() == TABS


def test_isolated_session_waits_until_the_mode_is_known(isolated_machine):
    """Before that, the app looked in the other mode's file and found nothing."""
    _seed_previous_session(isolated_machine)
    _assert_all_back(isolated_machine.run("late_mode_start_again", expect=TABS))
    assert isolated_machine.previous() == TABS


def test_chosen_saved_session_opens_at_startup(machine):
    first = machine.run("save_named_session")
    assert first["tabs"] == TABS
    assert machine.previous() == [*TABS, {"type": "local"}]
    _assert_all_back(machine.run("start_again", expect=TABS))


def test_session_waits_for_a_slow_background_service(machine):
    """The Flatpak's starts slowly: tabs restored too early found no
    connections, and the quit then saved an empty session."""
    _seed_previous_session(machine)
    _assert_all_back(machine.run("slow_start_again", expect=TABS))
    assert machine.previous() == TABS


def test_quitting_before_the_tabs_are_back_keeps_the_session(machine):
    _seed_previous_session(machine)
    assert machine.run("slow_quit_early")["tabs"] == []
    assert machine.previous() == TABS
    _assert_all_back(machine.run("start_again", expect=TABS))


def test_a_deleted_connection_loses_only_its_own_tab(machine):
    _seed_previous_session(machine)
    machine.write_hosts("Alpha")
    left = [TABS[0], TABS[1], {**TABS[2], "panes": [[], [{"type": "local"}]]}]
    run = machine.run("start_again", expect=left)
    assert run["proven"] == ["Alpha", "local", "local"]


def _seed(machine, behavior, previous, sessions=None, **settings):
    machine.sessions_file.write_text(json.dumps(
        {"sessions": sessions or {}, "previous": {"tabs": previous},
         "connection_identity_version": 1}))
    path = machine.config_dir / "config.json"
    path.write_text(json.dumps(
        {**json.loads(path.read_text()), "app-startup-behavior": behavior, **settings}))


PINS = [{"type": "ssh", **ALPHA, "custom_title": None, "pinned": True},
        {"type": "local", "pinned": True}]


SPLIT = {**TABS[2], "pinned": True}


def test_start_page_opens_its_pinned_tabs_on_request(machine):
    _seed(machine, "welcome", [*PINS, {"type": "ssh", **BETA, "custom_title": None}])
    run = machine.run("start_page_button", expect=PINS)
    assert run["label"] == "Open 2 pinned tabs"
    assert run["first_shown"] and run["first_has_keyboard"] and run["seen"] == [0]
    assert not run["opening"] and not run["start_page"]
    assert run["proven"] == ["Alpha", "local"]


def test_pinned_tabs_follow_the_first_tab_opened_from_the_start_page(machine):
    _seed(machine, "welcome", PINS)
    want = [*PINS, {"type": "ssh", **BETA, "custom_title": None}]
    run = machine.run("start_page_then_tab", expect=want)
    assert run["mine_has_keyboard"]
    assert len(run["seen"]) == 1 and run["seen"] == [2]
    assert run["proven"] == ["Alpha", "local", "Beta"]
    assert machine.previous() == want


def test_quitting_from_the_start_page_keeps_the_pinned_tabs(machine):
    _seed(machine, "welcome", PINS)
    assert machine.run("start_page_quit")["tabs"] == []
    assert machine.previous() == PINS


def test_start_page_shows_at_once_without_pinned_tabs(machine):
    _seed(machine, "welcome", [{"type": "local"}])
    assert machine.run("slow_start_page")["button"] is False


@pytest.mark.parametrize("pins, proven", [
    ([PINS[0], SPLIT], ["Alpha", "Beta", "local"]),
    ([SPLIT, PINS[0]], ["Beta", "local", "Alpha"]),
], ids=["split_last", "split_first"])
def test_startup_does_not_switch_between_tabs(machine, pins, proven):
    """A split opens at once, a connection a moment later."""
    _seed(machine, "previous-session", pins)
    run = machine.run("slow_restored_pins", expect=pins)
    assert run["seen"] == [0]
    assert run["first_shown"]
    assert run["proven"] == proven


def test_saved_session_opens_with_the_pinned_tabs_it_lacks(machine):
    session = [{"type": "ssh", **BETA, "custom_title": None}, {"type": "local"}]
    _seed(machine, "saved-session", PINS, {"Work": {"tabs": session}},
          **{"app-startup-session-name": "Work"})
    # The session's own local terminal is the pinned one.
    want = [PINS[0], PINS[1], session[0]]
    run = machine.run("start_again", expect=want)
    assert run["proven"] == ["Alpha", "local", "Beta"]
    assert machine.previous() == want
