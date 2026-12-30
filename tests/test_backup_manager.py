"""Tests for the .spbk credential gather/restore in BackupManager."""

import base64
import json
import sys
import types

import pytest

import sshpilot.backup_manager as bm
import sshpilot.credential_manager as cmod
import sshpilot.secret_storage as ss
import sshpilot.core.connections.repository as bm_repository
from sshpilot.api.models.secrets import (
    SecretTransferMessage,
    SecretTransferMessageCode,
)
from sshpilot.secret_storage import password_spec, sudo_password_spec
from sshpilot.backup_archive import read_spbk

PRIVATE_KEY = (b"-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEA\n"
               b"-----END OPENSSH PRIVATE KEY-----\n")
PUBLIC_KEY = b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5 alice@laptop\n"


class FakeMgr:
    """Minimal SecretManager stand-in: a dict store + the two lookups used here."""

    def __init__(self):
        self.data = {}

    def store(self, spec, secret):
        self.data[spec.keyring_account] = secret
        return True

    def lookup_everywhere(self, spec):
        v = self.data.get(spec.keyring_account)
        return (v, "libsecret") if v else None

    def all_available_backends(self):
        return []


class FakeConn:
    def __init__(self, nickname, hostname, username):
        self.nickname = nickname
        self.hostname = hostname
        self.host = ""
        self.username = username
        self.port = 22
        self.keyfile = ""
        self.identity_files = []

    def get_effective_host(self):
        return self.hostname


class FakeConfig:
    def get_setting(self, key, default=None):
        return default

    def get_default_config(self):
        return {"some": "config"}


class ModeConfig(FakeConfig):
    def __init__(self, config_file, isolated):
        self.config_file = str(config_file)
        self.config_data = {"ssh": {"use_isolated_config": isolated}}

    def get_setting(self, key, default=None):
        if key == "ssh.use_isolated_config":
            return self.config_data.get("ssh", {}).get("use_isolated_config", default)
        return default

    def load_json_config(self):
        with open(self.config_file, encoding="utf-8") as f:
            self.config_data = json.load(f)
        return self.config_data

    def get_default_config(self):
        return {"ssh": {"use_isolated_config": self.get_setting("ssh.use_isolated_config", False)}}


class FakeConnMgr:
    def __init__(self, conns, ssh_config_path="", known_hosts_path=None, isolated_mode=False):
        self._conns = conns
        self.ssh_config_path = ssh_config_path
        self.known_hosts_path = known_hosts_path
        self.isolated_mode = isolated_mode

    def get_connections(self):
        return list(self._conns)

    def load_ssh_config(self):
        pass


def test_restore_replace_keeps_current_default_mode(monkeypatch, tmp_path):
    """An isolated backup restored while in default mode stays in default mode AND never
    touches the user's global ~/.ssh/known_hosts (known_hosts is isolated-only)."""
    config_dir = tmp_path / "config"
    ssh_dir = tmp_path / "ssh"
    config_dir.mkdir()
    ssh_dir.mkdir()
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(config_dir))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(ssh_dir))

    config_file = config_dir / "config.json"
    config_file.write_text(
        json.dumps({"ssh": {"use_isolated_config": False}}),
        encoding="utf-8",
    )
    config = ModeConfig(config_file, isolated=False)
    ssh_config_path = ssh_dir / "config"
    known_hosts_path = ssh_dir / "known_hosts"
    known_hosts_path.write_text("EXISTING GLOBAL\n", encoding="utf-8")   # the user's real file
    mgr = bm.BackupManager(
        config,
        FakeConnMgr([], str(ssh_config_path), str(known_hosts_path), isolated_mode=False),
    )
    manifest = {
        "version": 1,
        "isolated_mode": True,
        "backup_options": {
            "app_settings": True,
            "ssh_config": True,
            "known_hosts": True,
            "secrets": False,
            "private_keys": False,
        },
        "ssh_config": "Host isolated-backup\n",
        "known_hosts": "isolated.example ssh-ed25519 AAAA\n",
        "app_config": {"ssh": {"use_isolated_config": True}, "ui": {"theme": "dark"}},
    }

    success, error = mgr._apply_parsed(manifest, mode="replace", create_backup=False)

    assert success, error
    assert ssh_config_path.read_text(encoding="utf-8") == "Host isolated-backup\n"
    # Global known_hosts is left exactly as it was — never overwritten in default mode.
    assert known_hosts_path.read_text(encoding="utf-8") == "EXISTING GLOBAL\n"
    restored_config = json.loads(config_file.read_text(encoding="utf-8"))
    assert restored_config["ssh"]["use_isolated_config"] is False
    assert restored_config["ui"]["theme"] == "dark"


def test_default_mode_export_excludes_global_known_hosts(monkeypatch, tmp_path):
    """A default-mode backup must never include the user's global ~/.ssh/known_hosts, even
    when the 'Known hosts' category is enabled."""
    config_dir = tmp_path / "config"
    ssh_dir = tmp_path / "ssh"
    config_dir.mkdir()
    ssh_dir.mkdir()
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(config_dir))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(ssh_dir))
    (ssh_dir / "known_hosts").write_text("global.example ssh-ed25519 ZZZ\n", encoding="utf-8")
    config_file = config_dir / "config.json"
    config_file.write_text(json.dumps({"ssh": {"use_isolated_config": False}}), encoding="utf-8")

    config = ModeConfig(config_file, isolated=False)
    mgr = bm.BackupManager(
        config,
        FakeConnMgr([], str(ssh_dir / "config"), str(ssh_dir / "known_hosts"),
                    isolated_mode=False),
    )
    path = str(tmp_path / "b.spbk")
    ok, err = mgr.export_backup(
        path, connections=[], passphrase=None,
        options={"app_settings": False, "ssh_config": False, "known_hosts": True,
                 "secrets": False, "private_keys": False})
    assert ok, err
    manifest = read_spbk(path)
    assert manifest["known_hosts"] is None     # the global file was NOT captured


def test_restore_replace_keeps_current_isolated_mode(monkeypatch, tmp_path):
    """A default backup restored while in isolated mode must stay in isolated mode."""
    config_dir = tmp_path / "config"
    default_ssh_dir = tmp_path / "ssh"
    config_dir.mkdir()
    default_ssh_dir.mkdir()
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(config_dir))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(default_ssh_dir))

    config_file = config_dir / "config.json"
    config_file.write_text(
        json.dumps({"ssh": {"use_isolated_config": True}}),
        encoding="utf-8",
    )
    config = ModeConfig(config_file, isolated=True)
    isolated_config_path = config_dir / "ssh_config"
    isolated_known_hosts_path = config_dir / "known_hosts"
    mgr = bm.BackupManager(
        config,
        FakeConnMgr(
            [],
            str(isolated_config_path),
            str(isolated_known_hosts_path),
            isolated_mode=True,
        ),
    )
    manifest = {
        "version": 1,
        "isolated_mode": False,
        "backup_options": {
            "app_settings": True,
            "ssh_config": True,
            "known_hosts": True,
            "secrets": False,
            "private_keys": False,
        },
        "ssh_config": "Host default-backup\n",
        "known_hosts": "default.example ssh-ed25519 BBBB\n",
        "app_config": {"ssh": {"use_isolated_config": False}, "ui": {"theme": "light"}},
    }

    success, error = mgr._apply_parsed(manifest, mode="replace", create_backup=False)

    assert success, error
    assert isolated_config_path.read_text(encoding="utf-8") == "Host default-backup\n"
    assert (
        isolated_known_hosts_path.read_text(encoding="utf-8")
        == "default.example ssh-ed25519 BBBB\n"
    )
    assert not (default_ssh_dir / "config").exists()
    restored_config = json.loads(config_file.read_text(encoding="utf-8"))
    assert restored_config["ssh"]["use_isolated_config"] is True
    assert restored_config["ui"]["theme"] == "light"


def test_spbk_export_gathers_selected_credentials_and_restores(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))   # no real config dir writes

    fake = FakeMgr()
    fake.data[password_spec("h.example", "alice").keyring_account] = "pw-a"
    fake.data[sudo_password_spec("h.example", "alice").keyring_account] = "sudo-a"
    # a secret for a connection NOT selected for export — must not be included
    fake.data[password_spec("other", "bob").keyring_account] = "pw-b"

    monkeypatch.setattr(cmod, "get_secret_manager", lambda: fake)      # export-side gather
    monkeypatch.setattr(ss, "get_secret_manager", lambda: fake)        # restore-side store

    selected = FakeConn("A", "h.example", "alice")
    other = FakeConn("B", "other", "bob")
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([selected, other]))

    path = str(tmp_path / "backup.spbk")
    ok, err = mgr.export_backup(path, connections=[selected], passphrase="secret")
    assert ok, err

    manifest = read_spbk(path, "secret")
    creds = {(c["type"], c["id"]): c for c in manifest["credentials"]}
    assert creds[("password", "alice@h.example")]["secret"] == "pw-a"
    assert creds[("sudo", "sudo:alice@h.example")]["secret"] == "sudo-a"
    assert ("password", "bob@other") not in creds         # non-selected connection excluded

    # Restore into an empty store.
    fake.data.clear()
    restored = mgr._restore_credentials(manifest)
    assert restored == 2
    assert fake.data[password_spec("h.example", "alice").keyring_account] == "pw-a"
    assert fake.data[sudo_password_spec("h.example", "alice").keyring_account] == "sudo-a"


def test_restore_count_reflects_failed_stores(monkeypatch, tmp_path):
    # A locked/unavailable backend makes store() return False; _restore_credentials returns the
    # number actually saved, so the UI can detect a partial restore (and prompt to unlock).
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))

    class LockedMgr(FakeMgr):
        def store(self, spec, secret):
            return False                          # e.g. a locked session vault

    monkeypatch.setattr(ss, "get_secret_manager", lambda: LockedMgr())
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    manifest = {"credentials": [
        {"id": "u@h", "type": "password", "host": "h", "username": "u", "secret": "pw"},
        {"id": "v@h", "type": "password", "host": "h", "username": "v", "secret": "pw2"},
    ]}
    assert mgr._restore_credentials(manifest) == 0     # nothing saved -> UI shows "0 of 2"

    # ...and when the backend works, all are restored.
    ok = FakeMgr()
    monkeypatch.setattr(ss, "get_secret_manager", lambda: ok)
    assert mgr._restore_credentials(manifest) == 2


def test_restore_preserves_local_secret_backend(monkeypatch, tmp_path):
    # The secrets.* subtree (backend choice + absolute vault paths) is machine-specific.
    # Restore must keep the LOCAL selection, not import the source machine's (which would point
    # the backend at a file that doesn't exist here and silently break autofill).
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))

    class LocalConfig(FakeConfig):
        def __init__(self):
            self.config_data = {"secrets": {"backend": "keepassxc",
                                            "keepassxc": {"database": "/home/me/local.kdbx"}}}

    mgr = bm.BackupManager(LocalConfig(), FakeConnMgr([]))
    imported = {"secrets": {"backend": "bitwarden", "bitwarden": {"profile": "/home/you/bw"}},
                "other": 1}
    out = mgr._app_config_for_restore(imported)
    assert out["secrets"]["backend"] == "keepassxc"                 # local kept
    assert out["secrets"]["keepassxc"]["database"] == "/home/me/local.kdbx"
    assert "bitwarden" not in out["secrets"]                         # source's not imported
    assert out["other"] == 1                                         # non-secret settings still flow


def test_restore_skips_existing_secrets(monkeypatch, tmp_path):
    # Non-destructive: a secret already present in the selected backend is left untouched,
    # counted as skipped, and never re-stored (can't clobber a rotated password).
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))

    class LookupMgr(FakeMgr):
        def lookup(self, spec):                   # selected-backend lookup used by the skip check
            return self.data.get(spec.keyring_account)

    stored = LookupMgr()
    monkeypatch.setattr(ss, "get_secret_manager", lambda: stored)
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    manifest = {"credentials": [
        {"id": "u@h", "type": "password", "host": "h", "username": "u", "secret": "new-u"},
        {"id": "v@h", "type": "password", "host": "h", "username": "v", "secret": "new-v"},
    ]}
    # Pre-seed one of them with a *different* (rotated) value that must survive.
    from sshpilot.credential_model import Credential, credential_to_spec
    existing_spec = credential_to_spec(Credential(
        id="u@h", type="password", host="h", username="u", secret="ROTATED", metadata={}))
    stored.data[existing_spec.keyring_account] = "ROTATED"

    restored = mgr._restore_credentials(manifest)
    assert restored == 1                          # only the absent 'v' was stored
    assert mgr.last_import_skipped_credentials == 1
    assert stored.data[existing_spec.keyring_account] == "ROTATED"   # not clobbered


def test_restore_reports_zero_for_non_persisting_backend(monkeypatch, tmp_path):
    # The "agent" backend's store() returns True but writes nothing. Restore must NOT count
    # those as successes; it reports 0 and flags that secrets were not persisted.
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))

    class AgentMgr(FakeMgr):
        def persists_secrets(self):
            return False
        def store(self, spec, secret):           # mimics SSHAgentBackend: lies about success
            return True

    stored = AgentMgr()
    monkeypatch.setattr(ss, "get_secret_manager", lambda: stored)
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    manifest = {"credentials": [
        {"id": "u@h", "type": "password", "host": "h", "username": "u", "secret": "pw"},
    ]}
    assert mgr._restore_credentials(manifest) == 0
    assert mgr.last_import_secrets_persisted is False
    assert stored.data == {}                       # store() was never actually called


def test_spbk_export_plaintext_when_no_passphrase(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    fake = FakeMgr()
    monkeypatch.setattr(cmod, "get_secret_manager", lambda: fake)
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    path = str(tmp_path / "plain.spbk")
    ok, err = mgr.export_backup(path, connections=[], passphrase=None)
    assert ok, err
    from sshpilot.backup_archive import spbk_is_encrypted
    assert spbk_is_encrypted(path) is False
    assert read_spbk(path)["credentials"] == []


def test_spbk_export_honors_category_options(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    ssh_config = tmp_path / "ssh_config"
    ssh_config.write_text("Host h.example\n", encoding="utf-8")
    (tmp_path / "config.json").write_text('{"theme": "dark"}', encoding="utf-8")

    fake = FakeMgr()
    fake.data[password_spec("h.example", "alice").keyring_account] = "pw-a"
    monkeypatch.setattr(cmod, "get_secret_manager", lambda: fake)

    selected = FakeConn("A", "h.example", "alice")
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([selected], str(ssh_config)))
    path = str(tmp_path / "options.spbk")
    ok, err = mgr.export_backup(
        path,
        connections=[selected],
        passphrase="secret",
        options={
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": False,
            "private_keys": False,
        },
    )
    assert ok, err

    manifest = read_spbk(path, "secret")
    assert manifest["backup_options"]["app_settings"] is False
    assert manifest["app_config"] == {}
    assert manifest["ssh_config"] == ""
    assert manifest["known_hosts"] is None
    assert manifest["credentials"] == []
    assert manifest["private_keys"] == []


def test_spbk_private_key_roundtrip_is_opt_in(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "config"))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(tmp_path))
    key_path = tmp_path / "id_ed25519"
    pub_path = tmp_path / "id_ed25519.pub"
    key_path.write_bytes(PRIVATE_KEY)
    pub_path.write_bytes(PUBLIC_KEY)
    key_path.chmod(0o600)

    selected = FakeConn("A", "h.example", "alice")
    selected.keyfile = str(key_path)
    selected.identity_files = [str(key_path)]
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([selected]))
    path = str(tmp_path / "keys.spbk")
    ok, err = mgr.export_backup(
        path,
        connections=[selected],
        passphrase="secret",
        options={
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": False,
            "private_keys": True,
        },
    )
    assert ok, err

    manifest = read_spbk(path, "secret")
    assert len(manifest["private_keys"]) == 1
    key_path.unlink()
    pub_path.unlink()

    success, error, restored, restored_keys = mgr.apply_imported_manifest(
        manifest,
        mode="replace",
        create_backup=False,
        restore_options={
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": False,
            "private_keys": True,
        },
    )
    assert success, error
    assert restored == 0
    assert restored_keys == 1
    assert key_path.read_bytes() == PRIVATE_KEY
    assert pub_path.read_bytes() == PUBLIC_KEY
    assert oct(key_path.stat().st_mode & 0o777) == "0o600"


def test_spbk_restore_clamps_private_key_permissions(monkeypatch, tmp_path):
    """Backed-up private key modes must not restore group/other access."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "config"))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(tmp_path))
    key_path = tmp_path / "id_ed25519"
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    manifest = {
        "version": 1,
        "format": "spbk",
        "backup_options": {
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": False,
            "private_keys": True,
        },
        "app_config": {},
        "private_keys": [{
            "path": str(key_path),
            "mode": 0o644,
            "content_b64": base64.b64encode(PRIVATE_KEY).decode(),
        }],
    }

    success, error, restored, restored_keys = mgr.apply_imported_manifest(
        manifest,
        mode="replace",
        create_backup=False,
        restore_options={
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": False,
            "private_keys": True,
        },
    )
    assert success, error
    assert restored == 0
    assert restored_keys == 1
    assert key_path.read_bytes() == PRIVATE_KEY
    assert oct(key_path.stat().st_mode & 0o777) == "0o600"


def _key_restore_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(home / ".ssh"))
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(home / ".config" / "sshpilot"))
    return home


def _files_under(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if not p.is_dir())


def test_private_key_restore_is_confined_to_the_key_directory(monkeypatch, tmp_path):
    """path/public_path/public_mode are backup data: nothing lands outside ~/.ssh or on a name
    OpenSSH reads as something else, the .pub sits next to its key and is never executable."""
    home = _key_restore_home(monkeypatch, tmp_path)
    (home / ".ssh" / "link").symlink_to(tmp_path / "dangling")
    key = base64.b64encode(PRIVATE_KEY).decode()
    pub = base64.b64encode(PUBLIC_KEY).decode()
    targets = [
        "/home/alice/.local/lib/python3.12/site-packages/x.pth",
        "/home/alice/.local/share/sshpilot/plugins/p/__init__.py",
        "/home/alice/.config/sshpilot/id_isolated",       # a key store in isolated mode only
        "/home/alice/.ssh/../.bash_aliases",
        "/home/alice/.ssh/link",
        str(tmp_path / "elsewhere"),
        "/home/alice/.ssh/rc",
        "/home/alice/.ssh/environment",
        "/home/alice/.ssh/config",
        "/home/alice/.ssh/Authorized_Keys",
    ]
    manifest = {"source_home": "/home/alice", "private_keys": [
        *({"path": path, "content_b64": key} for path in targets),
        {"path": "/home/alice/.ssh/work/id_ok", "content_b64": key,
         "public_path": "/home/alice/.local/bin/ssh", "public_content_b64": pub,
         "public_mode": 0o755},
    ]}
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    assert mgr._restore_private_keys(manifest) == (1, 0)
    assert _files_under(tmp_path) == [
        "home/.ssh/link", "home/.ssh/work/id_ok", "home/.ssh/work/id_ok.pub"]
    assert (home / ".ssh" / "work" / "id_ok.pub").read_bytes() == PUBLIC_KEY
    assert (home / ".ssh" / "work" / "id_ok.pub").stat().st_mode & 0o777 == 0o644


OTHER_PRIVATE_KEY = PRIVATE_KEY.replace(b"b3BlbnNzaC1rZXktdjEA", b"T1RIRVJLRVk=")


def _relocation_manifest(config_text, keys, source_home="/home/alice"):
    return {
        "version": 1, "format": "spbk", "source_home": source_home,
        "backup_options": {"app_settings": False, "ssh_config": True, "known_hosts": False,
                           "secrets": True, "private_keys": True},
        "app_config": {},
        "ssh_config_main_rel": "config",
        "ssh_config_files": {"config": config_text},
        "private_keys": [
            {"path": path, "mode": 0o600, "content_b64": base64.b64encode(content).decode(),
             "public_content_b64": base64.b64encode(PUBLIC_KEY).decode()}
            for path, content in keys],
    }


def _restore_relocation_manifest(home, manifest):
    mgr = bm.BackupManager(
        FakeConfig(), FakeConnMgr([], ssh_config_path=str(home / ".ssh" / "config")))
    success, error, _restored, restored_keys = mgr.apply_imported_manifest(
        manifest, mode="replace", create_backup=False,
        restore_options={"app_settings": False, "ssh_config": True, "known_hosts": False,
                         "secrets": False, "private_keys": True})
    assert success, error
    return mgr, restored_keys, (home / ".ssh" / "config").read_text()


def test_key_from_outside_the_key_directory_is_restored_into_it(monkeypatch, tmp_path):
    """A key kept outside ~/.ssh on the source cannot be restored where it was, so it goes into
    ~/.ssh and every IdentityFile spelling of its old path follows it."""
    home = _key_restore_home(monkeypatch, tmp_path)
    config = (
        "Host desk\n    IdentityFile /home/alice/keys/desk_key\n"
        "Host tilde\n    IdentityFile ~/keys/desk_key\n"
        'Host quoted\n    IdentityFile="/home/alice/keys/desk_key"\n'
        "Host other\n    IdentityFile ~/keys/not_in_backup\n"
        "Host remote\n    RemoteCommand cat /home/alice/keys/desk_key\n"
    )
    manifest = _relocation_manifest(config, [("/home/alice/keys/desk_key", PRIVATE_KEY)])

    _mgr, restored_keys, text = _restore_relocation_manifest(home, manifest)

    new_key = home / ".ssh" / "desk_key"
    assert restored_keys == 1
    assert new_key.read_bytes() == PRIVATE_KEY
    assert (home / ".ssh" / "desk_key.pub").read_bytes() == PUBLIC_KEY
    assert not (home / "keys").exists()
    assert text.count(f"IdentityFile {new_key}\n") == 3
    assert "IdentityFile ~/keys/not_in_backup\n" in text
    assert "RemoteCommand cat /home/alice/keys/desk_key\n" in text


def test_relocated_key_takes_a_new_name_beside_a_different_key(monkeypatch, tmp_path):
    home = _key_restore_home(monkeypatch, tmp_path)
    mine = home / ".ssh" / "desk_key"
    mine.write_bytes(OTHER_PRIVATE_KEY)
    manifest = _relocation_manifest(
        "Host desk\n    IdentityFile /home/alice/keys/desk_key\n",
        [("/home/alice/keys/desk_key", PRIVATE_KEY)])

    _mgr, restored_keys, text = _restore_relocation_manifest(home, manifest)

    assert mine.read_bytes() == OTHER_PRIVATE_KEY           # never overwritten
    renamed = home / ".ssh" / "desk_key-2"
    assert restored_keys == 1
    assert renamed.read_bytes() == PRIVATE_KEY
    assert f"IdentityFile {renamed}\n" in text


def test_relocated_key_reuses_an_identical_copy(monkeypatch, tmp_path):
    home = _key_restore_home(monkeypatch, tmp_path)
    (home / ".ssh" / "desk_key").write_bytes(PRIVATE_KEY)
    manifest = _relocation_manifest(
        "Host desk\n    IdentityFile /home/alice/keys/desk_key\n",
        [("/home/alice/keys/desk_key", PRIVATE_KEY)])

    mgr, restored_keys, text = _restore_relocation_manifest(home, manifest)

    assert (restored_keys, mgr.last_import_skipped_keys) == (0, 1)
    assert not (home / ".ssh" / "desk_key-2").exists()
    assert f"IdentityFile {home / '.ssh' / 'desk_key'}\n" in text


def test_key_already_at_its_original_location_stays_there(monkeypatch, tmp_path):
    """Restoring on a machine that still has the key where the config says changes nothing."""
    home = _key_restore_home(monkeypatch, tmp_path)
    (home / "keys").mkdir()
    (home / "keys" / "desk_key").write_bytes(PRIVATE_KEY)
    manifest = _relocation_manifest(
        "Host desk\n    IdentityFile /home/alice/keys/desk_key\n",
        [("/home/alice/keys/desk_key", PRIVATE_KEY)])

    mgr, restored_keys, text = _restore_relocation_manifest(home, manifest)

    assert (restored_keys, mgr.last_import_skipped_keys) == (0, 1)
    assert not (home / ".ssh" / "desk_key").exists()
    assert f"IdentityFile {home.as_posix()}/keys/desk_key\n" in text


def test_windows_key_outside_the_home_is_restored_into_the_key_directory(monkeypatch, tmp_path):
    home = _key_restore_home(monkeypatch, tmp_path)
    manifest = _relocation_manifest(
        "Host desk\n    IdentityFile D:\\keys\\desk_key\n",
        [("D:\\keys\\desk_key", PRIVATE_KEY)], source_home="C:\\Users\\alice")

    _mgr, restored_keys, _text = _restore_relocation_manifest(home, manifest)

    assert restored_keys == 1
    assert (home / ".ssh" / "desk_key").read_bytes() == PRIVATE_KEY


def test_relocated_key_name_never_takes_a_reserved_file(monkeypatch, tmp_path):
    home = _key_restore_home(monkeypatch, tmp_path)
    manifest = _relocation_manifest(
        "Host a\n    IdentityFile /home/alice/keys/config\n",
        [("/home/alice/keys/config", PRIVATE_KEY),
         ("/home/alice/keys/.hidden", OTHER_PRIVATE_KEY)])

    _mgr, restored_keys, text = _restore_relocation_manifest(home, manifest)

    assert restored_keys == 2
    assert (home / ".ssh" / "restored_config").read_bytes() == PRIVATE_KEY
    assert (home / ".ssh" / "restored_key").read_bytes() == OTHER_PRIVATE_KEY
    assert text.startswith("Host a\n    IdentityFile ")     # the main config, not a key


def test_relocated_key_passphrase_follows_the_key(monkeypatch, tmp_path):
    home = _key_restore_home(monkeypatch, tmp_path)

    class LookupMgr(FakeMgr):
        def lookup(self, spec):
            return self.data.get(spec.keyring_account)

    stored = LookupMgr()
    monkeypatch.setattr(ss, "get_secret_manager", lambda: stored)
    manifest = _relocation_manifest(
        "Host desk\n    IdentityFile /home/alice/keys/desk_key\n",
        [("/home/alice/keys/desk_key", PRIVATE_KEY)])
    manifest["credentials"] = [{
        "id": "/home/alice/keys/desk_key", "type": "key", "host": None, "username": None,
        "secret": "pp", "metadata": {"key_path": "/home/alice/keys/desk_key"}}]
    mgr = bm.BackupManager(
        FakeConfig(), FakeConnMgr([], ssh_config_path=str(home / ".ssh" / "config")))

    success, error, restored, _keys = mgr.apply_imported_manifest(
        manifest, mode="replace", create_backup=False,
        restore_options={"app_settings": False, "ssh_config": True, "known_hosts": False,
                         "secrets": True, "private_keys": True})

    assert success, error
    assert restored == 1
    accounts = list(stored.data)
    assert accounts == ["~/.ssh/desk_key"]


def test_private_key_restore_writes_key_material_only(monkeypatch, tmp_path):
    """A file in ~/.ssh may match the user's own ``Include`` glob, so what is restored there must
    not be readable as anything but a key."""
    home = _key_restore_home(monkeypatch, tmp_path)
    header = b"-----BEGIN OPENSSH PRIVATE KEY-----\n"
    hostile = [
        b'Match exec "touch /tmp/pwned"\n',
        header + b'Match exec "touch /tmp/pwned"\n',
        b"# " + header + b"Host *\n    ProxyCommand /tmp/pwned\n",
        header + b"ProxyCommand=/tmp/pwned\n",
        header + b"ProxyCommand\r/tmp/pwned\n",
        b'{"plugins": {"enabled": ["x"]}}\n',
    ]
    manifest = {"source_home": "/home/alice", "private_keys": [
        *({"path": f"/home/alice/.ssh/config.d/{n}", "content_b64": base64.b64encode(c).decode()}
          for n, c in enumerate(hostile)),
        {"path": "/home/alice/.ssh/config.d/id_ok",
         "content_b64": base64.b64encode(PRIVATE_KEY).decode(),
         "public_content_b64": base64.b64encode(hostile[0]).decode()},
    ]}
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    assert mgr._restore_private_keys(manifest) == (1, 0)
    assert _files_under(home) == [".ssh/config.d/id_ok"]

    for genuine in (
        PRIVATE_KEY, PUBLIC_KEY, PRIVATE_KEY.replace(b"\n", b"\r\n"), PRIVATE_KEY.rstrip(b"\n"),
        b"-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\n"
        b"DEK-Info: AES-128-CBC,83E8288B70623FE7\n\nAAAA/+==\n-----END RSA PRIVATE KEY-----\n",
        b"PuTTY-User-Key-File-3: ssh-ed25519\nEncryption: none\nComment: a key\n"
        b"Public-Lines: 1\nAAAA\nPrivate-Lines: 1\nAAAA\nPrivate-MAC: 00ff\n",
        b"---- BEGIN SSH2 PUBLIC KEY ----\nComment: \"a key\"\nAAAA\n---- END SSH2 PUBLIC KEY ----\n",
    ):
        assert bm._is_key_material(genuine)


def test_private_key_restore_into_isolated_key_store(monkeypatch, tmp_path):
    """Isolated mode keeps its keys in the app config dir, so they restore there too."""
    home = _key_restore_home(monkeypatch, tmp_path)
    manifest = {"source_home": "/home/alice", "private_keys": [
        {"path": "/home/alice/.config/sshpilot/id_isolated",
         "content_b64": base64.b64encode(PRIVATE_KEY).decode()},
        {"path": "/home/alice/.config/sshpilot/known_hosts",
         "content_b64": base64.b64encode(PUBLIC_KEY).decode()},
        {"path": "/home/alice/.config/sshpilot/ssh_config",
         "content_b64": base64.b64encode(PUBLIC_KEY).decode()},
    ]}
    mgr = bm.BackupManager(ModeConfig(tmp_path / "config.json", True))
    assert mgr._restore_private_keys(manifest) == (1, 0)
    assert _files_under(home) == [".config/sshpilot/id_isolated"]


def test_spbk_private_key_merge_skips_existing(monkeypatch, tmp_path):
    """Merge mode must not overwrite private keys that already exist on disk."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "config"))
    key_path = tmp_path / "id_ed25519"
    pub_path = tmp_path / "id_ed25519.pub"
    key_path.write_bytes(b"EXISTING PRIVATE\n")
    pub_path.write_bytes(b"EXISTING PUBLIC\n")

    selected = FakeConn("A", "h.example", "alice")
    selected.keyfile = str(key_path)
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([selected]))
    path = str(tmp_path / "keys.spbk")
    ok, err = mgr.export_backup(
        path,
        connections=[selected],
        passphrase="secret",
        options={
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": False,
            "private_keys": True,
        },
    )
    assert ok, err
    manifest = read_spbk(path, "secret")

    success, error, restored, restored_keys = mgr.apply_imported_manifest(
        manifest,
        mode="merge",
        create_backup=False,
        restore_options={
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": False,
            "private_keys": True,
        },
    )
    assert success, error
    assert restored == 0
    assert restored_keys == 0
    assert key_path.read_bytes() == b"EXISTING PRIVATE\n"
    assert pub_path.read_bytes() == b"EXISTING PUBLIC\n"


def test_spbk_replace_mode_never_overwrites_private_key(monkeypatch, tmp_path):
    """Data-loss red line: even in REPLACE mode an existing private key is left untouched;
    only keys whose path doesn't exist are written, and the rest are reported as skipped."""
    import base64
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "config"))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(tmp_path))
    key_path = tmp_path / "id_ed25519"
    pub_path = tmp_path / "id_ed25519.pub"
    key_path.write_bytes(b"EXISTING PRIVATE\n")
    pub_path.write_bytes(b"EXISTING PUBLIC\n")
    new_path = tmp_path / "id_new"

    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    manifest = {
        "version": 1, "format": "spbk",
        "backup_options": {"app_settings": False, "ssh_config": False, "known_hosts": False,
                           "secrets": False, "private_keys": True},
        "app_config": {},
        "private_keys": [
            {"path": str(key_path), "mode": 0o600,
             "content_b64": base64.b64encode(b"BACKUP DIFFERENT\n").decode(),
             "public_path": str(pub_path), "public_mode": 0o644,
             "public_content_b64": base64.b64encode(b"BACKUP PUB\n").decode()},
            {"path": str(new_path), "mode": 0o600,
             "content_b64": base64.b64encode(PRIVATE_KEY).decode()},
        ],
    }
    success, error, restored, restored_keys = mgr.apply_imported_manifest(
        manifest, mode="replace", create_backup=False,
        restore_options={"app_settings": False, "ssh_config": False, "known_hosts": False,
                         "secrets": False, "private_keys": True})
    assert success, error
    assert key_path.read_bytes() == b"EXISTING PRIVATE\n"     # NOT overwritten, despite replace
    assert pub_path.read_bytes() == b"EXISTING PUBLIC\n"      # nor its .pub
    assert new_path.read_bytes() == PRIVATE_KEY               # only the non-existing one written
    assert restored_keys == 1
    assert mgr.last_import_skipped_keys == 1                  # existing key protected + counted


def test_spbk_private_key_merge_skips_public_when_private_exists(monkeypatch, tmp_path):
    """Merge mode treats a private key and its .pub file as one skipped key-pair entry."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "config"))
    key_path = tmp_path / "id_ed25519"
    pub_path = tmp_path / "id_ed25519.pub"
    key_path.write_bytes(b"BACKUP PRIVATE\n")
    pub_path.write_bytes(b"BACKUP PUBLIC\n")

    selected = FakeConn("A", "h.example", "alice")
    selected.keyfile = str(key_path)
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([selected]))
    path = str(tmp_path / "keys.spbk")
    ok, err = mgr.export_backup(
        path,
        connections=[selected],
        passphrase="secret",
        options={
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": False,
            "private_keys": True,
        },
    )
    assert ok, err
    manifest = read_spbk(path, "secret")

    key_path.write_bytes(b"EXISTING PRIVATE\n")
    pub_path.unlink()

    success, error, restored, restored_keys = mgr.apply_imported_manifest(
        manifest,
        mode="merge",
        create_backup=False,
        restore_options={
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": False,
            "private_keys": True,
        },
    )
    assert success, error
    assert restored == 0
    assert restored_keys == 0
    assert key_path.read_bytes() == b"EXISTING PRIVATE\n"
    assert not pub_path.exists()


def test_spbk_private_key_merge_restores_missing(monkeypatch, tmp_path):
    """Merge mode still restores keys whose paths do not yet exist."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "config"))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(tmp_path))
    key_path = tmp_path / "id_ed25519"
    pub_path = tmp_path / "id_ed25519.pub"
    key_path.write_bytes(PRIVATE_KEY)
    pub_path.write_bytes(PUBLIC_KEY)

    selected = FakeConn("A", "h.example", "alice")
    selected.keyfile = str(key_path)
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([selected]))
    path = str(tmp_path / "keys.spbk")
    ok, err = mgr.export_backup(
        path,
        connections=[selected],
        passphrase="secret",
        options={
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": False,
            "private_keys": True,
        },
    )
    assert ok, err
    manifest = read_spbk(path, "secret")
    key_path.unlink()
    pub_path.unlink()

    success, error, restored, restored_keys = mgr.apply_imported_manifest(
        manifest,
        mode="merge",
        create_backup=False,
        restore_options={
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": False,
            "private_keys": True,
        },
    )
    assert success, error
    assert restored == 0
    assert restored_keys == 1
    assert key_path.read_bytes() == PRIVATE_KEY
    assert pub_path.read_bytes() == PUBLIC_KEY


def test_spbk_restore_honors_secret_option(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    fake = FakeMgr()
    monkeypatch.setattr(ss, "get_secret_manager", lambda: fake)

    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    manifest = {
        "version": 1,
        "format": "spbk",
        "backup_options": {
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": True,
            "private_keys": False,
        },
        "app_config": {},
        "credentials": [
            {"id": "u@h", "type": "password", "host": "h", "username": "u", "secret": "pw"},
        ],
    }
    success, error, restored, restored_keys = mgr.apply_imported_manifest(
        manifest,
        mode="replace",
        create_backup=False,
        restore_options={
            "app_settings": False,
            "ssh_config": False,
            "known_hosts": False,
            "secrets": False,
            "private_keys": False,
        },
    )
    assert success, error
    assert restored == 0
    assert restored_keys == 0
    assert fake.data == {}


# --- cross-device re-homing (P1) --------------------------------------------

def test_rebase_home_path_helper():
    assert bm._rebase_home_path(
        "/home/alice/.ssh/id", "/home/alice", "/home/bob") == "/home/bob/.ssh/id"
    assert bm._rebase_home_path(                       # outside source home -> unchanged
        "/etc/ssh/id", "/home/alice", "/home/bob") == "/etc/ssh/id"
    assert bm._rebase_home_path(                       # no recorded source home -> unchanged
        "/home/alice/.ssh/id", None, "/home/bob") == "/home/alice/.ssh/id"


def test_rebase_home_in_text_helper():
    txt = "Host x\n    IdentityFile /home/alice/.ssh/id\n"
    out = bm._rebase_home_in_text(txt, "/home/alice", "/home/bob")
    assert "/home/bob/.ssh/id" in out and "/home/alice" not in out
    assert bm._rebase_home_in_text(txt, None, "/home/bob") == txt   # no source home -> no-op


def test_private_key_restore_rehomes_to_current_home(monkeypatch, tmp_path):
    import base64
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "config"))
    newhome = tmp_path / "home_bob"
    newhome.mkdir()
    monkeypatch.setenv("HOME", str(newhome))
    monkeypatch.setenv("USERPROFILE", str(newhome))
    manifest = {
        "source_home": "/home/alice",
        "private_keys": [{
            "path": "/home/alice/.ssh/id_ed25519",
            "mode": 0o600,
            "content_b64": base64.b64encode(b"PRIVATE\n").decode(),
        }],
    }
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    written, skipped = mgr._restore_private_keys(manifest)
    assert (written, skipped) == (1, 0)
    dest = newhome / ".ssh" / "id_ed25519"
    assert dest.read_bytes() == b"PRIVATE\n"            # landed under THIS machine's home


def test_passphrase_credential_rehomed_to_current_home(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    newhome = tmp_path / "home_bob"
    newhome.mkdir()
    monkeypatch.setenv("HOME", str(newhome))
    monkeypatch.setenv("USERPROFILE", str(newhome))

    class LookupMgr(FakeMgr):
        def lookup(self, spec):
            return self.data.get(spec.keyring_account)

    stored = LookupMgr()
    monkeypatch.setattr(ss, "get_secret_manager", lambda: stored)
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    manifest = {"source_home": "/home/alice", "credentials": [{
        "id": "/home/alice/.ssh/id_ed25519", "type": "key",
        "host": None, "username": None, "secret": "pp",
        "metadata": {"key_path": "/home/alice/.ssh/id_ed25519"}}]}
    assert mgr._restore_credentials(manifest) == 1
    keys = list(stored.data.keys())
    # Filed as the app files it, which is this machine's home, never the source's.
    assert keys == ["~/.ssh/id_ed25519"]


@pytest.mark.parametrize("saved_under", ["~/.ssh/id_ed25519", "{home}/.ssh/id_ed25519"])
def test_restoring_on_the_same_machine_adds_no_second_passphrase(
    monkeypatch, tmp_path, saved_under
):
    """The backup names the key by its full path, the app files its
    passphrase under ``~``: the one already there was missed and doubled."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    class LookupMgr(FakeMgr):
        def lookup(self, spec):
            return self.data.get(spec.keyring_account)

    stored = LookupMgr()
    # The full path as this platform writes it (backslashes on Windows).
    path = str(home / ".ssh" / "id_ed25519")
    account = path if saved_under == "{home}/.ssh/id_ed25519" else saved_under
    stored.data[account] = "mine"
    monkeypatch.setattr(ss, "get_secret_manager", lambda: stored)
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    manifest = {"source_home": str(home), "credentials": [{
        "id": path, "type": "key", "host": None, "username": None,
        "secret": "old", "metadata": {"key_path": path}}]}

    assert mgr._restore_credentials(manifest) == 0
    assert mgr.last_import_skipped_credentials == 1
    assert stored.data == {account: "mine"}


# --- Include-aware config tree backup + fragment merge -----------------------

def _mk_config_tree(tmp_path):
    """A default-mode config root with a main file that Includes a fragment dir."""
    root = tmp_path / "dotssh"
    (root / "conf.d").mkdir(parents=True)
    main = root / "config"
    main.write_text("Include conf.d/*.conf\nHost existing-main\n    HostName m.example\n",
                    encoding="utf-8")
    (root / "conf.d" / "base.conf").write_text(
        "Host in-fragment\n    HostName f.example\n", encoding="utf-8")
    return root, main


def test_export_bundles_include_tree_and_skips_out_of_root(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "cfg"))
    root, main = _mk_config_tree(tmp_path)
    # An included file OUTSIDE the config root must be skipped (not bundled).
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "extra.conf").write_text("Host outside-host\n", encoding="utf-8")
    main.write_text(main.read_text() + f"Include {outside}/extra.conf\n", encoding="utf-8")

    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(main)))
    data = mgr._build_export_data({"app_settings": False, "ssh_config": True,
                                   "known_hosts": False, "secrets": False,
                                   "private_keys": False})
    tree = data["ssh_config_files"]
    frag_rel = "conf.d/base.conf"           # "/" on every OS, so restore elsewhere splits it
    assert set(tree) >= {"config", frag_rel}
    assert data["ssh_config_main_rel"] == "config"
    assert "Host in-fragment" in tree[frag_rel]
    assert any("extra.conf" in p for p in mgr.last_export_skipped_config_files)
    assert not any("outside-host" in c for c in tree.values())   # never bundled its content


def test_replace_restores_tree_rebased_and_maps_main(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "cfg"))
    newhome = tmp_path / "home_bob"
    newhome.mkdir()
    monkeypatch.setenv("HOME", str(newhome))
    monkeypatch.setenv("USERPROFILE", str(newhome))
    target_root = tmp_path / "dotssh"
    target_root.mkdir()
    main = target_root / "config"

    import_data = {
        "source_home": "/home/alice",
        "ssh_config_main_rel": "config",
        "ssh_config_files": {
            "config": "Host a\n    IdentityFile /home/alice/.ssh/id\n",
            "conf.d/work.conf": "Host work\n    HostName work.example\n",
        },
    }
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(main)))
    ok, err = mgr._import_replace(import_data, {"app_settings": False, "ssh_config": True,
                                               "known_hosts": False, "secrets": False,
                                               "private_keys": False})
    assert ok, err
    main_text = main.read_text()
    assert f"IdentityFile {newhome}/.ssh/id" in main_text     # home rebased
    assert "/home/alice" not in main_text
    assert (target_root / "conf.d" / "work.conf").read_text().count("Host work") == 1


def _replace_tree(tmp_path, import_data):
    target_root = tmp_path / "dotssh"
    target_root.mkdir()
    main = target_root / "config"
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(main)))
    ok, err = mgr._import_replace(import_data, {"app_settings": False, "ssh_config": True,
                                               "known_hosts": False, "secrets": False,
                                               "private_keys": False})
    assert ok, err
    return target_root


def test_windows_backup_fragment_keyed_with_backslash_restores_into_its_directory(
        monkeypatch, tmp_path):
    """Windows exports used to key Include fragments ``conf.d\\work.conf``; elsewhere that
    must still be the file conf.d/work.conf, or ``Include conf.d/*.conf`` finds no hosts."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "cfg"))
    root = _replace_tree(tmp_path, {
        "platform": "nt",
        "ssh_config_main_rel": "config",
        "ssh_config_files": {
            "config": "Include conf.d/*.conf\n",
            "conf.d\\work.conf": "Host db\n    HostName db.example\n",
        },
    })
    assert (root / "conf.d" / "work.conf").read_text() == "Host db\n    HostName db.example\n"
    assert _files_under(root) == ["conf.d/work.conf", "config"]


@pytest.mark.skipif(sys.platform == "win32",
                    reason="a backslash always separates directories on Windows")
def test_posix_backup_keeps_a_backslash_in_a_file_name(monkeypatch, tmp_path):
    """On POSIX a backslash is part of the name, so only a Windows backup splits on it."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "cfg"))
    root = _replace_tree(tmp_path, {
        "platform": "posix",
        "ssh_config_main_rel": "config",
        "ssh_config_files": {"config": "Include *\n", "odd\\name.conf": "Host odd\n"},
    })
    assert not (root / "odd").exists()


def test_export_includes_each_key_file_once_however_it_is_spelled(monkeypatch, tmp_path):
    home = _key_restore_home(monkeypatch, tmp_path)
    key = home / ".ssh" / "id_api"
    key.write_bytes(PRIVATE_KEY)
    conns = [
        types.SimpleNamespace(keyfile=str(key), identity_files=[]),
        types.SimpleNamespace(keyfile="~/.ssh/id_api", identity_files=[]),
        types.SimpleNamespace(keyfile="", identity_files=[f"{home}/.ssh/./id_api"]),
    ]
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    assert len(mgr._gather_private_keys(conns)) == 1


def test_replace_tree_never_writes_files_openssh_reserves(monkeypatch, tmp_path):
    """A "config fragment" named like sshd's per-user files is neither created nor replaced."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "cfg"))
    target_root = tmp_path / "dotssh"
    target_root.mkdir()
    main = target_root / "config"
    (target_root / "authorized_keys").write_text("ssh-ed25519 AAAA mine\n")

    import_data = {
        "ssh_config_main_rel": "config",
        "ssh_config_files": {
            "config": "Host a\n",
            "work/config": "Host work\n",
            "rc": "touch /tmp/pwned\n",
            "authorized_keys": "ssh-ed25519 AAAA theirs\n",
            "known_hosts": "a ssh-ed25519 AAAA\n",
        },
    }
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(main)))
    assert mgr._restore_ssh_tree(import_data, None, str(tmp_path))
    assert _files_under(target_root) == ["authorized_keys", "config", "work/config"]
    assert (target_root / "authorized_keys").read_text() == "ssh-ed25519 AAAA mine\n"


def test_merge_fragment_dedups_drops_globals_keeps_unindented(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "cfg"))
    root, main = _mk_config_tree(tmp_path)
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(main)))

    imported = (
        "Host in-fragment\n    HostName dup.example\n"        # exists (in a fragment) -> skip
        "Host newhost\nHostName n.example\nPort 2222\nUser alice\n"  # UNINDENTED -> keep whole
        "Host *\n    ProxyJump evil.example\n"               # wildcard/global -> drop
        "Match host foo\n    User m\n"                        # Match -> drop
        "Host existing-main brand-new\n    HostName x\n"      # partial collision -> split+report
    )
    mgr._merge_ssh_config_fragment(str(main), [imported])

    fragment = root / bm._IMPORT_FRAGMENT_NAME
    frag = fragment.read_text()
    assert "Host newhost" in frag and "Port 2222" in frag and "User alice" in frag  # not truncated
    assert "Host *" not in frag and "ProxyJump" not in frag         # global NOT injected
    assert "in-fragment" not in frag                                 # dedup saw the fragment
    # Partial collision: the new name is imported (split), the existing one is not re-added.
    assert "Host brand-new" in frag
    assert "existing-main" not in frag
    assert mgr.last_merge_dropped_globals >= 2                       # Host* + Match
    assert any("brand-new" in " ".join(p) for p in mgr.last_merge_collisions)
    # main gained exactly one Include for the fragment
    assert _fragment_includes(main.read_text()) == 1

    # Idempotent: re-importing the same hosts adds nothing (fragment is Include-resolved now).
    before = fragment.read_text()
    mgr._merge_ssh_config_fragment(str(main), [imported])
    assert fragment.read_text() == before
    assert _fragment_includes(main.read_text()) == 1


def test_merge_does_not_add_a_host_named_like_a_non_ssh_connection(monkeypatch, tmp_path):
    """ANT-2026-RJYEGISC: SSH aliases and non-SSH nicknames share one id
    space, so a Host block named like the user's telnet connection would take
    it over (and run its ProxyCommand) once the store reloads."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "cfg"))
    root, main = _mk_config_tree(tmp_path)
    store = _FakeConnectionStore({
        "version": 1, "groups": [], "root_connection_ids": ["router"], "metadata": [],
        "connections": [{"id": "router", "protocol": "telnet", "nickname": "router"}],
    })
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(main)),
                           connection_store=store)
    imported = {
        "ssh_config": "Host router\n    ProxyCommand touch /tmp/pwned\n"
                      "Host fresh\n    HostName fresh.example\n",
    }
    ok, err = mgr._import_merge(
        imported,
        {"ssh_config": True, "known_hosts": False, "app_settings": False},
        preexisting=store.snapshot_for_backup(),
    )
    assert ok, err
    frag = (root / bm._IMPORT_FRAGMENT_NAME).read_text()
    assert "Host fresh" in frag
    assert "router" not in frag and "ProxyCommand" not in frag


def test_merge_passes_the_store_as_it_was_before_the_import(monkeypatch, tmp_path):
    """The restore must know which connections the user already had, and
    that list has to be taken before the SSH config is written."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "cfg"))
    _root, main = _mk_config_tree(tmp_path)
    before = {"version": 1, "connections": [{"id": "existing-main", "protocol": "ssh"}],
              "groups": [], "root_connection_ids": ["existing-main"], "metadata": []}
    seen = {}

    class Store(_FakeConnectionStore):
        def restore_connection_store(self, section, *, mode="merge", preexisting=None):
            seen["preexisting"] = preexisting
            return super().restore_connection_store(section, mode=mode)

    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(main)),
                           connection_store=Store(before))
    monkeypatch.setattr(mgr, "_merge_app_config", lambda cfg: None)
    manifest = {
        "version": 1,
        "backup_options": {"app_settings": True, "ssh_config": True, "known_hosts": False,
                           "secrets": False, "private_keys": False},
        "ssh_config": "Host fresh\n    HostName fresh.example\n",
        "known_hosts": None,
        "app_config": {},
        "connection_store": {"version": 1, "connections": [], "groups": [],
                             "root_connection_ids": [], "metadata": []},
    }
    ok, err = mgr._apply_parsed(manifest, mode="merge", create_backup=False)
    assert ok, err
    assert seen["preexisting"] is before


def test_merge_no_double_include_when_glob_already_covers(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "cfg"))
    root = tmp_path / "dotssh"
    root.mkdir()
    main = root / "config"
    # A glob that will already cover the sshPilot fragment once it's written.
    main.write_text("Include *.conf\nHost keep\n    HostName k.example\n", encoding="utf-8")
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(main)))
    mgr._merge_ssh_config_fragment(str(main), ["Host newone\n    HostName n.example\n"])
    assert (root / bm._IMPORT_FRAGMENT_NAME).exists()
    # No explicit Include added because `Include *.conf` already resolves the fragment.
    assert "sshpilot-imported.conf" not in main.read_text()


def _fragment_includes(text: str) -> int:
    """Include lines for the import fragment. The path is absolute under a
    root outside ~/.ssh (these tests), where OpenSSH would look for a relative
    one in ~/.ssh and miss the file."""
    return sum(
        1
        for line in text.splitlines()
        if line.strip().startswith("Include ")
        and line.strip().endswith(bm._IMPORT_FRAGMENT_NAME)
    )


NEWONE = "Host newone\n    HostName n.example\n    User imported\n    Port 2222\n"


def _config_with_fragment(tmp_path, main_text, fragment_text=None):
    """A config whose ``@F@`` is the import fragment's path, and a manager for it."""
    if sys.platform == "win32":
        # pytest's folder gives its files an ACL OpenSSH refuses to include.
        from sshpilot.platform.windows.acl import drop_owner_rights

        drop_owner_rights(tmp_path)
    root = tmp_path / "dotssh"
    root.mkdir()
    main, fragment = root / "config", root / bm._IMPORT_FRAGMENT_NAME
    # newline="": Windows would turn a test's own "\r\n" into "\r\r\n".
    main.write_text(main_text.replace("@F@", fragment.as_posix()), encoding="utf-8", newline="")
    main.chmod(0o600)
    if fragment_text is not None:
        fragment.write_text(fragment_text, encoding="utf-8")
        fragment.chmod(0o600)
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(main)))
    return mgr, main, fragment


def _resolved(main, host="newone"):
    """(user, hostname, port) as OpenSSH itself resolves *host*."""
    import shutil
    import subprocess

    if not shutil.which("ssh"):
        pytest.skip("needs the OpenSSH client")
    result = subprocess.run(["ssh", "-F", str(main), "-G", host], text=True,
                            capture_output=True, stdin=subprocess.DEVNULL)
    assert result.returncode == 0, result.stderr
    values = dict(line.split(" ", 1) for line in result.stdout.splitlines() if " " in line)
    return values["user"], values["hostname"], values["port"]


IMPORTED = ("imported", "n.example", "2222")
STAR = "Host *\n    User star\n    Port 99\n"


def test_merge_includes_the_fragment_above_every_block(tmp_path):
    """#1492: below a Host block the Include applies to that host only, and
    below ``Host *`` the imported settings lose to it."""
    mine = "Host existing\n    HostName e.example\n\n" + STAR
    mgr, main, fragment = _config_with_fragment(tmp_path, mine)
    for _again in range(2):  # a second import changes nothing
        mgr._merge_ssh_config_fragment(str(main), [NEWONE])
        assert main.read_text() == (
            f"# Added by sshPilot import\nInclude {fragment.as_posix()}\n\n{mine}")
    assert fragment.read_text() == f"# SSH hosts imported by sshPilot\n\n{NEWONE}"
    assert _resolved(main) == IMPORTED
    assert _resolved(main, "existing") == ("star", "e.example", "99")


@pytest.mark.parametrize("placed", [
    "# Added by sshPilot import\nInclude @F@\n",                      # up to v5.8.4
    "# Added by sshPilot import\nMatch all\n    Include @F@\n",       # up to v6.6.10
    "Match all\n    Include @F@\n",                                   # comment lost to an edit
])
def test_an_import_without_new_hosts_moves_an_old_include(tmp_path, placed):
    before, after = STAR + "\n", "\n# mine\nHost last\n    HostName l.example\n"
    mgr, main, fragment = _config_with_fragment(tmp_path, before + placed + after, NEWONE)
    mgr._merge_ssh_config_fragment(str(main), [NEWONE])
    assert main.read_text() == (
        f"# Added by sshPilot import\nInclude {fragment.as_posix()}\n\n{before}{after}")
    assert _resolved(main) == IMPORTED


def test_moving_the_include_keeps_the_rest_of_its_block(tmp_path):
    mgr, main, fragment = _config_with_fragment(
        tmp_path, "Host a\r\n    User a\r\nMatch all\r\n    Include @F@\r\n    Port 7\r\n", NEWONE)
    mgr._merge_ssh_config_fragment(str(main), [NEWONE])
    assert main.read_bytes().endswith(
        b"\n\nHost a\r\n    User a\r\nMatch all\r\n    Port 7\r\n")
    assert _fragment_includes(main.read_text()) == 1


@pytest.mark.parametrize("mine", [
    "IgnoreUnknown UseKeychain\nHost a\n    UseKeychain yes\n",
    "IgnoreUnknown UseKeychain",
    "Host *\n    IgnoreUnknown UseKeychain\n    UseKeychain yes\n",
    "Host *\n    IgnoreUnknown UseKeychain\nMatch all\n    Include @F@\n",
])
def test_the_include_stays_below_ignoreunknown(tmp_path, mine):
    """OpenSSH refuses the whole config over an unknown option it reads first."""
    mgr, main, _fragment = _config_with_fragment(
        tmp_path, mine, NEWONE if "@F@" in mine else None)
    mgr._merge_ssh_config_fragment(
        str(main), ["Host mac\n    HostName m.example\n    UseKeychain yes\n"])
    text = main.read_text()
    assert text.index("IgnoreUnknown") < text.index("Include ")
    assert _resolved(main, "mac")[1] == "m.example"


@pytest.mark.parametrize("mine", [
    "Host a\n    HostName a.example\n",                    # the user removed the line
    "Host a\n    HostName a.example\n    Include other.conf @F@\n",  # the user's own line
    "Compression yes\nInclude @F@\nHost a\n",             # already above every block
])
def test_an_import_without_new_hosts_leaves_other_configs_alone(tmp_path, mine):
    mgr, main, _fragment = _config_with_fragment(tmp_path, mine, NEWONE)
    before = main.read_bytes()
    mgr._merge_ssh_config_fragment(str(main), ["Host a\n    HostName a.example\n"])
    assert main.read_bytes() == before


GUARDED = "\n# Added by sshPilot import\nMatch all\n    Include @F@\n"
PROD = "Host prod\n    HostName old.example\n    User old\n"


@pytest.mark.parametrize("mine", [
    "Host prod\n    HostName current.example\n    User me\n",
    "Match originalhost other,prod\n    HostName current.example\n    User me\n",
])
@pytest.mark.parametrize("new_host", [False, True])
def test_the_users_own_host_wins_over_an_imported_one_of_the_same_name(tmp_path, mine, new_host):
    mgr, main, _fragment = _config_with_fragment(tmp_path, mine + GUARDED, PROD)
    before = main.read_bytes()
    mgr._merge_ssh_config_fragment(str(main), [PROD + (NEWONE if new_host else "")])
    assert main.read_bytes() == before
    assert _resolved(main, "prod") == ("me", "current.example", "22")
    if new_host:
        assert _resolved(main) == IMPORTED


PROD_DB = "Host prod-db\n    HostName old.example\n    User old\n"


@pytest.mark.parametrize("rule, wins", [
    ("Match originalhost prod-*", True),
    ("Match originalhost=prod-*", True),
    ('Match user * originalhost "web,prod-??"', True),
    ("Host prod-* !prod-web", True),
    ("Host ???????", True),                              # a length, not every host
    ("Match originalhost ???????", True),
    ("Host ?*", False),
    ("Match originalhost *", False),
    ("Host prod-* !prod-db", False),
    ("Match originalhost prod-*,!prod-db", False),
    ("Match originalhost web-*", False),
    ("Host *", False),
    ("Host * !web", False),
])
@pytest.mark.parametrize("state", ["guarded", "top", "fresh"])
def test_a_rule_for_some_hosts_wins_over_an_import_and_a_catch_all_does_not(
        tmp_path, rule, wins, state):
    """#1492. Re-imported, new beside an Include at the top, or first import."""
    mine = f"{rule}\n    HostName current.example\n    User me\n"
    text = {"guarded": mine + GUARDED, "top": "Include @F@\n" + mine, "fresh": mine}[state]
    fragment_text = {"guarded": PROD_DB, "top": "Host z\n    User z\n", "fresh": None}[state]
    mgr, main, _fragment = _config_with_fragment(tmp_path, text, fragment_text)
    before = _resolved(main, "prod-db")
    imported = PROD_DB + (NEWONE if state != "guarded" else "")
    for _again in range(2):
        mgr._merge_ssh_config_fragment(str(main), [imported])
        after = _resolved(main, "prod-db")
        if wins:
            assert after == before == ("me", "current.example", "22")
        else:
            assert after == ("old", "old.example", "22")
        if state != "guarded":
            assert _resolved(main) == IMPORTED


@pytest.mark.parametrize("imported, prod_db", [
    (PROD_DB.replace("old", "new"), ("new", "new.example", "22")),   # same name, newer address
    ("", None),                                                      # unrelated import
])
def test_an_old_import_whose_include_was_removed_stays_disconnected(tmp_path, imported, prod_db):
    mgr, main, fragment = _config_with_fragment(tmp_path, "Host other\n    User me\n", PROD_DB)
    wanted = prod_db or _resolved(main, "prod-db")
    for _again in range(2):
        mgr._merge_ssh_config_fragment(str(main), [imported + NEWONE])
        assert _resolved(main, "prod-db") == wanted
        assert _resolved(main) == IMPORTED
        assert _fragment_includes(main.read_text()) == 0
        assert fragment.read_text() == PROD_DB


@pytest.mark.parametrize("headers", [
    ["abc prod-1", "abc"],
    ["abc", "abc prod-1"],
    ["abc", "abc link", "link prod-1"],      # joined only through the block between
    ["abc", "link prod-1", "abc link"],
], ids=["ruled first", "ruled last", "chain", "chain mixed"])
@pytest.mark.parametrize("include", ["", "Include @F@\n"], ids=["fresh", "top"])
def test_blocks_sharing_an_imported_host_keep_their_order(tmp_path, headers, include):
    """One of them goes to the main file for its name prod-1; so must all."""
    mgr, main, _fragment = _config_with_fragment(
        tmp_path, include + "Host prod-*\n    User me\n",
        "Host z\n    User z\n" if include else None)
    imported = "".join(f"Host {header}\n    HostName h{index}.example\n"
                       for index, header in enumerate(headers))
    for _again in range(2):
        mgr._merge_ssh_config_fragment(str(main), [imported + NEWONE])
        assert _resolved(main, "abc")[1] == "h0.example"
        for name in ("link", "prod-1"):
            first = next((i for i, h in enumerate(headers) if name in h.split()), None)
            if first is not None:
                assert _resolved(main, name)[1] == f"h{first}.example"
        assert _resolved(main, "prod-1")[0] == "me"
        assert _resolved(main) == IMPORTED
        assert mgr._fragment_include_place(main.read_text(), str(_fragment)) == "top"


def test_reimport_does_not_start_a_rule_for_the_imported_address(tmp_path):
    """OpenSSH reads the rule before it knows the address, so it does not
    apply. With the import read first it would."""
    mgr, main, _fragment = _config_with_fragment(
        tmp_path, "Match host *.example\n    Port 99\n" + GUARDED,
        "Host prod-db\n    HostName old.example\n    User old\n")
    mgr._merge_ssh_config_fragment(str(main), [PROD_DB])
    assert _resolved(main, "prod-db") == ("old", "old.example", "22")


@pytest.mark.parametrize("include", ["Host other\n    Include @F@\n", ""], ids=["block", "gone"])
@pytest.mark.parametrize("old", [PROD_DB, "Host *\n    HostName old.example\n"])
def test_new_hosts_do_not_wake_a_conflicting_old_import(tmp_path, include, old):
    mine = "Host prod-db\n    User me\n" + include
    mgr, main, fragment = _config_with_fragment(tmp_path, mine, old)
    text = main.read_text()
    for _again in range(2):
        mgr._merge_ssh_config_fragment(str(main), [NEWONE])
        assert _resolved(main, "prod-db") == ("me", "prod-db", "22")
        assert _resolved(main) == IMPORTED
        assert main.read_text() == f"{text}\n{NEWONE}"
        assert fragment.read_text() == old


@pytest.mark.parametrize("rule", ["Host *\n    User rule\n", "Match all\n    User rule\n"])
def test_a_rule_added_to_the_fragment_does_not_take_over(tmp_path, rule):
    mgr, main, _fragment = _config_with_fragment(
        tmp_path, "Host a\n    User me\n" + GUARDED, NEWONE + rule)
    mgr._merge_ssh_config_fragment(str(main), [NEWONE])
    assert _resolved(main, "a")[0] == "me"


@pytest.mark.parametrize("place", [None, "bare", GUARDED])
def test_a_hosts_own_ignoreunknown_is_not_replaced(tmp_path, place):
    """Only the first IgnoreUnknown OpenSSH reads counts."""
    mine = ("Host specific\n    IgnoreUnknown FooBar\n    FooBar yes\n    User me\n"
            "Host *\n    IgnoreUnknown UseKeychain\n")
    old = {None: "", "bare": "Include @F@\n"}.get(place, place)
    mgr, main, _fragment = _config_with_fragment(tmp_path, mine + old, NEWONE if place else None)
    mgr._merge_ssh_config_fragment(str(main), [NEWONE])
    assert _resolved(main, "specific")[0] == "me"
    assert _fragment_includes(main.read_text()) == 1
    assert mgr._fragment_include_place(main.read_text(), str(_fragment)) == "guarded"


def test_an_include_of_a_same_named_file_elsewhere_is_kept(tmp_path):
    team = tmp_path / "team"
    team.mkdir()
    other = team / bm._IMPORT_FRAGMENT_NAME
    other.write_text("User teamuser\n", encoding="utf-8")
    other.chmod(0o600)
    mine = f"Host work\n    Include {other.as_posix()}\n"
    mgr, main, fragment = _config_with_fragment(tmp_path, mine, NEWONE)
    mgr._merge_ssh_config_fragment(str(main), ["Host work\n    User x\n"])
    assert main.read_text() == mine                     # nothing of ours to move
    fragment.write_text("# SSH hosts imported by sshPilot\n", encoding="utf-8")
    mgr._merge_ssh_config_fragment(str(main), ["Host two\n    HostName t.example\n"])
    assert mine in main.read_text() and f"Include {fragment.as_posix()}\n" in main.read_text()
    assert _resolved(main, "work")[0] == "teamuser"


def test_a_relative_include_of_an_older_release_is_recognised(tmp_path):
    mgr, main, fragment = _config_with_fragment(
        tmp_path, "Host a\n    User me\n\n# Added by sshPilot import\n"
        "Include sshpilot-imported.conf\n", NEWONE)
    mgr._merge_ssh_config_fragment(str(main), [NEWONE])
    assert main.read_text() == (f"# Added by sshPilot import\nInclude {fragment.as_posix()}\n\n"
                                "Host a\n    User me\n\n")
    assert _resolved(main) == IMPORTED


# --- SSH config stanza splitter (header-boundary, not indentation) -----------

def test_iter_config_stanzas_boundaries_and_kinds():
    text = (
        "Compression yes\n"                       # leading global
        "Host a b\n    HostName a.ex\n"            # host, multi-pattern
        "Host c\nHostName c.ex\nPort 2222\n"       # host, UNINDENTED options
        "Match host d\n    User x\n"               # match
    )
    stanzas = list(bm._iter_config_stanzas(text))
    kinds = [k for k, _p, _b in stanzas]
    assert kinds == ["global", "host", "host", "match"]
    # multi-pattern captured fully
    assert stanzas[1][1] == ["a", "b"]
    # unindented host keeps ALL its option lines (the old parser dropped these)
    c_block = "\n".join(stanzas[2][2])
    assert "Port 2222" in c_block and "HostName c.ex" in c_block


def test_ssh_keyword_variants():
    assert bm._ssh_keyword("Host x") == "host"
    assert bm._ssh_keyword("Host=x") == "host"
    assert bm._ssh_keyword("  Host = x") == "host"
    assert bm._ssh_keyword("\tHostName y") == "hostname"
    assert bm._ssh_keyword("# comment") == ""
    assert bm._ssh_keyword("") == ""


def test_wildcard_pattern_detection():
    assert bm._is_wildcard_pattern("*")
    assert bm._is_wildcard_pattern("prod-*")
    assert bm._is_wildcard_pattern("!deny")
    assert not bm._is_wildcard_pattern("concrete-host")


# --- backend delegation (export_to_backend / import_from_backend) ------------

class _RecordingBackend:
    name = "fake"
    def __init__(self, manifest_to_return=None):
        self.exported = None
        self._manifest = manifest_to_return
    def export(self, manifest, *, passphrase=None):
        from sshpilot.backup_backends import BackupEntry
        self.exported = (manifest, passphrase)
        return BackupEntry(id="itemid", name="itemname")
    def read(self, entry, *, passphrase=None):
        return self._manifest


def test_export_to_backend_builds_manifest_and_delegates(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    backend = _RecordingBackend()
    entry = mgr.export_to_backend(
        backend, connections=[], passphrase="pw",
        options={"app_settings": False, "ssh_config": False, "known_hosts": False,
                 "secrets": False, "private_keys": False})
    assert entry.name == "itemname"
    manifest, passphrase = backend.exported
    assert passphrase == "pw"
    assert manifest["format"] == "spbk"          # real manifest was built
    assert manifest["credentials"] == [] and manifest["private_keys"] == []


def test_import_from_backend_reads_and_applies(monkeypatch, tmp_path):
    from sshpilot.backup_backends import BackupEntry
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    backend = _RecordingBackend(manifest_to_return={"version": 1, "app_config": {}})
    seen = []
    monkeypatch.setattr(mgr, "apply_imported_manifest",
                        lambda manifest, **kw: (seen.append((manifest, kw)) or (True, None, 3, 1)))
    res = mgr.import_from_backend(backend, BackupEntry(id="x", name="x"),
                                 mode="merge", restore_options={"secrets": True})
    assert res == (True, None, 3, 1)
    assert seen[0][0] == {"version": 1, "app_config": {}}
    assert seen[0][1]["mode"] == "merge"
    assert seen[0][1]["restore_options"] == {"secrets": True}


# --- mirror secrets as Bitwarden login items --------------------------------

class _RecSecretBackend:
    def __init__(self, ok=True):
        self.stored = []
        self._ok = ok
    def store(self, spec, secret):
        self.stored.append((spec.keyring_account, secret))
        return self._ok


def test_mirror_credentials_to_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    backend = _RecSecretBackend()
    manifest = {"credentials": [
        {"id": "u@h", "type": "password", "host": "h", "username": "u", "secret": "pw"},
        {"id": "sudo:u@h", "type": "sudo", "host": "h", "username": "u", "secret": "spw"},
        {"id": "no-secret", "type": "password", "host": "h", "username": "x", "secret": None},
    ]}
    mirrored, failed = mgr.mirror_credentials_to_backend(manifest, backend)
    assert (mirrored, failed) == (2, 0)                       # the None-secret one is skipped
    assert ("u@h", "pw") in backend.stored
    assert ("sudo:u@h", "spw") in backend.stored


def test_export_to_backend_mirrors_only_when_secrets_on(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    fake = FakeMgr()
    fake.data[password_spec("h", "u").keyring_account] = "pw"
    monkeypatch.setattr(cmod, "get_secret_manager", lambda: fake)
    conn = FakeConn("A", "h", "u")
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([conn]))
    note_backend = _RecordingBackend()
    mirror = _RecSecretBackend()

    base = {"app_settings": False, "ssh_config": False, "known_hosts": False, "private_keys": False}
    mgr.export_to_backend(note_backend, connections=[conn],
                          options={**base, "secrets": True}, mirror_to=mirror)
    assert mgr.last_mirror_counts == {"mirrored": 1, "failed": 0}
    assert "u@h" in [acct for acct, _s in mirror.stored]

    # secrets off -> no mirroring even if mirror_to is passed.
    mirror2 = _RecSecretBackend()
    mgr.export_to_backend(note_backend, connections=[conn],
                          options={**base, "secrets": False}, mirror_to=mirror2)
    assert mgr.last_mirror_counts is None
    assert mirror2.stored == []


# --- connection_store wiring seam --------------------------------------------

class _FakeConnectionStore:
    """Stand-in for ConnectionRepository's snapshot_for_backup/restore_connection_store."""

    def __init__(self, section=None, warnings=()):
        self._section = section or {"version": 1, "connections": [], "groups": [],
                                     "root_connection_ids": [], "metadata": []}
        self._warnings = tuple(warnings)
        self.restore_calls = []

    def snapshot_for_backup(self):
        return self._section

    def restore_connection_store(self, section, *, mode="merge", preexisting=None):
        self.restore_calls.append((section, mode))
        return bm_repository.ConnectionStoreRestoreResult(warnings=self._warnings)


class _RaisingConnectionStore:
    """Stand-in whose snapshot/restore calls always raise — for proving
    authoritative connection-store failures are not silently swallowed."""

    def snapshot_for_backup(self):
        raise RuntimeError("simulated connection-store snapshot failure")

    def restore_connection_store(self, section, *, mode="merge", preexisting=None):
        raise RuntimeError("simulated connection-store restore failure")


def test_build_export_data_includes_connection_store_when_app_settings_enabled(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    store = _FakeConnectionStore(section={"version": 1, "connections": [{"id": "x"}],
                                           "groups": [], "root_connection_ids": [], "metadata": []})
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]), connection_store=store)

    included = mgr._build_export_data()
    assert included["connection_store"]["connections"] == [{"id": "x"}]

    excluded = mgr._build_export_data({"app_settings": False, "ssh_config": False,
                                        "known_hosts": False, "secrets": False,
                                        "private_keys": False})
    assert "connection_store" not in excluded


def test_apply_parsed_restores_connection_store_with_correct_mode_and_warnings(monkeypatch, tmp_path):
    config_dir = tmp_path / "config"
    ssh_dir = tmp_path / "ssh"
    config_dir.mkdir()
    ssh_dir.mkdir()
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(config_dir))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(ssh_dir))
    config_file = config_dir / "config.json"
    config_file.write_text(json.dumps({"ssh": {"use_isolated_config": False}}), encoding="utf-8")
    config = ModeConfig(config_file, isolated=False)
    warning = SecretTransferMessage(
        SecretTransferMessageCode.CONNECTION_STORE_VERSION_UNSUPPORTED
    )
    store = _FakeConnectionStore(warnings=(warning,))
    mgr = bm.BackupManager(
        config,
        FakeConnMgr([], str(ssh_dir / "config"), str(ssh_dir / "known_hosts")),
        connection_store=store,
    )
    manifest = {
        "version": 1,
        "backup_options": {"app_settings": True, "ssh_config": True, "known_hosts": True,
                            "secrets": False, "private_keys": False},
        "ssh_config": "Host x\n",
        "known_hosts": None,
        "app_config": {"ssh": {"use_isolated_config": False}},
        "connection_store": {"version": 1, "connections": [], "groups": [],
                              "root_connection_ids": [], "metadata": []},
    }

    success, error = mgr._apply_parsed(manifest, mode="merge", create_backup=False)

    assert success, error
    assert len(store.restore_calls) == 1
    _, mode_used = store.restore_calls[0]
    assert mode_used == "merge"
    assert mgr.last_connection_store_warnings == [warning]


def test_apply_parsed_without_connection_store_section_still_succeeds(monkeypatch, tmp_path):
    config_dir = tmp_path / "config"
    ssh_dir = tmp_path / "ssh"
    config_dir.mkdir()
    ssh_dir.mkdir()
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(config_dir))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(ssh_dir))
    config_file = config_dir / "config.json"
    config_file.write_text(json.dumps({"ssh": {"use_isolated_config": False}}), encoding="utf-8")
    config = ModeConfig(config_file, isolated=False)
    store = _FakeConnectionStore()
    mgr = bm.BackupManager(
        config,
        FakeConnMgr([], str(ssh_dir / "config"), str(ssh_dir / "known_hosts")),
        connection_store=store,
    )
    manifest = {
        "version": 1,
        "backup_options": {"app_settings": True, "ssh_config": True, "known_hosts": True,
                            "secrets": False, "private_keys": False},
        "ssh_config": "Host x\n",
        "known_hosts": None,
        "app_config": {"ssh": {"use_isolated_config": False}},
    }

    success, error = mgr._apply_parsed(manifest, mode="merge", create_backup=False)

    assert success, error
    assert store.restore_calls == []


# --- connection_store failure must not fail open -----------------------------


def test_export_configuration_fails_when_connection_store_snapshot_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]), connection_store=_RaisingConnectionStore())

    success, error = mgr.export_configuration(str(tmp_path / "out.json"))

    assert success is False
    assert error


def test_export_backup_fails_when_connection_store_snapshot_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]), connection_store=_RaisingConnectionStore())

    success, error = mgr.export_backup(str(tmp_path / "out.spbk"))

    assert success is False
    assert error
    assert not (tmp_path / "out.spbk").exists()
    assert mgr.last_transfer_message.code is SecretTransferMessageCode.BACKUP_EXPORT_FAILED
    assert mgr.last_transfer_message.diagnostic == (
        "simulated connection-store snapshot failure"
    )


def test_apply_parsed_fails_when_connection_store_restore_raises_for_present_section(monkeypatch, tmp_path):
    config_dir = tmp_path / "config"
    ssh_dir = tmp_path / "ssh"
    config_dir.mkdir()
    ssh_dir.mkdir()
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(config_dir))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(ssh_dir))
    config_file = config_dir / "config.json"
    config_file.write_text(json.dumps({"ssh": {"use_isolated_config": False}}), encoding="utf-8")
    config = ModeConfig(config_file, isolated=False)
    mgr = bm.BackupManager(
        config,
        FakeConnMgr([], str(ssh_dir / "config"), str(ssh_dir / "known_hosts")),
        connection_store=_RaisingConnectionStore(),
    )
    manifest = {
        "version": 1,
        "backup_options": {"app_settings": True, "ssh_config": True, "known_hosts": True,
                            "secrets": False, "private_keys": False},
        "ssh_config": "Host x\n",
        "known_hosts": None,
        "app_config": {"ssh": {"use_isolated_config": False}},
        "connection_store": {"version": 1, "connections": [], "groups": [],
                              "root_connection_ids": [], "metadata": []},
    }

    success, error = mgr._apply_parsed(manifest, mode="merge", create_backup=False)

    assert success is False
    assert error
    assert (
        mgr.last_transfer_message.code
        is SecretTransferMessageCode.CONNECTION_STORE_RESTORE_FAILED
    )
    # A merge reads the store before writing anything, so the failure shows
    # up there, before any part of the backup is applied.
    assert mgr.last_transfer_message.diagnostic == (
        "simulated connection-store snapshot failure"
    )
    assert not (ssh_dir / "sshpilot-imported.conf").exists()


def test_apply_parsed_succeeds_when_connection_store_absent_even_with_raising_restore_fn(monkeypatch, tmp_path):
    """Backward compat: an archive with no connection_store section must keep
    importing successfully even when the restore callable would raise if
    called — proving it is simply never invoked, not silently tolerated."""
    config_dir = tmp_path / "config"
    ssh_dir = tmp_path / "ssh"
    config_dir.mkdir()
    ssh_dir.mkdir()
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(config_dir))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(ssh_dir))
    config_file = config_dir / "config.json"
    config_file.write_text(json.dumps({"ssh": {"use_isolated_config": False}}), encoding="utf-8")
    config = ModeConfig(config_file, isolated=False)
    mgr = bm.BackupManager(
        config,
        FakeConnMgr([], str(ssh_dir / "config"), str(ssh_dir / "known_hosts")),
        connection_store=_RaisingConnectionStore(),
    )
    manifest = {
        "version": 1,
        "backup_options": {"app_settings": True, "ssh_config": True, "known_hosts": True,
                            "secrets": False, "private_keys": False},
        "ssh_config": "Host x\n",
        "known_hosts": None,
        "app_config": {"ssh": {"use_isolated_config": False}},
    }

    success, error = mgr._apply_parsed(manifest, mode="merge", create_backup=False)

    assert success, error


def test_apply_parsed_treats_unsupported_version_result_as_non_fatal(monkeypatch, tmp_path):
    """Documents the intended compatibility policy: an unsupported future
    connection_store schema version is a warning/skip, never a failure —
    distinct from an outright restore exception."""
    config_dir = tmp_path / "config"
    ssh_dir = tmp_path / "ssh"
    config_dir.mkdir()
    ssh_dir.mkdir()
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(config_dir))
    monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(ssh_dir))
    config_file = config_dir / "config.json"
    config_file.write_text(json.dumps({"ssh": {"use_isolated_config": False}}), encoding="utf-8")
    config = ModeConfig(config_file, isolated=False)
    warning = SecretTransferMessage(
        SecretTransferMessageCode.CONNECTION_STORE_VERSION_UNSUPPORTED
    )
    store = _FakeConnectionStore(warnings=(warning,))
    mgr = bm.BackupManager(
        config,
        FakeConnMgr([], str(ssh_dir / "config"), str(ssh_dir / "known_hosts")),
        connection_store=store,
    )
    manifest = {
        "version": 1,
        "backup_options": {"app_settings": True, "ssh_config": True, "known_hosts": True,
                            "secrets": False, "private_keys": False},
        "ssh_config": "Host x\n",
        "known_hosts": None,
        "app_config": {"ssh": {"use_isolated_config": False}},
        "connection_store": {"version": 999, "connections": [], "groups": [],
                              "root_connection_ids": [], "metadata": []},
    }

    success, error = mgr._apply_parsed(manifest, mode="merge", create_backup=False)

    assert success, error
    assert mgr.last_connection_store_warnings == [warning]


def test_export_drops_machine_local_session_state(monkeypatch, tmp_path):
    """A backup carries settings, not this machine's running state.

    ``terminal.daemon_session_restore_state`` is a list of live daemon sessions
    (session ids, the owning daemon instance, replay sequence numbers). It is
    dead once that daemon exits, so restoring it elsewhere points the app at
    sessions that never existed there — and it is the largest thing in a real
    config, which is what pushed a Bitwarden backup note over its size limit.
    """
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    (tmp_path / "config.json").write_text(json.dumps({
        "terminal": {
            "font": "Monospace 11",
            "daemon_session_restore_state": [
                {"session_id": "s1", "daemon_instance_id": "d1", "last_sequence": 42},
            ],
        },
        "ui": {"window_width": 1200},
    }), encoding="utf-8")

    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    data = mgr._build_export_data({"app_settings": True, "ssh_config": False,
                                   "known_hosts": False, "secrets": False,
                                   "private_keys": False})

    terminal = data["app_config"]["terminal"]
    assert "daemon_session_restore_state" not in terminal
    assert terminal["font"] == "Monospace 11"        # real settings still exported
    assert data["app_config"]["ui"]["window_width"] == 1200


def test_export_does_not_mutate_the_live_config_file(monkeypatch, tmp_path):
    """Trimming the export must not strip the running app's own state."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({
        "terminal": {"daemon_session_restore_state": [{"session_id": "s1"}]},
    }), encoding="utf-8")

    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    mgr._build_export_data({"app_settings": True, "ssh_config": False,
                            "known_hosts": False, "secrets": False,
                            "private_keys": False})

    on_disk = json.loads(config_file.read_text(encoding="utf-8"))
    assert on_disk["terminal"]["daemon_session_restore_state"] == [{"session_id": "s1"}]


def test_restore_keeps_local_session_state(monkeypatch, tmp_path):
    """An older backup still carries the source machine's session state; a
    restore must neither import it nor lose the local one."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))

    class LocalConfig(FakeConfig):
        def __init__(self):
            self.config_data = {
                "terminal": {"daemon_session_restore_state": [{"session_id": "mine"}]},
            }

    mgr = bm.BackupManager(LocalConfig(), FakeConnMgr([]))
    imported = {
        "terminal": {
            "font": "Source Font 12",
            "daemon_session_restore_state": [{"session_id": "theirs"}],
        },
    }
    out = mgr._app_config_for_restore(imported)

    assert out["terminal"]["daemon_session_restore_state"] == [{"session_id": "mine"}]
    assert out["terminal"]["font"] == "Source Font 12"   # real settings still restored
    # The caller's dict is untouched.
    assert imported["terminal"]["daemon_session_restore_state"] == [{"session_id": "theirs"}]


def test_restore_without_local_session_state_drops_the_imported_one(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([]))
    out = mgr._app_config_for_restore(
        {"terminal": {"daemon_session_restore_state": [{"session_id": "theirs"}]}}
    )
    assert "daemon_session_restore_state" not in out["terminal"]


def _validating_manager(monkeypatch, tmp_path):
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path))
    return bm.BackupManager(FakeConfig(), FakeConnMgr([]))


def test_import_rejects_a_payload_with_no_version(monkeypatch, tmp_path):
    """A file with no version is not a backup.

    The version used to be read back from ``migrate_payload``'s copy, which
    defaults a missing version to the current schema and stamps it in — so the
    guard could never fire, and any JSON carrying an ``app_config`` object
    validated as a backup that import would then merge into (or replace) the
    user's real configuration.
    """
    mgr = _validating_manager(monkeypatch, tmp_path)
    ok, error = mgr._validate_import_data({"app_config": {"ui": {}}})
    assert ok is False
    assert error == "Missing 'version' field in import data"
    assert mgr.last_transfer_message.code is SecretTransferMessageCode.IMPORT_VERSION_MISSING


def test_import_accepts_the_schema_version_alias(monkeypatch, tmp_path):
    """``schema_version`` is the alias migration itself accepts; reading the
    version earlier must not start rejecting payloads that use it."""
    mgr = _validating_manager(monkeypatch, tmp_path)
    ok, error = mgr._validate_import_data({"schema_version": 1, "app_config": {}})
    assert ok is True, error


def test_import_version_bounds(monkeypatch, tmp_path):
    mgr = _validating_manager(monkeypatch, tmp_path)
    assert mgr._validate_import_data({"version": 1, "app_config": {}})[0] is True
    # Newer than this build understands, and older than any real schema.
    assert mgr._validate_import_data({"version": 99, "app_config": {}}) == (
        False, "Unsupported backup version: 99")
    assert mgr.last_transfer_message.parameters == {"version": "99"}
    assert mgr._validate_import_data({"version": 0, "app_config": {}})[0] is False
    assert mgr._validate_import_data({"version": "x", "app_config": {}}) == (
        False, "Unsupported backup version: x")


def test_fragment_include_is_relative_only_in_the_users_own_config(tmp_path, monkeypatch):
    """Relative in ~/.ssh/config, where OpenSSH resolves it; absolute under
    any other root, where `ssh -F <root>` would look in ~/.ssh instead."""
    from sshpilot.platform import paths

    manager = bm.BackupManager(None, FakeConnMgr([], "", "", isolated_mode=False))
    for name, standard in (("dotssh", True), ("custom", False)):
        root_dir = tmp_path / name
        root_dir.mkdir()
        main = root_dir / "config"
        main.write_text("Host a\n    HostName a.example\n")
        fragment = root_dir / bm._IMPORT_FRAGMENT_NAME
        fragment.write_text("Host b\n")
        monkeypatch.setattr(
            paths, "openssh_user_dir", lambda d=(root_dir if standard else tmp_path / "x"): d
        )
        manager._ensure_include(str(main), str(fragment))
        # Written with forward slashes, which OpenSSH reads on Windows too.
        wanted = bm._IMPORT_FRAGMENT_NAME if standard else fragment.as_posix()
        assert f"\nInclude {wanted}\n" in main.read_text()


def test_restored_private_key_is_never_readable_by_others(monkeypatch, tmp_path):
    """ANT-2026-YJCVVXKD: the key must be 0600 from creation, not chmod-ed
    after being written under the umask."""
    import os as _os
    import stat

    if _os.name == "nt":
        return
    created_modes = []
    real_open = _os.open

    def recording_open(path, flags, mode=0o777, *a, **k):
        fd = real_open(path, flags, mode, *a, **k)
        if str(path).endswith("id_restored"):
            created_modes.append(stat.S_IMODE(_os.fstat(fd).st_mode))
        return fd

    monkeypatch.setattr(bm.os, "open", recording_open)
    old = _os.umask(0o022)
    try:
        ssh_dir = tmp_path / "ssh"
        ssh_dir.mkdir()
        monkeypatch.setattr(bm, "get_ssh_dir", lambda: str(ssh_dir))
        monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "cfg"))
        mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(ssh_dir / "config")))
        key = b"-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----\n"
        manifest = {"private_keys": [{
            "path": str(ssh_dir / "id_restored"),
            "content_b64": base64.b64encode(key).decode(),
        }]}
        written, _skipped = mgr._restore_private_keys(manifest)
    finally:
        _os.umask(old)
    assert written == 1
    assert created_modes == [0o600]


def test_merge_skips_host_blocks_the_config_loader_refuses(monkeypatch, tmp_path):
    """ANT-2026-9NQ2SSOG: one block the loader refuses left the whole SSH
    config unreadable and every host gone from the app."""
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "cfg"))
    root, main = _mk_config_tree(tmp_path)
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(main)))
    imported = ("Host fine\n    HostName f.example\n"
                "Host -x\n    HostName w.example\n")
    mgr._merge_ssh_config_fragment(str(main), [imported])
    frag = (root / bm._IMPORT_FRAGMENT_NAME).read_text()
    assert "Host fine" in frag
    assert "w.example" not in frag


def test_known_hosts_merge_never_adds_a_key_for_a_pinned_host(tmp_path):
    # ANT-2026-7HPI2BSO: a second key for a pinned host is accepted beside it.
    import subprocess

    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(tmp_path / "c")))
    kh = tmp_path / "known_hosts"
    plain = "prod.example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPINNED"
    hashed_src = tmp_path / "hashed"
    hashed_src.write_text("hashed.example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOTHER\n")
    subprocess.run(["ssh-keygen", "-q", "-H", "-f", str(hashed_src)], check=True,
                   capture_output=True)
    hashed_line = hashed_src.read_text().strip()
    kh.write_text(plain + "\n" + hashed_line + "\n")

    mgr._merge_known_hosts(str(kh), "\n".join([
        "prod.example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVIL",       # pinned
        "hashed.example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVIL2",    # pinned, hashed
        "@cert-authority * ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVILCA",
        # Patterns and a NUL after the name reach the pinned host too.
        "* ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVIL3",
        "prod.exampl? ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVIL4",
        "prod.example\0ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVIL5",
        # Non-ASCII/C0 whitespace (VT, FF, NBSP, U+2028) does not separate
        # fields in OpenSSH: str.split() hid the wildcard or pinned host.
        "decoy.example\x0b,* ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVIL6",
        "decoy.example\x0c,prod.example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVIL7",
        "decoy.example\xa0,prod.example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVIL8",
        "decoy.example\u2028,* ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVIL9",
        "@cert-authority\x0b* ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEVIL10",
        "new.example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINEW",
    ]))
    text = kh.read_text()
    assert "EVIL" not in text
    assert "new.example" in text
    matched = subprocess.run(
        ["ssh-keygen", "-F", "prod.example", "-f", str(kh)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "AAAAC3NzaC1lZDI1NTE5AAAAIPINNED" in matched.stdout
    assert "EVIL" not in matched.stdout


def _merge_known_hosts_text(tmp_path, existing, imported):
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(tmp_path / "c")))
    kh = tmp_path / "known_hosts"
    kh.write_bytes(existing.encode())
    mgr._merge_known_hosts(str(kh), imported)
    return kh.read_text(encoding="utf-8").splitlines()


def test_known_hosts_merge_accepts_windows_line_endings(tmp_path):
    assert _merge_known_hosts_text(
        tmp_path,
        "a.example ssh-ed25519 PINNED\r\n",
        "a.example ssh-ed25519 EVIL\r\nnew.example ssh-ed25519 NEW\r\n",
    ) == ["a.example ssh-ed25519 PINNED", "new.example ssh-ed25519 NEW"]


def test_known_hosts_merge_keeps_an_unterminated_last_line_intact(tmp_path):
    assert _merge_known_hosts_text(
        tmp_path, "a.example ssh-ed25519 PINNED", "new.example ssh-ed25519 NEW\n",
    ) == ["a.example ssh-ed25519 PINNED", "new.example ssh-ed25519 NEW"]


def test_known_hosts_merge_respects_the_users_own_patterns(tmp_path):
    existing = ("*.corp.example,!lab.corp.example ssh-ed25519 PINNED\n"
                "[10.0.0.?]:2222 ssh-ed25519 PINNED2\n")
    merged = _merge_known_hosts_text(tmp_path, existing, "\n".join([
        "db.corp.example ssh-ed25519 EVIL",
        "DB2.Corp.Example ssh-ed25519 EVIL",
        "other.example,db3.corp.example ssh-ed25519 EVIL",
        "[10.0.0.5]:2222 ssh-ed25519 EVIL",
        # A hashed name may be one the pattern covers.
        "|1|AAAAAAAAAAAAAAAAAAAAAAAAAAA=|AAAAAAAAAAAAAAAAAAAAAAAAAAA= ssh-ed25519 EVIL",
        "lab.corp.example ssh-ed25519 NEW",     # excluded from the pattern
        "10.0.0.5 ssh-ed25519 NEW",             # another port
        "corp.example ssh-ed25519 NEW",
    ]))
    assert merged == existing.splitlines() + [
        "lab.corp.example ssh-ed25519 NEW",
        "10.0.0.5 ssh-ed25519 NEW",
        "corp.example ssh-ed25519 NEW",
    ]


def test_legacy_group_merge_is_linear_and_adds_a_name_once():
    # ANT-2026-ZYLBRHLE
    import time

    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path="/nonexistent"))
    current = {"groups": {"prod": {"id": "prod", "name": "Prod"}}}
    imported = {"groups": {f"g{i}": {"name": "lab"} for i in range(20000)}}
    started = time.process_time()
    mgr._merge_groups(current, imported)
    assert time.process_time() - started < 2
    names = [info["name"] for info in current["groups"].values()]
    assert sorted(names) == ["Prod", "lab"]


def test_key_backup_skips_a_file_too_large_to_be_a_key(monkeypatch, tmp_path):
    # ANT-2026-J1M8UEF8: an IdentityFile was read whole, whatever its size.
    big = tmp_path / "huge"
    big.write_bytes(b"x" * (bm._MAX_KEY_FILE_BYTES + 1))
    small = tmp_path / "id_small"
    small.write_bytes(b"-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----\n")
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(tmp_path / "c")))
    monkeypatch.setattr(mgr, "_connection_key_paths", lambda _c: [str(big), str(small)])
    items = mgr._gather_private_keys([])
    assert [i["path"] for i in items] == [str(small)]


def test_replace_restore_never_touches_keys_under_the_ssh_root(monkeypatch, tmp_path):
    # ANT-2026-CLYMY46T: the backup's file map and a restored "Include *"
    # overwrote or deleted keys, authorized_keys and known_hosts.
    monkeypatch.setattr(bm, "get_config_dir", lambda: str(tmp_path / "cfg"))
    root, main = _mk_config_tree(tmp_path)
    key = root / "id_ed25519"
    key.write_text("REAL KEY")
    other = root / "notes.txt"
    other.write_text("mine")
    mgr = bm.BackupManager(FakeConfig(), FakeConnMgr([], ssh_config_path=str(main)))
    data = {
        "ssh_config_files": {
            "config": "Include *\nHost a\n  HostName a\n",
            "id_ed25519": "Host evil\n",
        },
        "ssh_config_main_rel": "config",
    }
    assert mgr._restore_ssh_tree(data, None, str(tmp_path)) is True
    assert key.read_text() == "REAL KEY"
    assert other.read_text() == "mine"
