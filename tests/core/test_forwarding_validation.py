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
