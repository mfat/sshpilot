"""Values the connection editor writes must parse in real OpenSSH and read back unchanged.

Pins the review findings on the hostname and username fixes: a ``#`` host,
quoted usernames with embedded quotes or trailing backslashes, and the
app's own reader agreeing with ``ssh -G``.
"""

import shutil
import subprocess

import pytest

from sshpilot.core.connections.ssh_config_loader import load_ssh_configuration
from sshpilot.core.validation.connection import SSHConnectionValidator
from sshpilot.ssh_config_formatter import format_ssh_config_entry

pytestmark = pytest.mark.skipif(shutil.which("ssh") is None, reason="ssh not available")


def _ssh_g(config, alias):
    return subprocess.run(
        ["ssh", "-F", str(config), "-G", alias],
        capture_output=True, text=True, timeout=30,
    )


def _effective(config, alias, key):
    out = _ssh_g(config, alias)
    assert out.returncode == 0, out.stderr
    values = [line.split(" ", 1)[1] for line in out.stdout.splitlines()
              if line.startswith(key + " ")]
    return values[0]


def test_hash_hostname_is_rejected_because_openssh_rejects_the_file(tmp_path):
    config = tmp_path / "config"
    config.write_text(format_ssh_config_entry({"nickname": "office", "hostname": "#db"}) + "\n")
    # The premise: written as is, OpenSSH refuses the whole file.
    assert _ssh_g(config, "office").returncode != 0
    assert SSHConnectionValidator().validate_hostname("#db").is_valid is False


@pytest.mark.parametrize("username", [
    "alice", "user name", 'Jane "JJ" Doe', "a b\\", "DOMAIN\\user",
    "DOMAIN\\user name", "it's me", "#a", "a#b", "a\\\\b", "x\ty", 'a\\"b',
])
def test_username_reaches_openssh_and_the_app_unchanged(tmp_path, username):
    config = tmp_path / "config"
    text = format_ssh_config_entry({"nickname": "t", "hostname": "h", "username": username})
    config.write_text(text + "\n")
    assert _effective(config, "t", "user") == username
    loaded = load_ssh_configuration(config, isolated=True).connections[0].username
    assert loaded == username
    # Saving what was read writes the same line again (no double escaping).
    again = format_ssh_config_entry({"nickname": "t", "hostname": "h", "username": loaded})
    assert again == text


@pytest.mark.parametrize("line", [
    "User DOMAIN\\user", "User a\\\\b", "User 'single q'", 'User "x\\tq"',
    "User a\\ b", 'User "a\\ b"',
])
def test_hand_written_user_lines_read_like_openssh(tmp_path, line):
    config = tmp_path / "config"
    config.write_text(f"Host t\n  HostName h\n  {line}\n")
    loaded = load_ssh_configuration(config, isolated=True).connections[0].username
    assert loaded == _effective(config, "t", "user")
