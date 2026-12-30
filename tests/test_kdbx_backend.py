"""Tests for the KDBX (KeePass file) secret backend, using a fake pykeepass."""

import os
import time

import pytest

import sshpilot.secret_storage as ss
from sshpilot.secret_storage import password_spec, sudo_password_spec, passphrase_spec


# --- fake pykeepass ----------------------------------------------------------

class FakeEntry:
    def __init__(self, title, username='', password='', url=''):
        self.title = title
        self.username = username
        self.password = password
        self.url = url
        self._props = {}

    def get_custom_property(self, key):
        return self._props.get(key)

    def set_custom_property(self, key, value):
        self._props[key] = value


class FakeGroup:
    def __init__(self, name):
        self.name = name
        self.entries = []
        self.subgroups = []


class FakeBacking:
    """Persistent backing for one .kdbx path: entries + the correct password + derived key."""
    def __init__(self):
        self.root = FakeGroup('root')
        self.password = 'correct'
        self.key = b'TKEY-' + os.urandom(8)


class FakePyKeePass:
    stores = {}

    @classmethod
    def backing(cls, path):
        return cls.stores.setdefault(path, FakeBacking())

    def __init__(self, path, password=None, keyfile=None, transformed_key=None):
        self._b = FakePyKeePass.backing(path)
        self.password = password
        self.keyfile = keyfile
        if transformed_key is not None:
            if transformed_key != self._b.key:
                raise ss.CredentialsError("bad key")
        elif password != self._b.password:
            raise ss.CredentialsError("bad password")

    @property
    def entries(self):
        out, todo = [], [self._b.root]
        while todo:
            grp = todo.pop()
            out += grp.entries
            todo += grp.subgroups
        return out

    @property
    def transformed_key(self):
        return self._b.key

    @property
    def root_group(self):
        return self._b.root

    def add_group(self, parent, name):
        grp = FakeGroup(name)
        parent.subgroups.append(grp)
        return grp

    def add_entry(self, group, title, username, password):
        e = FakeEntry(title, username, password)
        group.entries.append(e)
        e.group = group
        return e

    def delete_entry(self, entry):
        entry.group.entries.remove(entry)

    def save(self):
        pass


@pytest.fixture
def kdbx(monkeypatch, tmp_path):
    db = tmp_path / "test.kdbx"
    db.write_bytes(b"")                                   # is_available() needs the file present
    FakePyKeePass.stores = {}
    monkeypatch.setattr(ss, 'PyKeePass', FakePyKeePass)
    monkeypatch.setenv('SSHPILOT_KDBX_DATABASE', str(db))
    monkeypatch.delenv('SSHPILOT_KDBX_KEYFILE', raising=False)
    monkeypatch.delenv('SSHPILOT_KDBX_KEY', raising=False)
    monkeypatch.delenv('SSHPILOT_SECRET_SESSION_TIMEOUT', raising=False)
    yield ss.KdbxBackend(), str(db)
    os.environ.pop('SSHPILOT_KDBX_KEY', None)


# --- tests -------------------------------------------------------------------

def test_registered_and_session_backed():
    mgr = ss.SecretManager()
    assert 'keepassxc' in mgr.registered_backends()
    assert mgr.is_session_backed('keepassxc') is True


def test_unlock_exports_key_and_is_unlocked(kdbx):
    backend, _db = kdbx
    assert backend.is_available() is True
    assert backend.unlock('correct') is True
    assert backend.is_unlocked() is True
    # ANT-2026-5UBNLHML: the transformed key never enters this process's
    # environment, which every ssh, ProxyCommand and plugin child inherits.
    assert os.environ.get('SSHPILOT_KDBX_KEY') is None
    assert backend.child_env().get('SSHPILOT_KDBX_KEY')


def test_unlock_wrong_password_fails(kdbx):
    backend, _db = kdbx
    assert backend.unlock('wrong') is False
    assert backend.is_unlocked() is False
    assert os.environ.get('SSHPILOT_KDBX_KEY') is None


def test_store_lookup_delete_roundtrip(kdbx):
    backend, _db = kdbx
    backend.unlock('correct')
    spec = password_spec('h.example', 'alice')
    assert backend.store(spec, 'pw-a') is True
    assert backend.lookup(spec) == 'pw-a'
    assert backend.lookup(password_spec('nope', 'x')) is None
    # sudo + key types coexist (distinct titles)
    assert backend.store(sudo_password_spec('h.example', 'alice'), 'sudo-a') is True
    assert backend.store(passphrase_spec('/home/u/.ssh/id_ed25519'), 'pass') is True
    assert backend.lookup(sudo_password_spec('h.example', 'alice')) == 'sudo-a'
    assert backend.lookup(passphrase_spec('/home/u/.ssh/id_ed25519')) == 'pass'
    assert backend.delete(spec) is True
    assert backend.lookup(spec) is None


def test_type_recorded_as_custom_property(kdbx):
    backend, _db = kdbx
    backend.unlock('correct')
    backend.store(password_spec('h', 'u'), 'pw')
    entry = backend._find(backend._db(), 'u@h')
    assert entry.get_custom_property('sshpilot_type') == 'ssh_password'
    assert entry.username == 'u'


def test_subprocess_opens_from_env_key(kdbx, monkeypatch):
    backend, _db = kdbx
    backend.unlock('correct')
    backend.store(password_spec('h', 'u'), 'pw')
    # A fresh backend (no in-process DB) — like the askpass subprocess — must open via the
    # inherited SSHPILOT_KDBX_KEY (transformed key), no password.
    monkeypatch.setenv('SSHPILOT_KDBX_KEY', backend.child_env()['SSHPILOT_KDBX_KEY'])
    sub = ss.KdbxBackend()
    assert sub._kp is None
    assert sub.lookup(password_spec('h', 'u')) == 'pw'


def test_lock_drops_session_and_env_key(kdbx):
    backend, _db = kdbx
    backend.unlock('correct')
    backend.lock()
    assert backend.is_unlocked() is False
    assert os.environ.get('SSHPILOT_KDBX_KEY') is None


def test_idle_timeout_drops_session(kdbx, monkeypatch):
    monkeypatch.setenv('SSHPILOT_SECRET_SESSION_TIMEOUT', '60')
    backend, _db = kdbx
    backend.unlock('correct')
    assert backend.is_unlocked() is True
    backend._idle._last_use = time.monotonic() - 61         # force expiry
    assert backend.is_unlocked() is False
    assert os.environ.get('SSHPILOT_KDBX_KEY') is None


def _fake_create_database(path, password=None, keyfile=None):
    p = os.path.expanduser(path)
    with open(p, "wb") as f:
        f.write(b"")                                       # a real file so is_available() passes
    backing = FakePyKeePass.backing(p)
    backing.password = password or "correct"
    return FakePyKeePass(p, password=backing.password)


def test_create_database_then_open(kdbx, monkeypatch, tmp_path):
    _backend, _db = kdbx
    monkeypatch.setattr(ss, '_kdbx_create_database', _fake_create_database)
    new_path = str(tmp_path / "new.kdbx")
    assert ss.KdbxBackend.create_database(new_path, "newpass") is True
    assert os.path.exists(new_path)
    # Point a backend at the new DB and unlock with the chosen password.
    monkeypatch.setenv('SSHPILOT_KDBX_DATABASE', new_path)
    nb = ss.KdbxBackend()
    assert nb.is_available() is True
    assert nb.unlock("newpass") is True
    assert nb.is_unlocked() is True


def test_create_database_passes_keyfile(monkeypatch):
    seen = {}

    def fake(path, password=None, keyfile=None):
        seen.update(path=path, password=password, keyfile=keyfile)
        return None

    monkeypatch.setattr(ss, '_kdbx_create_database', fake)
    assert ss.KdbxBackend.create_database('/tmp/x.kdbx', 'pw', keyfile='/k/file') is True
    assert seen == {'path': '/tmp/x.kdbx', 'password': 'pw', 'keyfile': '/k/file'}


def test_create_database_without_pykeepass(monkeypatch):
    monkeypatch.setattr(ss, '_kdbx_create_database', None)
    assert ss.KdbxBackend.create_database('/tmp/x.kdbx', 'pw') is False


def test_installed_but_unavailable_before_database_exists(monkeypatch, tmp_path):
    # GH #1281: a missing database must not read as "pykeepass is not installed".
    monkeypatch.setattr(ss, 'PyKeePass', FakePyKeePass)
    monkeypatch.setenv('SSHPILOT_KDBX_DATABASE', str(tmp_path / "missing.kdbx"))
    backend = ss.KdbxBackend()
    assert backend.is_installed() is True
    assert backend.is_available() is False


def test_not_installed_without_pykeepass(monkeypatch):
    monkeypatch.setattr(ss, 'PyKeePass', None)
    assert ss.KdbxBackend().is_installed() is False


def test_selected_master_spec_keyed_by_db_path(monkeypatch):
    monkeypatch.setenv('SSHPILOT_KDBX_DATABASE', '/vaults/work.kdbx')
    mgr = ss.SecretManager()
    mgr.set_selected('keepassxc')
    assert ss.selected_master_spec(mgr).keyring_account == 'keepassxc-master:/vaults/work.kdbx'


def test_iter_credentials_enumerates_sshpilot_group(kdbx):
    backend, _db = kdbx
    backend.unlock('correct')
    backend.store(password_spec('h.example', 'alice'), 'pw-a')
    backend.store(sudo_password_spec('h.example', 'alice'), 'sudo-a')
    backend.store(passphrase_spec('/home/u/.ssh/id_ed25519'), 'pass')
    rows = backend.iter_credentials()
    assert len(rows) == 3
    by_type = {attrs.get('type'): secret for attrs, secret in rows}
    assert by_type['ssh_password'] == 'pw-a'
    assert by_type['sudo_password'] == 'sudo-a'
    assert by_type['key_passphrase'] == 'pass'


def test_iter_credentials_empty_when_locked(kdbx):
    backend, _db = kdbx
    assert backend.iter_credentials() == []


def test_only_the_sshpilot_group_is_read_or_changed(kdbx):
    # ANT-2026-O280L2PC: the database may hold the user's other entries. A
    # title comes from a server's prompt text, so it must neither match them
    # nor reach pykeepass' XPath query.
    backend, db = kdbx
    backend.unlock('correct')
    kp = ss.PyKeePass(db, password='correct')
    kp.add_entry(kp.root_group, 'PayPal', 'me', 'paypal-pw')
    kp.add_entry(kp.root_group, 'alice@h', 'alice', 'personal-pw')
    backend.lock()
    backend.unlock('correct')
    assert backend.lookup(password_spec('h', 'alice')) is None
    assert backend.delete(password_spec('h', 'alice')) is False
    assert backend.store(password_spec('h', 'alice'), 'ssh-pw') is True
    assert backend.lookup(password_spec('h', 'alice')) == 'ssh-pw'
    personal = [e for e in kp.root_group.entries if e.title == 'alice@h']
    assert personal and personal[0].password == 'personal-pw'


def test_kdf_work_factors_beyond_any_real_vault_are_refused(tmp_path):
    # ANT-2026-T71CZ817: 2^32-1 Argon2 iterations in a 317-byte header kept
    # the daemon deriving for years, holding its secret locks.
    pykeepass = pytest.importorskip("pykeepass")
    path = tmp_path / "v.kdbx"
    pykeepass.create_database(str(path), password="pw")
    ss.check_kdbx_kdf_bounds(str(path))
    data = bytearray(path.read_bytes())
    key = b"\x05\x01\x00\x00\x00I\x08\x00\x00\x00"       # UInt64 "I", 8 bytes
    at = data.index(key) + len(key)
    data[at:at + 8] = (2**32 - 1).to_bytes(8, "little")
    path.write_bytes(bytes(data))
    with pytest.raises(ValueError):
        ss.check_kdbx_kdf_bounds(str(path))


def test_kdf_bounds_cover_signed_ints_large_headers_and_kdbx3_widths(tmp_path):
    import struct

    pykeepass = pytest.importorskip("pykeepass")
    base = tmp_path / "base.kdbx"
    pykeepass.create_database(str(base), password="pw")
    raw = base.read_bytes()

    # Signed Int64 (0x0D) work factor in KDBX4 VariantDictionary must be refused.
    signed_data = bytearray(raw)
    key = b"\x05\x01\x00\x00\x00I\x08\x00\x00\x00"
    at = signed_data.index(key)
    signed_data[at] = 0x0D
    signed_data[at + len(key):at + len(key) + 8] = struct.pack("<q", 2**31 - 1)
    signed_path = tmp_path / "signed.kdbx"
    signed_path.write_bytes(bytes(signed_data))
    with pytest.raises(ValueError, match="key derivation"):
        ss.check_kdbx_kdf_bounds(str(signed_path))

    # A Comment TLV pushing KdfParameters past 64 KiB must still be inspected.
    excessive = bytearray(raw)
    excessive[at + len(key):at + len(key) + 8] = struct.pack("<Q", 2**32 - 1)
    pad_tlv = bytes([1]) + struct.pack("<I", 66_000) + b"A" * 66_000
    padded_path = tmp_path / "padded.kdbx"
    padded_path.write_bytes(bytes(excessive[:12]) + pad_tlv + bytes(excessive[12:]))
    with pytest.raises(ValueError, match="key derivation"):
        ss.check_kdbx_kdf_bounds(str(padded_path))

    # KDBX3 TransformRounds padded beyond 64 KiB or carrying trailing bytes.
    magic = bytes.fromhex("03d9a29a67fb4bb5")
    k3_len9 = tmp_path / "k3_len9.kdbx"
    k3_len9.write_bytes(
        magic
        + struct.pack("<HH", 1, 3)
        + bytes([6])
        + struct.pack("<H", 9)
        + struct.pack("<Q", 3_000_000_000)
        + b"\x00"
        + bytes([0])
        + struct.pack("<H", 4)
        + b"\r\n\r\n"
    )
    with pytest.raises(ValueError, match="key derivation"):
        ss.check_kdbx_kdf_bounds(str(k3_len9))

    # Truncated KDBX4 header must fail closed rather than falling through.
    truncated = tmp_path / "truncated.kdbx"
    truncated.write_bytes(raw[:40])
    with pytest.raises(ValueError):
        ss.check_kdbx_kdf_bounds(str(truncated))


@pytest.mark.parametrize(
    ("iterations", "memory", "refused"),
    [
        (10_000, 2 * 1024**3, True),    # each allowed alone, hours together
        (33, 2 * 1024**3, True),
        (32, 2 * 1024**3, False),
        (10, 1024**3, False),           # a strong real vault
        (1_000, 64 * 1024**2, False),
    ],
)
def test_argon2_total_work_is_bounded(tmp_path, iterations, memory, refused):
    pykeepass = pytest.importorskip("pykeepass")
    path = tmp_path / "v.kdbx"
    pykeepass.create_database(str(path), password="pw")
    data = bytearray(path.read_bytes())
    for name, value in ((b"I", iterations), (b"M", memory)):
        key = b"\x05\x01\x00\x00\x00" + name + b"\x08\x00\x00\x00"
        at = data.index(key) + len(key)
        data[at:at + 8] = value.to_bytes(8, "little")
    path.write_bytes(bytes(data))
    if refused:
        with pytest.raises(ValueError, match="key derivation"):
            ss.check_kdbx_kdf_bounds(str(path))
    else:
        ss.check_kdbx_kdf_bounds(str(path))


@pytest.mark.parametrize(
    ("rounds", "refused"), [(200_000_000, False), (200_000_001, True)]
)
def test_aes_rounds_are_bounded(tmp_path, rounds, refused):
    path = tmp_path / "v3.kdbx"
    path.write_bytes(
        bytes.fromhex("03d9a29a67fb4bb5") + b"\x01\x00\x03\x00"
        + b"\x06\x08\x00" + rounds.to_bytes(8, "little")
        + b"\x00\x04\x00\r\n\r\n"
    )
    if refused:
        with pytest.raises(ValueError, match="key derivation"):
            ss.check_kdbx_kdf_bounds(str(path))
    else:
        ss.check_kdbx_kdf_bounds(str(path))


def test_saving_keeps_the_vault_owner_only(tmp_path):
    # ANT-2026-KNIFB65W: pykeepass replaces the file, so its mode came from
    # the umask (0644) on every saved password.
    import stat

    pykeepass = pytest.importorskip("pykeepass")
    path = tmp_path / "v.kdbx"
    old = os.umask(0o022)
    try:
        assert ss.KdbxBackend.create_database(str(path), "pw") is True
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        kp = pykeepass.PyKeePass(str(path), password="pw")
        ss.save_kdbx_private(kp)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        os.umask(old)


def test_session_follows_changes_made_by_another_keepass_client(tmp_path, monkeypatch):
    # ANT-2026-2IVW8G69: the unlocked session served and re-saved the copy it
    # read at unlock, undoing entries and a master-password change made by
    # another KeePass client in the meantime.
    pykeepass = pytest.importorskip("pykeepass")
    monkeypatch.setattr(ss, "PyKeePass", pykeepass.PyKeePass)
    path = tmp_path / "v.kdbx"
    pykeepass.create_database(str(path), password="pw")
    monkeypatch.setenv("SSHPILOT_KDBX_DATABASE", str(path))
    monkeypatch.delenv("SSHPILOT_KDBX_KEYFILE", raising=False)
    monkeypatch.delenv("SSHPILOT_KDBX_KEY", raising=False)
    monkeypatch.delenv("SSHPILOT_SECRET_SESSION_TIMEOUT", raising=False)
    backend = ss.KdbxBackend()
    spec_a = password_spec("a.example", "alice")
    spec_b = password_spec("b.example", "bob")
    assert backend.unlock("pw") is True
    assert backend.store(spec_a, "old-a") is True

    other = pykeepass.PyKeePass(str(path), password="pw")
    group = next(g for g in other.root_group.subgroups if g.name == "sshPilot")
    [entry] = [e for e in group.entries if e.title == spec_a.keyring_account]
    entry.password = "new-a"
    other.add_entry(group, spec_b.keyring_account, "bob", "pw-b")
    other.add_entry(other.root_group, "bank", "me", "bank-pw")
    other.save()

    assert backend.lookup(spec_a) == "new-a"
    assert backend.store(password_spec("c.example", "carol"), "pw-c") is True
    reread = pykeepass.PyKeePass(str(path), password="pw")
    assert reread.find_entries(title="bank", first=True) is not None
    assert backend.lookup(spec_b) == "pw-b"

    # A master-password change elsewhere locks the session instead of being
    # reverted by the next save.
    other = pykeepass.PyKeePass(str(path), password="pw")
    other.password = "changed"
    other.save()
    assert backend.store(spec_a, "lost") is False
    assert backend.is_unlocked() is False
    with pytest.raises(Exception):
        pykeepass.PyKeePass(str(path), password="pw")
    kp = pykeepass.PyKeePass(str(path), password="changed")
    assert next(iter(kp.find_entries(title=spec_a.keyring_account))).password == "new-a"


def test_copy_opened_from_the_derived_key_is_never_saved(tmp_path, monkeypatch):
    # pykeepass re-keys a file saved from a transformed-key-only copy so the
    # master password stops opening it; such a copy must stay read-only.
    import base64

    pykeepass = pytest.importorskip("pykeepass")
    monkeypatch.setattr(ss, "PyKeePass", pykeepass.PyKeePass)
    path = tmp_path / "v.kdbx"
    pykeepass.create_database(str(path), password="pw")
    key = pykeepass.PyKeePass(str(path), password="pw").transformed_key
    monkeypatch.setenv("SSHPILOT_KDBX_DATABASE", str(path))
    monkeypatch.delenv("SSHPILOT_KDBX_KEYFILE", raising=False)
    monkeypatch.setenv("SSHPILOT_KDBX_KEY", base64.b64encode(key).decode("ascii"))
    backend = ss.KdbxBackend()
    assert backend.store(password_spec("a.example", "alice"), "pw-a") is False
    pykeepass.PyKeePass(str(path), password="pw")


def test_timeout_turned_on_applies_to_an_unlocked_vault(kdbx, monkeypatch):
    # ANT-2026-TJCWW5S3: the deadline was fixed at unlock, so a vault unlocked
    # with no timeout never locked after the user turned one on.
    backend, _db = kdbx
    now = [1000.0]
    monkeypatch.setattr(ss.time, "monotonic", lambda: now[0])
    monkeypatch.delenv("SSHPILOT_SECRET_SESSION_TIMEOUT", raising=False)
    assert backend.unlock("correct") is True
    monkeypatch.setenv("SSHPILOT_SECRET_SESSION_TIMEOUT", "60")
    now[0] += 30
    assert backend.is_unlocked() is True
    now[0] += 61
    assert backend.is_unlocked() is False
