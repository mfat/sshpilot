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

# field change -> directives it may change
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
