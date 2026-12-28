"""A background login leaves the host's forwarded ports to the terminal.

Host Info logs in by itself and keeps that login open between readings, also
after the tab has closed. It read the host's ``LocalForward`` like any other
login, and when it got the port first the user's next terminal could not open
it. Real sshd, real ssh, the real launch provider; both with a shared
connection and, as on Windows, with a login the daemon keeps open itself.
"""

import socket
import subprocess

import pytest

from sshpilot.api.models.host_info import HostInfoProbe
from tests.integration.test_background_probe_secrets import make_rig  # noqa: F401
from tests.integration.test_host_info_roundtrip import (  # noqa: F401
    _free_port,
    local_sshd,
    login_sharing,
)

pytestmark = pytest.mark.integration


def _refuses(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=60).close()
    except ConnectionRefusedError:
        return True
    return False


def test_an_open_background_login_does_not_hold_the_forwarded_port(
    tmp_path, local_sshd, make_rig,  # noqa: F811
):
    rig = make_rig()
    port = _free_port()
    config = tmp_path / "ssh_config"
    with config.open("a") as handle:       # still in the host's own block
        handle.write(f"  LocalForward 127.0.0.1:{port} 127.0.0.1:{local_sshd.port}\n")

    for _ in range(2):
        sample, _asked = rig.probe(HostInfoProbe.LIVE)
        assert sample.failure is None, sample.failure
    assert local_sshd.logins() == 1, "the background login is not being kept open"
    assert _refuses(port), "the background login opened the user's forward"

    # What a terminal would do now, on a host that insists on its forwards.
    terminal = subprocess.run(
        ["ssh", "-F", str(config), "-o", "ExitOnForwardFailure=yes", "loopback", "echo in"],
        capture_output=True, text=True, timeout=120,
    )
    assert (terminal.returncode, terminal.stdout) == (0, "in\n"), terminal.stderr
