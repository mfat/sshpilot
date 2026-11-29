"""Changing one field and saving must not change any other setting ssh uses.

Each case loads a hand-written Host block, changes one editor field through
SshConfigStore.update (the save path the daemon uses), and compares the
complete ``ssh -G`` output before and after: only the edited directive may
differ. A save that changes nothing must leave the file byte for byte, and
saving the reloaded result again must too.

Regressions this pins: ``Port 2222 # alternate`` saved as 22,
``AddKeysToAgent confirm 10m`` saved as ``confirm``, ``IdentitiesOnly yes
# dedicated`` dropping the key selection, and ``LocalForward 8080 ...``
saved as ``localhost:8080`` (loopback even under GatewayPorts yes).
"""

import shutil
import subprocess

import pytest

from sshpilot.core.connections.ssh_config_loader import load_ssh_configuration
from sshpilot.core.connections.ssh_config_store import SshConfigStore

pytestmark = pytest.mark.skipif(shutil.which("ssh") is None, reason="ssh not available")

BLOCKS = {
    "plain": (
        "Host t\n"
        "    HostName h\n"
        "    User u\n"
        "    Port 2222\n"
        "    IdentityFile /tmp/k1\n"
        "    IdentitiesOnly yes\n"
        "    AddKeysToAgent confirm 10m\n"
        "    ForwardAgent yes\n"
        "    ForwardX11 yes\n"
        "    LocalForward 8080 localhost:80\n"
        "    ProxyJump j1\n"
        "    RequestTTY yes\n"
        "    RemoteCommand top\n"
        "    CertificateFile /tmp/k1-cert.pub\n"
        "    IdentityAgent /tmp/agent.sock\n"
        "    ServerAliveInterval 30\n"
    ),
    "comments": (
        "Host t\n"
        "    HostName h # c\n"
        "    User u # c\n"
        "    Port 2222 # c\n"
        "    IdentityFile /tmp/k1 # c\n"
        "    IdentitiesOnly yes # c\n"
        "    AddKeysToAgent confirm 10m # c\n"
        "    ForwardAgent yes # c\n"
        "    LocalForward 8080 localhost:80 # c\n"
        "    ProxyJump j1 # c\n"
        "    ServerAliveInterval 30 # c\n"
        "    PreferredAuthentications publickey,password # c\n"
    ),
    "spellings": (
        "Host t\n"
        "\thostname=h\n"
        "\tuser = u\n"
        "\tport\t2222\n"
        '\tidentityfile "/tmp/my key"\n'
        "\tidentityfile /tmp/k2\n"
        "\tidentitiesonly=yes\n"
        "\taddkeystoagent confirm\n"
        "\tforwardagent=no\n"
        "\tproxycommand nc %h %p\n"
        "\tproxyjump j1,j2\n"
        "\tlocalforward 127.0.0.1:8080 [::1]:80\n"
        "\tremoteforward 9000 localhost:9000\n"
        "\tdynamicforward 1080\n"
        "\tpermitlocalcommand yes\n"
        "\tlocalcommand echo hi\n"
    ),
    "auth": (
        "Host t\n"
        "    HostName h\n"
        "    IdentityFile none\n"
        "    IdentityFile /tmp/k1\n"
        "    PubkeyAuthentication no\n"
        "    PreferredAuthentications password,keyboard-interactive\n"
    ),
    "minimal": "Host t\n    HostName h\n",
    # The block keeps its local command off: explicitly, and by not
    # allowing it (OpenSSH's default is no). A save must not turn it on.
    "local_command_off": (
        "Host t\n"
        "    HostName h\n"
        "    PermitLocalCommand no\n"
        "    LocalCommand /tmp/x\n"
    ),
    # The file's last line has no newline; a no-op save keeps it that way.
    "no_final_newline": "Host t\n    HostName h\n    User u",
    "local_command_default": "Host t\n    HostName h\n    LocalCommand /tmp/x\n",
    # An empty bind address listens on every interface; a bare port is left
    # to GatewayPorts (loopback here). Saving must not turn one into the other.
    "empty_bind": (
        "Host t\n"
        "    HostName h\n"
        "    GatewayPorts no\n"
        "    LocalForward :8080 localhost:80\n"
        "    RemoteForward :9000 localhost:9000\n"
        "    DynamicForward :1080\n"
        "    DynamicForward 1081\n"
    ),
    # The header as authored and a repeated one-value directive (ssh uses
    # the first Port) survive a save that does not touch them.
    "header": "host\tt # prod\n    HostName h\n    Port 2222\n    Port 22\n",
    # ProxyCommand comes first, so ssh uses it and ignores ProxyJump.
    "proxy_order": (
        "Host t\n"
        "    HostName h\n"
        "    User alice\n"
        "    ProxyCommand nc %h %p\n"
        "    ProxyJump j1\n"
    ),
}

# field change -> directives it may change (and must, see EXPECTED)
EDITS = {
    "nothing": ({}, set()),
    "username": ({"username": "bob"}, {"user"}),
    "hostname": ({"hostname": "h2"}, {"hostname"}),
    "port": ({"port": 2200}, {"port"}),
    "remote_command": ({"remote_command": "htop"}, {"remotecommand", "requesttty"}),
    "add_keys_to_agent": ({"add_keys_to_agent": "yes"}, {"addkeystoagent"}),
    "x11": ({"x11_forwarding": True}, {"forwardx11"}),
    # Two fields in one save: each line keeps its own place, so the jump
    # host cannot move ahead of an untouched ProxyCommand.
    "username_and_jump": (
        {"username": "bob", "proxy_jump": ["j2"]}, {"user", "proxyjump"},
    ),
}


# What ssh -G must show for the edited directives after the save: a save
# that dropped the edit would otherwise pass, changing nothing at all.
EXPECTED = {
    "username": {"user": ["bob"]},
    "hostname": {"hostname": ["h2"]},
    "port": {"port": ["2200"]},
    "remote_command": {"remotecommand": ["htop"]},
    "add_keys_to_agent": {"addkeystoagent": ["true"]},  # ssh -G spelling
    "x11": {"forwardx11": ["yes"]},
    "username_and_jump": {"user": ["bob"], "proxyjump": ["j2"]},
}


def _effective(config):
    out = subprocess.run(
        ["ssh", "-F", str(config), "-G", "t"], capture_output=True, text=True, timeout=30
    )
    assert out.returncode == 0, out.stderr
    values = {}
    for line in out.stdout.splitlines():
        key, _, value = line.partition(" ")
        values.setdefault(key, []).append(value)
    return values


def _save(config, change):
    record = load_ssh_configuration(config, isolated=True).connections[0]
    SshConfigStore(config, isolated=True).update(
        "t", {**record.data, "nickname": "t", **change},
        expected_generation=record.generation,
    )


@pytest.mark.parametrize("edit", sorted(EDITS))
@pytest.mark.parametrize("block", sorted(BLOCKS))
def test_one_field_edit_changes_only_that_setting(tmp_path, block, edit):
    change, allowed = EDITS[edit]
    config = tmp_path / "config"
    config.write_text(BLOCKS[block])
    before = _effective(config)

    _save(config, change)
    after = _effective(config)
    changed = {
        key for key in set(before) | set(after)
        if before.get(key) != after.get(key)
    }
    assert changed <= allowed, {key: (before.get(key), after.get(key)) for key in changed - allowed}
    for key, value in EXPECTED.get(edit, {}).items():
        if key == "proxyjump" and "proxycommand" in after:
            # A ProxyCommand ahead of the jump wins; ssh -G then shows no
            # jump at all. The line itself must still say j2.
            assert "ProxyJump j2" in config.read_text().replace("proxyjump", "ProxyJump")
            continue
        assert after.get(key) == value, (key, after.get(key))
    if not change:
        assert config.read_text() == BLOCKS[block]

    saved = config.read_text()
    _save(config, {})
    assert config.read_text() == saved


def test_edited_line_stays_in_place_and_others_keep_their_spelling(tmp_path):
    config = tmp_path / "config"
    config.write_text(BLOCKS["spellings"])
    _save(config, {"username": "bob"})
    lines = config.read_text().splitlines()
    assert lines[2].strip() == "User bob"
    assert [line for i, line in enumerate(lines) if i != 2] == [
        line for i, line in enumerate(BLOCKS["spellings"].splitlines()) if i != 2
    ]


def test_reordered_keys_are_written_in_the_new_order(tmp_path):
    # Key order is the order ssh tries them: a reorder is an edit, not
    # two unchanged lines that may keep their old positions.
    config = tmp_path / "config"
    config.write_text(BLOCKS["spellings"])
    record = load_ssh_configuration(config, isolated=True).connections[0]
    files = list(reversed(record.data["identity_files"]))
    _save(config, {"identity_files": files, "keyfile": files[0]})
    assert _effective(config)["identityfile"] == ["/tmp/k2", "/tmp/my key"]


def test_omitted_forward_bind_survives_gateway_ports(tmp_path):
    config = tmp_path / "config"
    config.write_text(
        "Host t\n    HostName h\n    GatewayPorts yes\n"
        "    LocalForward 8080 localhost:80\n    DynamicForward 1080\n"
    )
    before = _effective(config)
    _save(config, {"username": "bob"})
    after = _effective(config)
    assert after["localforward"] == before["localforward"] == ["8080 [localhost]:80"]
    assert after["dynamicforward"] == before["dynamicforward"]


def test_whitespace_inside_a_quoted_value_is_an_edit(tmp_path):
    # Two programs: "/tmp/proxy  helper" and "/tmp/proxy helper".
    config = tmp_path / "config"
    config.write_text('Host t\n    HostName h\n    ProxyCommand "/tmp/proxy  helper" %h %p\n')
    _save(config, {"proxy_command": '"/tmp/proxy helper" %h %p'})
    assert _effective(config)["proxycommand"] == ['"/tmp/proxy helper" %h %p']


def test_two_edits_keep_proxy_command_ahead_of_proxy_jump(tmp_path):
    config = tmp_path / "config"
    config.write_text(BLOCKS["proxy_order"])
    _save(config, {"username": "bob", "proxy_jump": ["j2"]})
    assert config.read_text() == BLOCKS["proxy_order"].replace(
        "User alice", "User bob"
    ).replace("ProxyJump j1", "ProxyJump j2")
    effective = _effective(config)
    assert effective["proxycommand"] == ["nc %h %p"]
    assert "proxyjump" not in effective


@pytest.mark.parametrize("alias", ["#db", "=db"])
def test_removing_a_name_from_a_shared_header_keeps_the_other_quoted(tmp_path, alias):
    config = tmp_path / "config"
    config.write_text(f'Host first "{alias}"\n    HostName h\n    User u\n')
    store = SshConfigStore(config, isolated=True)
    store.delete("first")
    assert config.read_text().splitlines()[0] == f'Host "{alias}"'
    out = subprocess.run(
        ["ssh", "-F", str(config), "-G", alias], capture_output=True, text=True, timeout=30
    )
    assert out.returncode == 0, out.stderr
    assert "user u" in out.stdout.splitlines()


def test_a_new_local_command_is_allowed_to_run(tmp_path):
    # Typing a command into an empty field means the user wants it to run.
    config = tmp_path / "config"
    config.write_text(BLOCKS["minimal"])
    _save(config, {"local_command": "echo hi"})
    effective = _effective(config)
    assert effective["localcommand"] == ["echo hi"]
    assert effective["permitlocalcommand"] == ["yes"]


@pytest.mark.parametrize("block", ["local_command_off", "local_command_default"])
def test_editing_a_disabled_local_command_keeps_it_disabled(tmp_path, block):
    config = tmp_path / "config"
    config.write_text(BLOCKS[block])
    _save(config, {"local_command": "/tmp/y"})
    effective = _effective(config)
    assert effective["localcommand"] == ["/tmp/y"]
    assert effective["permitlocalcommand"] == ["no"]


def test_empty_bind_address_survives_an_edit_of_another_forward(tmp_path):
    config = tmp_path / "config"
    config.write_text(BLOCKS["empty_bind"])
    record = load_ssh_configuration(config, isolated=True).connections[0]
    rules = [dict(rule) for rule in record.data["forwarding_rules"]]
    assert [rule["listen_addr"] for rule in rules] == ["*", "*", "*", ""]
    rules[-1]["listen_port"] = 1082
    _save(config, {"forwarding_rules": rules})
    effective = _effective(config)
    assert effective["localforward"] == ["[]:8080 [localhost]:80"]
    assert "LocalForward :8080 localhost:80" in config.read_text()
    assert effective["dynamicforward"][-1] == "1082"
    assert all(not spec.startswith("1080") for spec in effective["dynamicforward"])


def test_edit_matches_the_line_ssh_uses_not_an_ignored_repeat(tmp_path):
    # ssh takes the first ProxyJump/ProxyCommand line. The edited jump equals
    # the ignored repeat; pairing with it dropped the first line and handed
    # the route to ProxyCommand.
    config = tmp_path / "config"
    text = (
        "Host t\n    HostName h\n    ProxyJump b1\n"
        "    ProxyCommand nc %h %p\n    ProxyJump b2\n"
    )
    config.write_text(text)
    assert _effective(config)["proxyjump"] == ["b1"]
    _save(config, {"proxy_jump": ["b2"]})
    assert config.read_text() == text.replace("ProxyJump b1", "ProxyJump b2")
    effective = _effective(config)
    assert effective["proxyjump"] == ["b2"]
    assert "proxycommand" not in effective


@pytest.mark.parametrize("permit, remains", [("yes", False), ("no", True)])
def test_clearing_the_local_command(tmp_path, permit, remains):
    # The field wrote "PermitLocalCommand yes" with the command, and clearing
    # it removes both (the GUI contract). A "no" stays: without it, a
    # LocalCommand from a later Host * block would run.
    config = tmp_path / "config"
    text = f"Host t\n    HostName h\n    PermitLocalCommand {permit}\n    LocalCommand /tmp/x\n"
    config.write_text(text)
    _save(config, {"local_command": ""})
    expected = "Host t\n    HostName h\n"
    if remains:
        expected += f"    PermitLocalCommand {permit}\n"
    assert config.read_text() == expected
