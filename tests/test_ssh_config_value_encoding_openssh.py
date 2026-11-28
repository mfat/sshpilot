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


def test_leading_equals_username_keeps_the_account(tmp_path):
    # "User =admin" is read as "admin": the separator eats the "=".
    config = tmp_path / "config"
    config.write_text(format_ssh_config_entry(
        {"nickname": "t", "hostname": "h", "username": "=admin"}) + "\n")
    assert _effective(config, "t", "user") == "=admin"
    assert load_ssh_configuration(config, isolated=True).connections[0].username == "=admin"


@pytest.mark.parametrize("value", ["=actual", "#db"])
def test_hostname_spellings_openssh_rewrites_are_rejected(value):
    assert SSHConnectionValidator().validate_hostname(value).is_valid is False


@pytest.mark.parametrize("alias", ["#db", "=db"])
def test_aliases_openssh_cannot_match_are_rejected_at_both_boundaries(tmp_path, alias):
    from sshpilot.api.models.common import validate_ssh_host_alias

    config = tmp_path / "config"
    config.write_text(f"Host {alias}\n  HostName localhost\n  User me\n")
    # The premise: the block's settings never reach this alias.
    assert _effective(config, alias, "user") != "me"
    assert SSHConnectionValidator().validate_connection_name(alias).is_valid is False
    with pytest.raises(ValueError):
        validate_ssh_host_alias(alias)


@pytest.mark.parametrize("host", ["fe80::1%eth0", "[fe80::1%eth0]"])
def test_scoped_ipv6_hostname_launches_and_round_trips(tmp_path, host):
    config = tmp_path / "config"
    text = format_ssh_config_entry({"nickname": "t", "hostname": host})
    config.write_text(text + "\n")
    assert _effective(config, "t", "hostname") == host
    loaded = load_ssh_configuration(config, isolated=True).connections[0].hostname
    assert loaded == host
    assert format_ssh_config_entry({"nickname": "t", "hostname": loaded}) == text


def test_hostname_template_is_not_escaped(tmp_path):
    config = tmp_path / "config"
    config.write_text(format_ssh_config_entry(
        {"nickname": "t", "hostname": "%h.example.com"}) + "\n")
    assert _effective(config, "t", "hostname") == "t.example.com"
    assert load_ssh_configuration(config, isolated=True).connections[0].hostname == "%h.example.com"


@pytest.mark.parametrize("port,ok", [("22", True), ("+22", True), ("2_2", False), ("２２", False)])
def test_port_spellings_match_openssh(port, ok):
    from sshpilot.cli_connect import validate_cli_tokens

    ssh_ok = subprocess.run(["ssh", "-G", "-p", port, "x"],
                            capture_output=True, text=True, timeout=30).returncode == 0
    assert ssh_ok is ok
    assert SSHConnectionValidator().validate_port(port).is_valid is ok
    assert (validate_cli_tokens(["-p", port, "x"]) is None) is ok
