"""Forwarding rule addresses and ports OpenSSH must never be given."""
# ANT-2026-ENFZ4I40: OpenSSH expands ${VAR} in a forward spec and sends the
# value to the server; a port OpenSSH cannot parse rejects the whole config.
import pytest as _pytest

from sshpilot.api.models.connections import validate_config_patch as _validate_patch
from sshpilot.ssh_config_formatter import format_ssh_config_entry as _format


@_pytest.mark.parametrize("rule", [
    {"type": "remote", "listen_address": "${SSHPILOT_KDBX_KEY}", "listen_port": 8080},
    {"type": "local", "listen_port": 8080, "remote_host": "%d", "remote_port": 80},
    {"type": "local", "listen_port": 8080, "remote_host": "a b", "remote_port": 80},
    {"type": "local", "listen_port": 99999, "remote_host": "localhost", "remote_port": 80},
])
def test_unsafe_forwarding_values_are_refused_and_never_written(rule):
    with _pytest.raises(ValueError):
        _validate_patch({"forwarding_rules": [rule]})
    written = _format({"nickname": "h", "hostname": "h.example",
                       "forwarding_rules": [dict(rule, listen_addr=rule.get("listen_address", ""))]})
    assert "Forward" not in written


def test_ordinary_forwarding_rule_is_written():
    rule = {"type": "local", "listen_addr": "127.0.0.1", "listen_port": 8080,
            "remote_host": "db.internal", "remote_port": 5432}
    _validate_patch({"forwarding_rules": [rule]})
    assert "LocalForward 127.0.0.1:8080 db.internal:5432" in _format(
        {"nickname": "h", "hostname": "h.example", "forwarding_rules": [rule]})


def test_saving_a_host_keeps_forwards_the_editor_cannot_show(tmp_path):
    """The user's own ``${VAR}`` and scoped-address forwards are OpenSSH's to
    expand; an unrelated save must not drop them from their config."""
    from sshpilot.core.connections.ssh_config_store import SshConfigStore

    kept = (
        "    LocalForward 8080 ${DBHOST}:80\n",
        "    LocalForward 9090 [fe80::1%eth0]:90\n",
        "    # sshpilot:DisabledForward LocalForward 7071 ${DBHOST}:71\n",
    )
    config = tmp_path / "config"
    config.write_text(
        "Host a\n    HostName 192.0.2.1\n" + "".join(kept)
        + "    LocalForward 7070 ok:70\n"
    )
    store = SshConfigStore(config)
    record = store.load().connections[0]
    assert [rule["listen_port"] for rule in record.data["forwarding_rules"]] == [7070]

    data = dict(record.data, hostname="192.0.2.2", host="192.0.2.2")
    prepared = store.prepare_update("a", data, expected_generation=None)
    store.commit_prepared(prepared)
    text = config.read_text()
    assert "HostName 192.0.2.2" in text
    for line in (*kept, "    LocalForward 7070 ok:70\n"):
        assert line in text
