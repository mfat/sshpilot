"""Everybody who keeps a host's shared connection open is told apart.

Real app, real sshd: two terminals, the file manager, the status bar, the
Dashboard, the Docker Console and an ``ssh`` started outside the app, seen
arriving and leaving.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_shared_login_users.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from sshpilot.api.models.operations import CheckTerminalForwardsRequest
from sshpilot.shared_login_users import (
    DASHBOARD,
    DOCKER_CONSOLE,
    STATUS_BAR,
    features_using_login,
)
from sshpilot.ssh_multiplex import control_path, expire_all_masters, multiplexing_available
from tests._gui_harness import requires_gui
from tests.daemon.phase10_helpers import free_port
from tests.gui._tab_proof import open_tab, prove_session_shell
from tests.gui.test_docker_console_logins import DOCKER, _on_server, _open_console
from tests.gui.test_forward_warning_banner import _connection
from tests.waiting import pump_for, pump_until

requires_gui()

pytestmark = [
    pytest.mark.gui,
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="asks the Linux kernel"),
]


@pytest.fixture
def tmp_path():
    """Short: pytest's own is too long a place for the sockets."""
    path = Path(tempfile.mkdtemp(prefix="sp-", dir="/tmp"))
    yield path
    expire_all_masters(background=False, mode="exit")
    shutil.rmtree(path, ignore_errors=True)


class _Login:
    def __init__(self, h, connection):
        self.h, self.connection = h, connection
        self.window = h.gui.window

    def now(self):
        return self.h.daemon_client.get_shared_login(self.connection.nickname)

    def features(self):
        return features_using_login(self.window, self.connection, self.now())

    def terminal(self):
        term = open_tab(self.h, self.connection)
        prove_session_shell(self.h, term, label=self.connection.nickname)
        return term

    def close(self, child):
        """Close the tab that shows *child*; whether it asks first is not
        the subject."""
        self.window.config.set_setting("confirm-disconnect", False)
        view = self.window.tab_view
        (page,) = [page for page in map(view.get_nth_page, range(view.get_n_pages()))
                   if child is page.get_child() or child.is_ancestor(page.get_child())]
        view.close_page(page)
        pump_until(lambda: page not in self.h.gui.all_pages())

    def until(self, **expected):
        def seen():
            login = self.now()
            return {key: len(value) if type(value := getattr(login, key)) is tuple else value
                    for key in expected}

        pump_until(lambda: seen() == expected, lambda: f"{self.now()} is not {expected}")

    def outside(self, path):
        """``ssh`` as typed in another program, on the same control socket."""
        openssh = self.h.openssh
        return subprocess.Popen(
            ["ssh", "-F", "/dev/null", "-o", "ControlMaster=no", "-o", f"ControlPath={path}",
             "-o", "ProxyCommand=false", "-p", str(openssh.port), f"{openssh.username}@127.0.0.1",
             "exec sleep 1000"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_everybody_on_the_shared_login_is_named_and_leaves(phase14_harness):
    h = phase14_harness
    assert multiplexing_available(), "no shared connection is possible here"
    h.gui.window.config.set_setting("ssh.controlmaster", True)       # as Settings does
    _on_server(h, f"cat > /usr/bin/docker <<'END'\n{DOCKER}END\n"
                  "chmod 755 /usr/bin/docker; touch /tmp/docker.log; chmod 666 /tmp/docker.log")
    # The harness writes "ControlMaster no" for the host; the app's setting wins.
    login = _Login(h, _connection(h, "Shared"))
    assert not login.now().open

    first = login.terminal()
    login.until(open=True, terminals=1, file_managers=0, outside=0,
                carrier=None, lingers_seconds=60, background=True, complete=True)
    second = login.terminal()
    login.until(terminals=2)
    pump_until(lambda: login.features() == {STATUS_BAR}, login.features)

    client = login.outside(control_path())
    login.until(terminals=2, outside=1)
    client.kill()
    client.wait()
    login.until(terminals=2, outside=0)

    h.open_file_manager(login.connection)
    login.until(terminals=2, file_managers=1, outside=0)

    login.window._open_dashboard_for_connection(login.connection)
    dashboard = login.window.tab_view.get_selected_page().get_child()
    pump_until(lambda: login.features() == {DASHBOARD}, login.features)
    console = _open_console(h, "Shared")
    pump_until(lambda: DOCKER_CONSOLE in login.features(), login.features)
    # Its event stream is a command that stays.
    pump_until(lambda: login.now().commands >= 1, login.now)
    assert login.now().outside == 0

    login.close(second)
    login.until(terminals=1, file_managers=1)
    login.close(first)
    login.until(terminals=0, file_managers=1, open=True)
    login.close(console)
    pump_until(lambda: DOCKER_CONSOLE not in login.features(), login.features)
    login.close(dashboard)
    pump_until(lambda: DASHBOARD not in login.features(), login.features)


def test_with_the_host_s_own_sharing_the_first_terminal_carries_it(phase14_harness, tmp_path):
    h = phase14_harness
    login = _Login(h, _connection(
        h, "PerHost", "ControlMaster auto", f"ControlPath {tmp_path}/cm", "ControlPersist no"))
    first = login.terminal()
    login.until(open=True, terminals=1, lingers_seconds=0, background=False, outside=0)
    carrier = login.now().carrier
    assert carrier is not None and login.now().terminals == (carrier,)
    login.terminal()
    login.until(terminals=2, carrier=carrier)
    client = login.outside(f"{tmp_path}/cm")
    login.until(terminals=2, outside=1)
    # The status bar is on, with a login of its own.
    assert login.features() == frozenset()

    login.close(first)
    login.until(open=False, terminals=0)
    client.wait(timeout=30)


def test_forwards_stay_known_after_their_terminal_closed(phase14_harness, tmp_path):
    """For as long as the file manager keeps the shared connection open."""
    h = phase14_harness
    port, path = free_port(), tmp_path / "cm"
    # The server lets nobody but root have port 22.
    login = _Login(h, _connection(
        h, "Left", "ControlMaster auto", f"ControlPath {path}", "ControlPersist 2",
        f"LocalForward 127.0.0.1:{port} 127.0.0.1:22", "RemoteForward 19094 127.0.0.1:22",
        "RemoteForward 22 127.0.0.1:22"))

    def forwards():
        found = h.daemon_client.check_terminal_forwards(
            CheckTerminalForwardsRequest(login.connection.nickname, ()))
        return {item.bind_port: item.state.value for item in found}

    first = login.terminal()
    pump_for(1)                                  # the server's answers
    h.open_file_manager(login.connection)
    files = login.window.tab_view.get_selected_page().get_child()
    login.until(terminals=1, file_managers=1)
    assert forwards() == {}                      # asked for no open terminal
    login.close(first)
    login.until(terminals=0, file_managers=1)
    # Its process ends a moment before it is known to have closed.
    pump_until(lambda: forwards() == {port: "on", 19094: "on"}, forwards)

    # Asking would keep the connection open, so look at its socket.
    login.close(files)
    pump_until(lambda: not path.exists())
    assert forwards() == {}

    # Another connection at the same place has nothing of the first.
    h.open_file_manager(login.connection)
    login.until(open=True, file_managers=1)
    assert forwards() == {}
