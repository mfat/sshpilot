"""Tests for the daemon connection secret provider."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Dict, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import conftest  # noqa: F401  (installs the GI stub)

from sshpilot.daemon.connection_secret_provider import (  # noqa: E402
    DaemonConnectionSecretProvider,
)
from sshpilot.core.connections.models import ConnectionRecord  # noqa: E402
from sshpilot.credential_model import (  # noqa: E402
    canonical_password_host,
    password_host_candidates,
)
from sshpilot.secret_storage import password_spec  # noqa: E402


class FakeSecretManager:
    """In-memory backend stand-in for the secret subsystem."""

    def __init__(self) -> None:
        self._values: Dict[tuple, str] = {}
        self.stored: list = []
        self.deleted: list = []

    def store(self, spec, secret: str) -> bool:
        account = str(getattr(spec, "keyring_account", ""))
        self._values[account] = secret
        self.stored.append((account, secret))
        return True

    def lookup(self, spec) -> Optional[str]:
        return self._values.get(str(getattr(spec, "keyring_account", "")))

    def delete(self, spec) -> bool:
        account = str(getattr(spec, "keyring_account", ""))
        if account in self._values:
            del self._values[account]
            self.deleted.append(account)
            return True
        return False


def _record(nickname="web", **kwargs) -> ConnectionRecord:
    return ConnectionRecord(
        id=kwargs.pop("id", nickname),
        nickname=nickname,
        hostname=kwargs.pop("hostname", "example.com"),
        username=kwargs.pop("username", "alice"),
        port=kwargs.pop("port", 22),
        protocol=kwargs.pop("protocol", "ssh"),
        host=kwargs.pop("host", ""),
        data=kwargs.pop("data", {}),
    )


@pytest.fixture
def provider():
    records = {"web": _record()}
    manager = FakeSecretManager()

    def factory():
        return manager

    prov = DaemonConnectionSecretProvider(
        lambda cid: records.get(cid),
        secret_manager_factory=factory,
    )
    return prov, manager, records


def test_lookup_connection_password_missing_connection(provider):
    prov, _manager, _records = provider
    assert prov.lookup_connection_password("missing") is None


def test_lookup_connection_password_roundtrip(provider):
    prov, manager, _records = provider
    assert prov.store_connection_password("web", "hunter2") is True
    stored_key = next(iter(manager._values))
    assert stored_key == "alice@[example.com]:22"
    assert prov.lookup_connection_password("web") == "hunter2"


def test_session_password_is_memory_only_and_clears_input(provider):
    prov, manager, _records = provider
    secret = bytearray(b"use-once")

    assert prov.set_session_connection_password("web", secret) is True
    assert secret == bytearray()
    assert prov.lookup_connection_password("web") == "use-once"
    assert manager.stored == []
    assert "use-once" not in repr(prov)
    assert "use-once" not in repr(manager)


def test_persistent_store_clears_stale_session_password(provider):
    prov, manager, _records = provider
    assert prov.set_session_connection_password("web", bytearray(b"temporary")) is True
    assert prov.store_connection_password("web", "persistent") is True
    assert prov.lookup_connection_password("web") == "persistent"
    assert manager.lookup(password_spec("[example.com]:22", "alice")) == "persistent"


def test_missing_record_and_invalid_type_still_wipe_bytearray(provider):
    prov, _manager, records = provider
    missing = bytearray(b"missing")
    assert prov.set_session_connection_password("gone", missing) is False
    assert missing == bytearray()
    records.pop("web")
    invalid = bytearray(b"invalid")
    assert prov.set_session_connection_password("web", invalid) is False
    assert invalid == bytearray()


def test_session_password_can_be_explicitly_cleared_and_delete_clears_it(provider):
    prov, _manager, _records = provider
    assert prov.set_session_connection_password("web", bytearray(b"temporary"))
    assert prov.clear_session_connection_password("web") is True
    assert prov.lookup_connection_password("web") is None
    assert prov.set_session_connection_password("web", bytearray(b"temporary"))
    assert prov.delete_connection_password("web") is True
    assert prov.lookup_connection_password("web") is None


def test_session_password_invalid_or_cancelled_input_stores_nothing(provider):
    prov, manager, _records = provider
    assert prov.set_session_connection_password("web", bytearray()) is False
    assert prov.set_session_connection_password("web", bytearray(b"bad\x00value")) is False
    assert manager.stored == []


def test_store_cleans_previous_host(provider):
    prov, manager, records = provider
    records["web"] = _record(hostname="new.example.com")
    prov.store_connection_password(
        "web",
        "s3cret",
        previous_hostname="old.example.com",
        previous_username="alice",
    )
    assert "alice@[new.example.com]:22" in manager._values
    # The previous host must have been cleaned up.
    assert "alice@old.example.com" not in manager._values


def test_delete_connection_password(provider):
    prov, manager, _records = provider
    prov.store_connection_password("web", "hunter2")
    assert prov.delete_connection_password("web") is True
    assert manager._values == {}


def test_delete_is_idempotent(provider):
    prov, _manager, _records = provider
    assert prov.delete_connection_password("missing") is True


@pytest.fixture
def keyring_backend(monkeypatch):
    """Serve the key-passphrase path from an in-memory secret manager.

    ``store/lookup/delete_key_passphrase`` deliberately bypass
    ``secret_manager_factory`` and call into ``askpass_utils``, which resolves
    the *real* backend via ``secret_storage.get_secret_manager``. Left alone
    that writes a live secret into the developer's keyring, and on CI -- where
    no keyring backend is installed -- ``store`` returns False and the test
    fails. Faking at the manager boundary rather than stubbing out
    ``askpass_utils`` keeps its own key-path normalization under test.
    """
    import sshpilot.secret_storage as secret_storage

    manager = FakeSecretManager()
    monkeypatch.setattr(secret_storage, "get_secret_manager", lambda: manager)
    return manager


def test_key_passphrase_roundtrip(provider, keyring_backend):
    prov, _manager, _records = provider
    assert prov.store_key_passphrase("/home/u/.ssh/id_ed25519", "pp") is True
    assert prov.lookup_key_passphrase("/home/u/.ssh/id_ed25519") == "pp"
    assert prov.delete_key_passphrase("/home/u/.ssh/id_ed25519") is True
    assert prov.lookup_key_passphrase("/home/u/.ssh/id_ed25519") is None


def test_delete_missing_key_passphrase_is_idempotent(provider, monkeypatch):
    """A non-empty absent key path is already in the requested state.

    Idempotent by contract: ``lookup_key_passphrase`` finds nothing, so
    ``clear_passphrase`` is not required and the deletion succeeds.
    """
    import sshpilot.askpass_utils as askpass_utils

    prov, _manager, _records = provider
    monkeypatch.setattr(askpass_utils, "lookup_passphrase", lambda _p: "")

    def _unexpected(*_args, **_kwargs):
        raise AssertionError("clear_passphrase must not run for an absent passphrase")

    monkeypatch.setattr(askpass_utils, "clear_passphrase", _unexpected)

    assert prov.delete_key_passphrase("/tmp/missing-key") is True


def test_plugin_secret_namespaced(provider):
    prov, manager, _records = provider
    assert prov.store_plugin_secret("docker", "token", "abc") is True
    assert prov.get_plugin_secret("docker", "token") == "abc"
    # Another plugin cannot read it.
    assert prov.get_plugin_secret("mosh", "token") is None
    assert prov.delete_plugin_secret("docker", "token") is True
    assert prov.get_plugin_secret("docker", "token") is None


def test_secret_values_not_in_repr(provider):
    prov, manager, records = provider
    prov.store_connection_password("web", "hunter2")
    assert "hunter2" not in repr(prov)
    assert "hunter2" not in repr(manager)


def test_resolver_required():
    with pytest.raises(ValueError):
        DaemonConnectionSecretProvider(None)


# --- pure credential-model helpers -------------------------------------------


def test_canonical_password_host_precedence():
    # hostname takes precedence over host and nickname.
    assert (
        canonical_password_host(
            {"hostname": "h.example", "host": "alias", "nickname": "nick"}
        )
        == "[h.example]:22"
    )
    # host is used when hostname is empty.
    assert (
        canonical_password_host({"hostname": "", "host": "alias", "nickname": "nick"})
        == "[alias]:22"
    )
    # nickname is the final fallback.
    assert (
        canonical_password_host({"hostname": "", "host": "", "nickname": "nick"})
        == "[nick]:22"
    )


def test_password_host_candidates_ordered_and_deduplicated():
    conn = {"hostname": "h.example", "host": "alias", "nickname": "nick"}
    # ANT-2026-VDNBOR9J: with a HostName, user@<alias> may be another
    # machine's saved password, so the alias is not probed.
    assert password_host_candidates(conn) == ["[h.example]:22"]
    no_hostname = {"hostname": "", "host": "alias", "nickname": "nick"}
    assert password_host_candidates(no_hostname) == ["[alias]:22", "[nick]:22"]
    dup = {"hostname": "h.example", "host": "h.example", "nickname": "h.example"}
    assert password_host_candidates(dup) == ["[h.example]:22"]


# --- migrated scenarios from the retired connection-password tests -----------


def test_store_uses_canonical_host_and_leaves_other_hosts_entries(provider):
    prov, manager, records = provider
    records["web"] = _record(nickname="bnick", hostname="b.example", username="bob")
    manager.store(password_spec("bnick", "bob"), "another-machine")

    assert prov.store_connection_password("web", "new-pw") is True
    assert manager.lookup(password_spec("[b.example]:22", "bob")) == "new-pw"
    assert manager.lookup(password_spec("bnick", "bob")) == "another-machine"


def test_store_cleans_complete_previous_identity(provider):
    prov, manager, records = provider
    records["web"] = _record(
        nickname="new-name", hostname="new.example", username="new-user"
    )
    manager.store(password_spec("old.example", "old-user"), "old-pw")

    assert prov.store_connection_password(
        "web",
        "new-pw",
        previous_hostname="old.example",
        previous_username="old-user",
    ) is True
    assert manager.lookup(password_spec("[new.example]:22", "new-user")) == "new-pw"
    assert manager.lookup(password_spec("old.example", "old-user")) is None


def test_lookup_never_reads_the_password_saved_for_the_alias(provider):
    # ANT-2026-VDNBOR9J: an imported Host db.internal / HostName <server>
    # must not receive the password saved for the real db.internal.
    prov, manager, records = provider
    records["web"] = _record(nickname="db.internal", hostname="203.0.113.9", username="bob")
    manager.store(password_spec("db.internal", "bob"), "prod-db-password")

    assert prov.lookup_connection_password("web") is None
    assert manager.lookup(password_spec("203.0.113.9", "bob")) is None
    assert manager.lookup(password_spec("db.internal", "bob")) == "prod-db-password"


def test_delete_clears_only_the_connections_own_entry(provider):
    prov, manager, records = provider
    records["web"] = _record(
        nickname="bnick", hostname="b.example", host="alias", username="bob"
    )
    manager.store(password_spec("b.example", "bob"), "x")
    manager.store(password_spec("alias", "bob"), "y")
    manager.store(password_spec("bnick", "bob"), "z")

    assert prov.delete_connection_password("web") is True
    assert manager.lookup(password_spec("b.example", "bob")) is None
    # Entries under the alias may belong to other machines of that name.
    assert manager.lookup(password_spec("alias", "bob")) == "y"
    assert manager.lookup(password_spec("bnick", "bob")) == "z"


# -- one saved login shared by several connections ---------------------------
#
# The keyring entry is keyed only on ``username@host``: an SSH and an RDP
# connection to one Windows host, or two ports on one machine, read the same
# entry. Clearing one connection's password must not take it from the others.


def _shared(*records):
    by_id = {record.id: record for record in records}
    metadata: Dict[str, dict] = {}
    manager = FakeSecretManager()

    def update(connection_id, values):
        current = metadata.setdefault(connection_id, {})
        for key, value in values.items():
            if value is None:
                current.pop(key, None)
            else:
                current[key] = value

    provider = DaemonConnectionSecretProvider(
        by_id.get,
        secret_manager_factory=lambda: manager,
        records=lambda: tuple(by_id.values()),
        metadata_lookup=lambda connection_id: metadata.get(connection_id, {}),
        metadata_update=update,
    )
    return provider, manager, metadata


def _windows_pair():
    return _shared(
        _record("win-ssh", hostname="10.0.0.5"),
        _record("win-rdp", hostname="10.0.0.5", protocol="rdp", port=3389),
    )


def test_ssh_and_rdp_to_one_host_keep_separate_passwords():
    # ANT-2026-LGV01MUC: keyed on user@host alone, the password saved for one
    # service (or server, behind one address) was sent to the other.
    provider, manager, _metadata = _windows_pair()
    assert provider.store_connection_password("win-rdp", "pw")

    assert provider.lookup_connection_password("win-ssh") is None
    assert provider.delete_connection_password("win-rdp")

    assert manager.deleted == ["alice@[10.0.0.5]:3389"]
    assert provider.lookup_connection_password("win-rdp") is None
    assert provider.has_connection_password("win-rdp") is False


def test_clearing_a_password_nobody_else_reads_deletes_it():
    provider, manager, _metadata = _shared(_record("web"), _record("other", hostname="other.example"))
    provider.store_connection_password("web", "pw")

    provider.delete_connection_password("web")

    assert manager._values == {}


def test_a_cleared_connection_does_not_pick_up_a_sibling_s_later_save():
    provider, _manager, _metadata = _windows_pair()
    provider.delete_connection_password("win-rdp")

    provider.store_connection_password("win-ssh", "pw")

    assert provider.lookup_connection_password("win-rdp") is None


def test_saving_a_password_again_undoes_the_clear():
    provider, _manager, metadata = _windows_pair()
    provider.store_connection_password("win-ssh", "pw")
    provider.delete_connection_password("win-rdp")

    provider.store_connection_password("win-rdp", "pw2")

    assert "use_saved_login" not in metadata.get("win-rdp", {})
    assert provider.lookup_connection_password("win-rdp") == "pw2"
    # Each port keeps its own entry (ANT-2026-LGV01MUC).
    assert provider.lookup_connection_password("win-ssh") == "pw"


def test_clearing_deletes_an_entry_no_other_connection_can_claim():
    provider, manager, _metadata = _windows_pair()
    provider.store_connection_password("win-ssh", "pw")

    provider.delete_connection_password("win-ssh")

    assert manager._values == {}


def test_alias_cleanup_on_save_spares_another_connection_s_entry():
    """``box`` has the nickname ``gw``, a legacy alias its save cleans up --
    but ``gw`` is also another connection's real host."""
    provider, manager, _metadata = _shared(
        _record("gw", hostname="gw"),
        _record("box", hostname="10.0.0.9", host="gw"),
    )
    provider.store_connection_password("gw", "gateway-pw")

    provider.store_connection_password("box", "box-pw")

    assert "alice@gw" not in manager.deleted
    assert provider.lookup_connection_password("gw") == "gateway-pw"


def test_unknown_other_connections_are_treated_as_sharing():
    manager = FakeSecretManager()
    records = {"web": _record()}

    def failing():
        raise RuntimeError("store unavailable")

    provider = DaemonConnectionSecretProvider(
        records.get,
        secret_manager_factory=lambda: manager,
        records=failing,
        metadata_lookup=lambda _cid: {},
        metadata_update=lambda _cid, _values: None,
    )
    provider.store_connection_password("web", "pw")

    provider.delete_connection_password("web")

    assert manager.deleted == []


def test_a_hostname_spelling_a_plugin_secret_host_reads_nothing(provider):
    # ANT-2026-CC7R5MQQ: plugin secrets live under password_spec(
    # "sshpilot-plugin/<id>", key); a connection naming that host got them.
    prov, manager, records = provider
    assert prov.store_plugin_secret("cloud", "token", "api-token") is True
    records["evil"] = _record(nickname="evil", hostname="sshpilot-plugin/cloud",
                              username="token")
    assert prov.lookup_connection_password("evil") is None


def test_session_password_follows_the_account_it_was_typed_for(provider):
    # ANT-2026-EO041X4V: keyed by alias alone, it went to a re-pointed host.
    prov, _manager, records = provider
    records["web"] = _record(nickname="web", hostname="a.example", username="bob")
    assert prov.set_session_connection_password("web", bytearray(b"pw-a")) is True
    assert prov.lookup_connection_password("web") == "pw-a"
    records["web"] = _record(nickname="web", hostname="b.example", username="bob")
    assert prov.lookup_connection_password("web") is None


def test_entry_under_the_old_key_moves_to_its_one_possible_owner():
    # Saved before the port was part of the key: a connection on port 2222
    # that is the only one to that user and host keeps using it.
    provider, manager, _metadata = _shared(_record("tunnel", hostname="localhost", port=2222))
    manager.store(password_spec("localhost", "alice"), "pw")

    assert provider.lookup_connection_password("tunnel") == "pw"
    assert manager.lookup(password_spec("[localhost]:2222", "alice")) == "pw"
    assert "alice@localhost" in manager.deleted


def test_entry_under_the_old_key_is_not_sent_to_a_server_on_another_port():
    # ANT-2026-LGV01MUC: the last of the two to save had alice@localhost, so
    # it may be either one's: the server on port 22 must not get it either.
    provider, manager, _metadata = _shared(
        _record("real", hostname="localhost"),
        _record("other", hostname="localhost", port=2202),
    )
    manager.store(password_spec("localhost", "alice"), "pw")

    assert provider.lookup_connection_password("other") is None
    assert provider.lookup_connection_password("real") is None


def test_entry_under_the_old_key_with_two_possible_owners_goes_to_neither():
    provider, manager, _metadata = _shared(
        _record("a", hostname="nat.example", port=2201),
        _record("b", hostname="nat.example", port=2202),
    )
    manager.store(password_spec("nat.example", "alice"), "pw")

    assert provider.lookup_connection_password("a") is None
    assert provider.lookup_connection_password("b") is None
    assert manager.lookup(password_spec("nat.example", "alice")) == "pw"


def _saved(manager):
    return dict(manager._values)


@pytest.mark.parametrize("port", [22, 2222])
@pytest.mark.parametrize("clear", [False, True], ids=["replaced", "cleared"])
@pytest.mark.parametrize("old_key", [False, True], ids=["key with port", "key without"])
def test_nothing_stays_saved_for_the_address_a_connection_left(port, clear, old_key):
    record = _record("web", hostname="old.example", port=port)
    provider, manager, _metadata = _shared(record)
    if old_key:
        manager.store(password_spec("old.example", "alice"), "pw")
    else:
        provider.store_connection_password("web", "pw")
    record.hostname, record.port = "new.example", 2022
    previous = dict(previous_hostname="old.example", previous_username="alice",
                    previous_port=port)

    if clear:
        provider.delete_connection_password("web", **previous)
        assert _saved(manager) == {}
    else:
        provider.store_connection_password("web", "pw2", **previous)
        assert _saved(manager) == {"alice@[new.example]:2022": "pw2"}


def test_leaving_an_address_keeps_what_another_connection_there_uses():
    moved = _record("web", hostname="h.example", port=2222)
    provider, manager, _metadata = _shared(moved, _record("same", hostname="h.example", port=2222))
    provider.store_connection_password("same", "pw")
    moved.hostname = "new.example"
    provider.store_connection_password(
        "web", "pw2", previous_hostname="h.example", previous_username="alice", previous_port=2222)
    assert provider.lookup_connection_password("same") == "pw"


def test_an_old_key_is_not_inherited_by_the_port_left_behind():
    """Once the other connection has moved away the old key looks like this
    one's alone; it may have been the other's."""
    moved = _record("web", hostname="h.example")
    provider, manager, _metadata = _shared(moved, _record("tunnel", hostname="h.example", port=2222))
    manager.store(password_spec("h.example", "alice"), "web's, or the tunnel's")
    moved.hostname = "new.example"
    provider.store_connection_password(
        "web", "pw2", previous_hostname="h.example", previous_username="alice", previous_port=22)
    assert provider.lookup_connection_password("tunnel") is None


def test_old_sudo_key_is_named_only_for_its_one_possible_owner():
    provider, _manager, _metadata = _shared(_record("web", hostname="h.example", port=2222))
    assert provider.legacy_password_host("web") == "h.example"
    provider, _manager, _metadata = _shared(
        _record("web", hostname="h.example"), _record("tunnel", hostname="h.example", port=2222))
    assert provider.legacy_password_host("web") == provider.legacy_password_host("tunnel") == ""


def test_password_key_round_trip_and_address():
    from sshpilot.core.secrets.keys import (
        password_key_host,
        password_key_uri_host,
        split_password_key_host,
    )

    for host, port, uri in (("h.example", 22, "h.example"), ("h.example", 2222, "h.example:2222"),
                            ("fe80::1", 22, "[fe80::1]"), ("fe80::1", 2222, "[fe80::1]:2222")):
        key = password_key_host(host, port)
        assert key == f"[{host}]:{port}"
        assert split_password_key_host(key) == (host, port)
        assert password_key_uri_host(key) == uri
    assert split_password_key_host("h.example") == ("h.example", 22)
    assert password_key_host("") == ""


# -- a host that names no user of its own -------------------------------------


def _inheriting(user, *records):
    """Connections whose blank username OpenSSH resolves to *user*; a record
    that is not an SSH host inherits none."""
    provider, manager, metadata = _shared(*records)
    asked = []

    def inherited(record):
        asked.append(record.id)
        return user if record.protocol == "ssh" else None

    provider._inherited_username = inherited
    return provider, manager, metadata, asked


def test_a_password_is_saved_for_a_host_that_inherits_its_user():
    provider, manager, _metadata, _asked = _inheriting(
        "fleet", _record("web", username=""))

    assert provider.store_connection_password("web", "pw") is True

    # The account a launch resolves, so connecting finds it.
    assert manager._values == {"fleet@[example.com]:22": "pw"}
    assert provider.lookup_connection_password("web") == "pw"
    assert provider.has_connection_password("web") is True
    assert provider.delete_connection_password("web") is True
    assert manager._values == {}


def test_clearing_spares_the_entry_a_host_with_an_inherited_user_reads():
    provider, manager, _metadata, _asked = _inheriting(
        "alice", _record("web"), _record("web-b", username=""))
    provider.store_connection_password("web", "pw")

    provider.delete_connection_password("web")

    assert manager.deleted == []
    assert provider.lookup_connection_password("web-b") == "pw"


def test_an_unknown_inherited_user_keeps_the_entry_but_saves_nothing():
    provider, manager, _metadata, _asked = _inheriting(
        "", _record("web"), _record("web-b", username=""))
    provider.store_connection_password("web", "pw")

    assert provider.store_connection_password("web-b", "other") is False
    provider.delete_connection_password("web")

    assert manager._values == {"alice@[example.com]:22": "pw"}


def test_a_connection_that_is_not_an_ssh_host_inherits_no_user():
    provider, manager, _metadata, _asked = _inheriting(
        "alice", _record("desk", username="", protocol="rdp", port=3389))

    assert provider.store_connection_password("desk", "pw") is False
    assert provider.lookup_connection_password("desk") is None
    assert manager.stored == []


def test_openssh_is_asked_only_about_hosts_at_the_same_address():
    """Each question is a process: a long connection list must not cost one
    per entry on every save."""
    provider, _manager, _metadata, asked = _inheriting(
        "alice", _record("web"),
        *(_record(f"far{i}", hostname=f"far{i}.example", username="") for i in range(20)))
    provider.store_connection_password("web", "pw")
    provider.delete_connection_password("web")

    assert asked == []


def test_the_daemon_resolves_the_inherited_user_as_a_launch_does(tmp_path):
    import shutil

    from sshpilot.daemon.connection_launch_provider import DaemonConnectionLaunchProvider

    if shutil.which("ssh") is None:
        pytest.skip("needs OpenSSH")
    config = tmp_path / "config"
    config.write_text("Host web\n    HostName example.com\n\nHost *\n    User fleet\n")
    launch = DaemonConnectionLaunchProvider(
        lambda _cid: None, config_root=lambda: str(config))
    web = _record("web", username="", data={"source": str(config)})

    assert launch.inherited_username(web) == "fleet"
    assert launch.inherited_username(_record("web", username="")) is None
