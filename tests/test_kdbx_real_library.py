"""The KeePass backend against a real ``.kdbx`` file.

The other KDBX tests use a stand-in for pykeepass; what the library writes,
searches and refuses is only seen here.
"""
import os
import stat
import sys

import pytest

pykeepass = pytest.importorskip("pykeepass")

from sshpilot.secret_storage import (  # noqa: E402
    KdbxBackend,
    passphrase_spec,
    password_spec,
    sudo_password_spec,
)

SPECS = {
    "password": password_spec("host.example", "alice"),
    "password on another port": password_spec("[host.example]:2222", "alice"),
    "name with a quote": password_spec("o'brien.example", "alice"),
    "non-ASCII name": password_spec("büro.example", "jürgen"),
    "sudo": sudo_password_spec("host.example", "alice"),
    "key passphrase": passphrase_spec("/home/alice/.ssh/id_ed25519"),
}


@pytest.fixture
def vault(tmp_path, monkeypatch):
    path = tmp_path / "vault.kdbx"
    monkeypatch.setenv("SSHPILOT_KDBX_DATABASE", str(path))
    monkeypatch.delenv("SSHPILOT_KDBX_KEYFILE", raising=False)
    monkeypatch.delenv("SSHPILOT_KDBX_KEY", raising=False)
    assert KdbxBackend.create_database(str(path), "master")
    return path


def _unlocked():
    backend = KdbxBackend()
    assert backend.unlock("master")
    return backend


def test_secrets_survive_a_restart_and_can_be_replaced_and_deleted(vault):
    backend = _unlocked()
    for name, spec in SPECS.items():
        assert backend.store(spec, f"first {name}")
        assert backend.store(spec, f"secret {name}")
    again = _unlocked()
    for name, spec in SPECS.items():
        assert again.lookup(spec) == f"secret {name}"
    assert again.delete(SPECS["password"])
    final = _unlocked()
    assert final.lookup(SPECS["password"]) is None
    assert final.lookup(SPECS["password on another port"])
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(vault).st_mode) == 0o600


def test_a_wrong_master_password_opens_nothing(vault):
    _unlocked().store(SPECS["password"], "secret")
    backend = KdbxBackend()
    assert not backend.unlock("wrong")
    assert backend.lookup(SPECS["password"]) is None


def test_the_users_other_entries_are_never_read_or_changed(vault):
    title = SPECS["password"].keyring_account
    db = pykeepass.PyKeePass(str(vault), password="master")
    db.add_entry(db.root_group, title, "alice", "the user's own")
    db.save()
    backend = _unlocked()
    assert backend.lookup(SPECS["password"]) is None
    assert backend.store(SPECS["password"], "the app's")
    assert backend.delete(SPECS["password"])
    db = pykeepass.PyKeePass(str(vault), password="master")
    assert [e.password for e in db.entries if e.title == title] == ["the user's own"]


def test_a_change_made_in_keepassxc_is_read_and_kept(vault):
    backend = _unlocked()
    backend.store(SPECS["password"], "old")
    other = pykeepass.PyKeePass(str(vault), password="master")
    next(e for e in other.entries).password = "changed elsewhere"
    other.save()
    assert backend.lookup(SPECS["password"]) == "changed elsewhere"
    assert backend.store(SPECS["sudo"], "sudo")
    assert _unlocked().lookup(SPECS["password"]) == "changed elsewhere"
