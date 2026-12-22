"""The connection editor shows each protocol only what applies to it.

This pins the plugin side of the contract: which protocols opt out of the
pre-connection step, and the field-level rules the dialog relies on.
test_gui_protocol_dialog_scope.py drives the actual dialog, because
visibility, row placement and the protocol switch are widget behaviour that a
fake form cannot show.
"""

import pytest

from sshpilot.plugins.loader import ensure_builtin_protocols
from sshpilot.plugins.registry import protocol_registry


@pytest.fixture(scope="module")
def backends():
    ensure_builtin_protocols()
    return {b.protocol_id: b for b in protocol_registry().all()}


def _field_keys(backend):
    return {spec.key for spec in backend.connection_fields()}


def test_only_serial_opts_out_of_pre_connect(backends):
    assert {pid for pid, b in backends.items() if not b.pre_connect} == {"serial"}


def test_knock_and_wake_on_lan_follow_the_host_field(backends):
    # The dialog offers both only to protocols with a ``host`` to target.
    with_host = {pid for pid, b in backends.items() if "host" in _field_keys(b)}
    assert with_host == {"telnet", "mosh", "rdp"}


def test_rdp_refuses_a_password_it_would_not_send(backends):
    rdp = backends["rdp"]
    errors = rdp.validate({"host": "win", "password": "pw", "username": ""})
    assert any("username" in e for e in errors)
    assert not rdp.validate({"host": "win", "password": "pw", "username": "bob"})


def test_mosh_offers_the_password_its_ssh_bootstrap_uses(backends):
    spec = {s.key: s for s in backends["mosh"].connection_fields()}["password"]
    assert spec.kind == "password"
