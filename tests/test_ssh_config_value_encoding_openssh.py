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


def test_hash_hostname_is_refused_and_never_breaks_the_file(tmp_path):
    # The editor refuses "#db"; an import that carries one anyway is written
    # as one token, so OpenSSH still reads the rest of the file.
    assert SSHConnectionValidator().validate_hostname("#db").is_valid is False
    config = tmp_path / "config"
    config.write_text(format_ssh_config_entry({"nickname": "office", "hostname": "#db"}) + "\n")
    assert _ssh_g(config, "office").returncode == 0


@pytest.mark.parametrize("hostname,jump", [("a b", ["j'x", "k"]), ("h", ['a"b'])])
def test_hostname_and_proxyjump_never_break_the_file(tmp_path, hostname, jump):
    # ANT-2026-F81UO46P: written verbatim, a space or quote made OpenSSH
    # reject the whole config.
    config = tmp_path / "config"
    config.write_text(format_ssh_config_entry(
        {"nickname": "t", "hostname": hostname, "proxy_jump": jump}) + "\n")
    assert _ssh_g(config, "t").returncode == 0
    assert _effective(config, "t", "hostname") == hostname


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
def test_aliases_starting_with_hash_or_equals_are_quoted_so_they_match(tmp_path, alias):
    # Bare, "Host #db" is a comment and "Host =db" names alias "db": the
    # block never applied. Quoted, OpenSSH matches the literal name.
    from sshpilot.api.models.common import validate_ssh_host_alias

    config = tmp_path / "config"
    config.write_text(f"Host {alias}\n  HostName localhost\n  User me\n")
    assert _effective(config, alias, "user") != "me"  # the premise

    text = format_ssh_config_entry({"nickname": alias, "hostname": "localhost", "username": "me"})
    assert text.splitlines()[0] == f'Host "{alias}"'
    config.write_text(text + "\n")
    assert _effective(config, alias, "user") == "me"
    assert load_ssh_configuration(config, isolated=True).connections[0].id == alias
    assert SSHConnectionValidator().validate_connection_name(alias).is_valid is True
    assert validate_ssh_host_alias(alias) == alias


@pytest.mark.parametrize("host", ["fe80::1%eth0"])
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


@pytest.mark.parametrize("value", [
    '"C:\\\\Users\\\\me\\\\key"', '"C:\\Users\\me\\key"', "C:\\Users\\me\\key",
    '"/tmp/my key"', '"\\\\\\\\srv\\\\share\\\\k"',
])
def test_hand_written_identity_file_reads_like_openssh(tmp_path, value):
    config = tmp_path / "config"
    config.write_text(f"Host t\n  HostName h\n  IdentityFile {value}\n")
    loaded = load_ssh_configuration(config, isolated=True).connections[0]
    assert loaded.data["keyfile"] == _effective(config, "t", "identityfile")


@pytest.mark.parametrize("path", [
    "C:\\Users\\me\\key", "C:\\Users\\me\\my key", "\\\\srv\\share\\k",
    "/tmp/my key", '/tmp/k"q', "/tmp/a\\",
])
@pytest.mark.parametrize("field,key", [
    ("identity_files", "identityfile"), ("identity_agent", "identityagent"),
    ("pkcs11_provider", "pkcs11provider"),
])
def test_written_paths_reach_openssh_and_the_app_unchanged(tmp_path, path, field, key):
    entry = {"nickname": "t", "hostname": "h"}
    if field == "identity_files":
        entry.update(keyfile=path, identity_files=[path], key_select_mode=1)
        read = lambda record: record.data["keyfile"]  # noqa: E731
    else:
        entry[field] = path
        read = lambda record: record.data[field]  # noqa: E731
    config = tmp_path / "config"
    text = format_ssh_config_entry(entry)
    config.write_text(text + "\n")
    assert _effective(config, "t", key) == path
    loaded = read(load_ssh_configuration(config, isolated=True).connections[0])
    assert loaded == path
    if field == "identity_files":
        entry.update(keyfile=loaded, identity_files=[loaded])
    else:
        entry[field] = loaded
    assert format_ssh_config_entry(entry) == text


def test_plain_windows_path_keeps_its_spelling():
    text = format_ssh_config_entry({
        "nickname": "t", "hostname": "h", "keyfile": "C:\\Users\\me\\key",
        "identity_files": ["C:\\Users\\me\\key"], "key_select_mode": 1,
    })
    assert "    IdentityFile C:\\Users\\me\\key" in text.splitlines()


@pytest.mark.parametrize("host,written", [
    ("[::1]", "::1"), ("[fe80::1%eth0]", "fe80::1%%eth0"),
])
def test_bracketed_ip_hostname_is_written_without_brackets(tmp_path, host, written):
    # "HostName [::1]" fails to connect: "Could not resolve hostname [::1]".
    config = tmp_path / "config"
    text = format_ssh_config_entry({"nickname": "t", "hostname": host})
    assert f"    HostName {written}" in text.splitlines()
    config.write_text(text + "\n")
    assert _effective(config, "t", "hostname") == host[1:-1]


@pytest.mark.parametrize("line,key,field", [
    ("User alice # owner", "user", "username"),
    ("User alice#x # c", "user", "username"),
    ('User "a # b"', "user", "username"),
    ("User a#b", "user", "username"),
    ('IdentityFile "/tmp/personal key" # primary', "identityfile", "keyfile"),
    ("IdentityFile /tmp/k\t# tab comment", "identityfile", "keyfile"),
    ("HostName db # primary", "hostname", "hostname"),
])
def test_inline_comment_is_not_part_of_the_value(tmp_path, line, key, field):
    # OpenSSH ends the argument at an unquoted "#" that starts a word; the
    # loader took "alice # owner" and a save then quoted it into the account.
    config = tmp_path / "config"
    config.write_text(f"Host t\n  {line}\n")
    record = load_ssh_configuration(config, isolated=True).connections[0]
    value = getattr(record, field) if field in ("username", "hostname") else record.data[field]
    assert value == _effective(config, "t", key)


def test_save_keeps_inline_comments_on_unchanged_lines(tmp_path):
    from sshpilot.core.connections.ssh_config_store import SshConfigStore

    config = tmp_path / "config"
    config.write_text(
        "Host t\n"
        "    HostName 192.0.2.40 # lab box\n"
        "    User alice # owner\n"
        '    IdentityFile "/tmp/personal key" # primary\n'
        "    Port 2222\n"
    )
    record = load_ssh_configuration(config, isolated=True).connections[0]
    SshConfigStore(config, isolated=True).update(
        "t", {**record.data, "nickname": "t", "port": 2200}, expected_generation=0
    )
    text = config.read_text()
    assert "    HostName 192.0.2.40 # lab box\n" in text
    assert "    User alice # owner\n" in text
    assert '    IdentityFile "/tmp/personal key" # primary\n' in text
    assert _effective(config, "t", "user") == "alice"
    assert _effective(config, "t", "identityfile") == "/tmp/personal key"


def test_save_changes_only_the_edited_line_when_lines_carry_comments(tmp_path):
    # Read as written, "Port 2222 # alternate" became 22, "IdentitiesOnly yes
    # # dedicated" turned key selection off (dropping the IdentityFile), and
    # "AddKeysToAgent confirm 10m" lost its lifetime once read as one token.
    from sshpilot.core.connections.ssh_config_store import SshConfigStore

    config = tmp_path / "config"
    config.write_text(
        "Host t\n"
        "    HostName h # lab\n"
        "    User alice\n"
        "    Port 2222 # alternate\n"
        "    IdentityFile /tmp/k1\n"
        "    IdentitiesOnly yes # dedicated\n"
        "    AddKeysToAgent confirm 10m\n"
        "    ServerAliveInterval 30 # keepalive\n"
        "    PreferredAuthentications password # pw only\n"
    )
    keys = ("hostname", "port", "identityfile", "identitiesonly", "addkeystoagent",
            "serveraliveinterval", "preferredauthentications")
    before = {key: _effective(config, "t", key) for key in keys}
    record = load_ssh_configuration(config, isolated=True).connections[0]
    assert record.port == 2222
    assert record.data["add_keys_to_agent"] == "confirm 10m"
    SshConfigStore(config, isolated=True).update(
        "t", {**record.data, "nickname": "t", "username": "bob"},
        expected_generation=record.generation,
    )
    text = config.read_text()
    assert {key: _effective(config, "t", key) for key in keys} == before
    assert _effective(config, "t", "user") == "bob"
    for line in ("    Port 2222 # alternate\n", "    IdentitiesOnly yes # dedicated\n",
                 "    AddKeysToAgent confirm 10m\n", "    ServerAliveInterval 30 # keepalive\n",
                 "    PreferredAuthentications password # pw only\n"):
        assert line in text


@pytest.mark.parametrize("key", ["ProxyCommand", "RemoteCommand", "LocalCommand"])
def test_command_directives_keep_a_trailing_hash(tmp_path, key):
    # OpenSSH passes the rest of a command line through, "# ..." included.
    from sshpilot.ssh_config_document import strip_inline_comment

    config = tmp_path / "config"
    command = "nc gateway 22 # via nc"  # no %-tokens: ssh -G expands them
    config.write_text(f"Host t\n  {key} {command}\n")
    assert _effective(config, "t", key.lower()) == command
    assert strip_inline_comment(key, command) == command
