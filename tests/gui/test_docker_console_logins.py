"""An open Docker Console asks its host again and again on one login.

It used to log in for every command: seven times to open and twice more at
each refresh. Here the console runs in the real app against a real sshd with a
stand-in ``docker``, behind a proxy that counts connections: once with a
shared OpenSSH connection and once, as on Windows, without.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_docker_console_logins.py
"""
from __future__ import annotations

import contextlib
import shutil
import socket
import tempfile
import threading
from pathlib import Path

import pytest

from sshpilot.ssh_multiplex import expire_all_masters, multiplexing_available
from tests._gui_harness import requires_gui
from tests.waiting import pump_until

requires_gui()

pytestmark = pytest.mark.gui

#: Notes each command; ``system prune`` lasts until the test lets it end.
DOCKER = r"""#!/bin/sh
echo "$1" >> /tmp/docker.log
case "$1 $2" in
"system prune") while [ ! -e /tmp/finish ]; do sleep 0.1; done; echo pruned;;
"system "*) echo '{"Type":"Images","Size":"1GB","Reclaimable":"0B"}';;
"ps "*) echo '{"ID":"abc123","Names":"web","Image":"nginx","Status":"Up 1 hour"}';;
"stats "*) echo '{"ID":"abc123","Name":"web","CPUPerc":"1%","MemUsage":"1MiB / 1GiB"}';;
"events "*) exec sleep 1000;;
esac
"""


@pytest.fixture
def tmp_path():
    """Short: pytest's own is too long a place for the sockets of shared
    connections, and the app looks for one when it starts."""
    path = Path(tempfile.mkdtemp(prefix="sp-", dir="/tmp"))
    yield path
    expire_all_masters(background=False, mode="exit")
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def counted(phase14_harness):
    """The harness with its server behind a proxy; ``logins`` has one entry
    for each connection made to it."""
    h = phase14_harness
    server, target = socket.create_server(("127.0.0.1", 0)), h.openssh.port
    logins: list[int] = []

    def copy(source, sink):
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                sink.sendall(data)
        for end in (source, sink):
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)

    def serve():
        with contextlib.suppress(OSError):
            while True:
                client, _address = server.accept()
                logins.append(1)
                upstream = socket.create_connection(("127.0.0.1", target))
                for pair in ((client, upstream), (upstream, client)):
                    threading.Thread(target=copy, args=pair, daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    h.openssh.port = server.getsockname()[1]
    yield h, logins
    h.openssh.port = target
    server.shutdown(socket.SHUT_RDWR)
    server.close()


def _on_server(h, script: str) -> str:
    done = h.openssh.exec_in_container("sh", "-c", script, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


def _asked(h, what: str) -> int:
    return _on_server(h, "cat /tmp/docker.log").split().count(what)


def _open_console(h, name: str):
    from sshpilot.plugins.builtin.docker_manager import Plugin
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    window = h.gui.window
    (plugin,) = [value for loaded in window.loaded_plugins
                 for value in vars(loaded).values() if isinstance(value, Plugin)]
    plugin.ctx.settings.set("refresh_interval", 2)
    plugin._open_host_page(name)          # the connection's "Docker Console"

    def pages(widget):
        if isinstance(widget, DockerConsolePage):
            yield widget
        child = widget.get_first_child()
        while child is not None:
            yield from pages(child)
            child = child.get_next_sibling()

    return pump_until(lambda: next(pages(window.tab_view), None))


@pytest.mark.parametrize("sharing", [True, False], ids=["shared", "one login"])
def test_refreshing_does_not_log_in_again(counted, monkeypatch, sharing):
    h, logins = counted
    h.stop_auth_helper()
    if sharing:
        assert multiplexing_available(), "no shared connection is possible here"
    else:
        from sshpilot.daemon import broadcast_service

        monkeypatch.setattr(broadcast_service, "multiplexing_available", lambda: False)
    _on_server(h, f"cat > /usr/bin/docker <<'END'\n{DOCKER}END\n"
                  "chmod 755 /usr/bin/docker; touch /tmp/docker.log; chmod 666 /tmp/docker.log")
    h.add_key_connection("Dock", encrypted=False)
    page = _open_console(h, "Dock")

    # Open and settled: the lists, the disk usage and the event stream.
    for what, times in (("events", 1), ("system", 1), ("stats", 2)):
        pump_until(lambda: _asked(h, what) >= times, lambda: _on_server(h, "cat /tmp/docker.log"))
    opened, before = len(logins), _asked(h, "stats")
    pump_until(lambda: _asked(h, "stats") >= before + 3)
    assert len(logins) == opened, "a refresh logged in again"

    # A slow action does not hold up the refreshes.
    result = []
    client = page._client()
    action = threading.Thread(target=lambda: result.append(client.system_prune()), daemon=True)
    already = _asked(h, "system")
    action.start()
    pump_until(lambda: _asked(h, "system") > already)
    before = _asked(h, "stats")
    pump_until(lambda: _asked(h, "stats") >= before + 2, "refreshes wait for the slow action")
    assert not result
    _on_server(h, "touch /tmp/finish")
    pump_until(lambda: result)
    assert result[0].stdout.strip() == "pruned"
