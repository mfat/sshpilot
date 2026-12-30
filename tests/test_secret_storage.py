"""Tests for the pluggable secret storage layer (sshpilot/secret_storage.py)."""

import base64
import json
import os
import sys
import threading
import time

import pytest

import sshpilot.secret_storage as ss
from sshpilot.secret_storage import (
    SecretBackend,
    SecretManager,
    password_spec,
    passphrase_spec,
)


class FakeBackend(SecretBackend):
    def __init__(self, name, available=True, label=None):
        self.name = name
        self._available = available
        self._label = label
        self.fail_store = False
        self.data = {}

    def describe(self):
        return self._label or self.name

    def is_available(self):
        return self._available

    def store(self, spec, secret):
        if self.fail_store:
            return False
        self.data[spec.keyring_account] = secret
        return True

    def lookup(self, spec):
        return self.data.get(spec.keyring_account)

    def delete(self, spec):
        return self.data.pop(spec.keyring_account, None) is not None


@pytest.fixture
def manager(monkeypatch):
    # Deterministic platform order: libsecret then keyring.
    monkeypatch.setattr(ss, 'is_macos', lambda: False)
    mgr = SecretManager()
    primary = FakeBackend('libsecret')
    fallback = FakeBackend('keyring')
    mgr._backends = {
        'libsecret': primary,
        'keyring': fallback,
        'pass': FakeBackend('pass', available=False),
    }
    return mgr, primary, fallback


# --- back-compat: spec format must match the legacy storage keys -------------

def test_password_spec_legacy_format():
    spec = password_spec('host.example', 'alice')
    assert spec.keyring_service == 'sshPilot'
    assert spec.keyring_account == 'alice@host.example'
    assert spec.attributes == {
        'application': 'sshPilot',
        'type': 'ssh_password',
        'host': 'host.example',
        'username': 'alice',
    }
    assert spec.label == 'sshPilot: alice@host.example'
    assert spec.pass_path == 'sshpilot/password/alice@host.example'


def test_sudo_password_spec_legacy_format():
    spec = ss.sudo_password_spec('host.example', 'alice')
    assert spec.keyring_service == 'sshPilot'
    assert spec.keyring_account == 'sudo:alice@host.example'   # legacy macOS account
    assert spec.attributes == {
        'application': 'sshPilot',
        'type': 'sudo_password',                              # distinct from ssh_password
        'host': 'host.example',
        'username': 'alice',
    }
    assert spec.pass_path == 'sshpilot/sudo/alice@host.example'


def test_passphrase_spec_legacy_format():
    spec = passphrase_spec('/home/u/.ssh/id_ed25519')
    assert spec.keyring_service == 'sshPilot'
    assert spec.keyring_account == '/home/u/.ssh/id_ed25519'
    assert spec.attributes == {
        'application': 'sshPilot',
        'type': 'key_passphrase',
        'key_path': '/home/u/.ssh/id_ed25519',
    }
    assert spec.pass_path == 'sshpilot/passphrase/_home_u_.ssh_id_ed25519'


def test_key_path_lookup_candidates_include_tilde_when_home_differs(monkeypatch, tmp_path):
    """Secrets stored as ``~/.ssh/key`` must still resolve if $HOME is a sandbox.

    The daemon (and some test harnesses) may run with an isolated HOME that does
    not contain the real key path; OpenSSH still prompts with the absolute path.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "sandbox-home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "sandbox-home"))
    (tmp_path / "sandbox-home").mkdir()
    candidates = ss.key_path_lookup_candidates("/home/other/.ssh/kwp4")
    assert "~/.ssh/kwp4" in candidates
    assert "/home/other/.ssh/kwp4" in candidates


def test_lookup_passphrase_finds_tilde_account_when_home_differs(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "sandbox-home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "sandbox-home"))
    (tmp_path / "sandbox-home").mkdir()
    backend = FakeBackend("libsecret")
    backend.data["~/.ssh/kwp4"] = "secret-pp"
    mgr = SecretManager()
    mgr._backends = {
        "libsecret": backend,
        "keyring": FakeBackend("keyring", available=False),
    }
    mgr.set_selected("libsecret")
    monkeypatch.setattr(ss, "get_secret_manager", lambda: mgr)
    from sshpilot.askpass_utils import lookup_passphrase

    assert lookup_passphrase("/home/other/.ssh/kwp4") == "secret-pp"


# --- manager semantics -------------------------------------------------------

def test_store_uses_primary_then_lookup(manager):
    mgr, primary, fallback = manager
    spec = password_spec('h', 'u')
    assert mgr.store(spec, 's3cret') is True
    assert primary.data[spec.keyring_account] == 's3cret'
    assert fallback.data == {}
    assert mgr.lookup(spec) == 's3cret'


def test_store_falls_back_when_primary_fails(manager):
    mgr, primary, fallback = manager
    primary.fail_store = True
    spec = password_spec('h', 'u')
    assert mgr.store(spec, 's3cret') is True
    assert spec.keyring_account not in primary.data
    assert fallback.data[spec.keyring_account] == 's3cret'


def test_lookup_falls_through_to_secondary(manager):
    mgr, primary, fallback = manager
    spec = password_spec('h', 'u')
    fallback.data[spec.keyring_account] = 'legacy'   # only in the fallback store
    assert mgr.lookup(spec) == 'legacy'


def test_delete_clears_all_backends(manager):
    mgr, primary, fallback = manager
    spec = password_spec('h', 'u')
    primary.data[spec.keyring_account] = 'x'
    fallback.data[spec.keyring_account] = 'x'
    assert mgr.delete(spec) is True
    assert spec.keyring_account not in primary.data
    assert spec.keyring_account not in fallback.data


def test_selected_backend_takes_priority(manager):
    mgr, primary, fallback = manager
    mgr.set_selected('keyring')
    spec = password_spec('h', 'u')
    mgr.store(spec, 's')
    assert fallback.data[spec.keyring_account] == 's'   # selected wins
    assert spec.keyring_account not in primary.data
    assert mgr.active_backend_name == 'keyring'


def test_register_backend_and_available(manager):
    mgr, primary, fallback = manager
    custom = FakeBackend('vault')
    mgr.register_backend('vault', custom)
    mgr.set_selected('vault')
    assert 'vault' in mgr.available_backends()
    spec = password_spec('h', 'u')
    mgr.store(spec, 's')
    assert custom.data[spec.keyring_account] == 's'


def test_available_backends_cheap_uses_discoverable_not_is_available(manager):
    mgr, _primary, _fallback = manager

    class SessionBackend(FakeBackend):
        def is_available(self):  # would spawn `bw --version` — must NOT run when cheap
            raise AssertionError("is_available() must not be called in cheap mode")

        def is_discoverable(self):
            return True

    mgr.register_backend('bitwarden', SessionBackend('bitwarden'))
    assert 'bitwarden' in mgr.available_backends(cheap=True)
    # Non-session backends without is_discoverable still fall back to is_available.
    assert 'libsecret' in mgr.available_backends(cheap=True)


def test_unavailable_backends_skipped(manager):
    mgr, primary, fallback = manager
    primary._available = False
    spec = password_spec('h', 'u')
    mgr.store(spec, 's')
    assert fallback.data[spec.keyring_account] == 's'
    assert mgr.active_backend_name == 'keyring'


def test_auto_uses_platform_default_stores_only(manager):
    # `auto` == "use the platform default local store": store/lookup/delete all act on
    # libsecret/keyring only, never a non-default backend (e.g. `pass`). That backend is
    # reached only via explicit selection.
    mgr, primary, fallback = manager
    extra = mgr._backends['pass']
    extra._available = True
    spec = password_spec('h', 'u')
    extra.data[spec.keyring_account] = 'in-pass'

    assert mgr.lookup(spec) is None                          # auto: libsecret/keyring only
    assert mgr.delete(spec) is False                         # auto doesn't touch `pass`
    assert extra.data.get(spec.keyring_account) == 'in-pass'  # left untouched

    mgr.set_selected('pass')                                 # explicit selection reaches it
    assert mgr.lookup(spec) == 'in-pass'
    assert mgr.delete(spec) is True
    assert spec.keyring_account not in extra.data


def test_all_available_backends_public_api(manager):
    mgr, primary, fallback = manager
    assert mgr.all_available_backends() == mgr._all_available_backends()


def test_libsecret_iter_credentials_maps_search_results(monkeypatch):
    # iter_credentials enumerates via Secret.password_search and returns (attributes, secret).
    class FakeValue:
        def __init__(self, text):
            self._t = text

        def get_text(self):
            return self._t

    class FakeItem:
        def __init__(self, attrs, secret):
            self._a = attrs
            self._s = secret

        def get_attributes(self):
            return dict(self._a)

        def retrieve_secret_sync(self, _c):
            return FakeValue(self._s)

    class FakeFlags:
        ALL = 1
        LOAD_SECRETS = 2
        UNLOCK = 4

    class FakeSecret:
        SearchFlags = FakeFlags

        @staticmethod
        def password_search_sync(schema, attrs, flags, cancellable):
            assert attrs == {'application': 'sshPilot'}
            assert flags == (FakeFlags.ALL | FakeFlags.LOAD_SECRETS | FakeFlags.UNLOCK)
            return [FakeItem({'type': 'ssh_password', 'host': 'h', 'username': 'u'}, 'pw')]

    monkeypatch.setattr(ss, 'Secret', FakeSecret)
    monkeypatch.setattr(ss, 'get_schema', lambda: object())   # non-None schema
    rows = ss.LibSecretBackend().iter_credentials()
    assert rows == [({'type': 'ssh_password', 'host': 'h', 'username': 'u'}, 'pw')]


def test_lookup_everywhere_ignores_exclusive_selection(manager):
    # lookup_everywhere (used by the credential manager) scans ALL available backends and
    # names the one that held the secret — even one the user has switched away from.
    mgr, primary, fallback = manager
    spec = password_spec('h', 'u')
    fallback.data[spec.keyring_account] = 'in-keyring'   # only in the non-selected backend
    mgr.set_selected('libsecret')                        # explicit selection = exclusive
    assert mgr.lookup(spec) is None                      # normal lookup honors exclusivity
    assert mgr.lookup_everywhere(spec) == ('in-keyring', 'keyring')
    assert mgr.lookup_everywhere(password_spec('nope', 'x')) is None


def test_active_backend_label_uses_describe(monkeypatch):
    monkeypatch.setattr(ss, 'is_macos', lambda: False)
    mgr = SecretManager()
    mgr._backends = {
        'libsecret': FakeBackend('libsecret', label='libsecret'),
        'keyring': FakeBackend('keyring', label='keyring:KWalletKeyring'),
    }
    assert mgr.active_backend_label() == 'libsecret'
    mgr.set_selected('keyring')
    assert mgr.active_backend_label() == 'keyring:KWalletKeyring'


def test_keyring_backend_describe(monkeypatch):
    class _Backend:
        pass

    class FakeKeyring:
        @staticmethod
        def get_keyring():
            return _Backend()

    monkeypatch.setattr(ss, 'keyring', FakeKeyring)
    assert ss.KeyringBackend().describe() == 'keyring:_Backend'


def test_pass_path_sanitized_but_keyring_account_raw():
    spec = password_spec('ho/st', 'us/er')
    assert spec.pass_path == 'sshpilot/password/us_er@ho_st'   # no stray '/'
    assert spec.keyring_account == 'us/er@ho/st'               # legacy key unchanged

    pspec = passphrase_spec('/home/u/.ssh/id_ed25519')
    assert pspec.pass_path == 'sshpilot/passphrase/_home_u_.ssh_id_ed25519'
    assert pspec.keyring_account == '/home/u/.ssh/id_ed25519'  # legacy key unchanged


# --- pass backend argv -------------------------------------------------------

def test_pass_backend_argv(monkeypatch):
    calls = []

    class _Result:
        returncode = 0
        stdout = b'secretvalue\n'
        stderr = b''

    def fake_run(argv, input=None, capture_output=None, env=None, check=None, timeout=None, **kwargs):
        calls.append((list(argv), input))
        return _Result()

    monkeypatch.setattr(ss.subprocess, 'run', fake_run)
    backend = ss.PassBackend()
    backend._bin = '/usr/bin/pass'
    spec = password_spec('h', 'u')

    assert backend.store(spec, 'secretvalue') is True
    assert calls[-1] == (['/usr/bin/pass', 'insert', '-m', '-f', 'sshpilot/password/u@h'], b'secretvalue')

    assert backend.lookup(spec) == 'secretvalue'
    assert calls[-1][0] == ['/usr/bin/pass', 'show', 'sshpilot/password/u@h']

    assert backend.delete(spec) is True
    assert calls[-1][0] == ['/usr/bin/pass', 'rm', '-f', 'sshpilot/password/u@h']


# --- rbw (github.com/doy/rbw) CLI backend ------------------------------------

def _rbw_fake(*, unlocked=True, get_out=b'', folder_names=()):
    """Fake subprocess.run for rbw: dispatches on the subcommand.

    ``unlocked`` drives ``rbw unlocked``'s exit code. ``folder_names`` are the item
    names present in our folder — served by ``rbw list --fields name,folder`` (the
    cached membership source for lookup/existence). ``get_out`` is the ``rbw get``
    body for a present item."""
    calls = []

    class _R:
        def __init__(self, rc=0, out=b''):
            self.returncode = rc
            self.stdout = out
            self.stderr = b''

    def fake_run(argv, input=None, capture_output=None, env=None, check=None,
                 timeout=None, **kwargs):
        calls.append((list(argv), input))
        sub = argv[1]
        if sub == 'unlocked':
            return _R(0 if unlocked else 1)
        if sub == 'list':
            out = ''.join(f'{n}\tsshPilot\n' for n in folder_names).encode()
            return _R(0, out)
        if sub == 'get':
            name = argv[-1]
            return _R(0, get_out) if name in folder_names else _R(1, b'')
        return _R(0)

    return calls, fake_run


def test_rbw_backend_gated_when_locked(monkeypatch):
    calls, fake = _rbw_fake(unlocked=False)
    monkeypatch.setattr(ss.subprocess, 'run', fake)
    b = ss.RbwBackend(); b._bin = '/usr/bin/rbw'
    spec = password_spec('h', 'u')
    assert b.lookup(spec) is None
    assert b.store(spec, 's') is False
    assert b.delete(spec) is False
    # Locked vault must never reach get/add/edit/remove — only `unlocked` was asked.
    assert calls and all(c[0][1] == 'unlocked' for c in calls)


def test_rbw_backend_lookup(monkeypatch):
    calls, fake = _rbw_fake(unlocked=True, get_out=b'secretvalue\n', folder_names=('u@h',))
    monkeypatch.setattr(ss.subprocess, 'run', fake)
    b = ss.RbwBackend(); b._bin = '/usr/bin/rbw'
    assert b.lookup(password_spec('h', 'u')) == 'secretvalue'
    assert calls[-1][0] == ['/usr/bin/rbw', 'get', '--folder', 'sshPilot', 'u@h']


def test_rbw_backend_lookup_miss_skips_get(monkeypatch):
    # A name not in our folder resolves from the cached `list` — no slow `rbw get`.
    calls, fake = _rbw_fake(unlocked=True, folder_names=())
    monkeypatch.setattr(ss.subprocess, 'run', fake)
    b = ss.RbwBackend(); b._bin = '/usr/bin/rbw'
    assert b.lookup(password_spec('h', 'u')) is None
    assert any(c[0][1] == 'list' for c in calls)
    assert not any(c[0][1] == 'get' for c in calls)


def test_rbw_backend_names_cache_reused(monkeypatch):
    # A burst of distinct misses triggers a single `rbw list`, not one per lookup.
    calls, fake = _rbw_fake(unlocked=True, folder_names=())
    monkeypatch.setattr(ss.subprocess, 'run', fake)
    b = ss.RbwBackend(); b._bin = '/usr/bin/rbw'
    for i in range(5):
        assert b.lookup(password_spec(f'h{i}', 'u')) is None
    assert sum(1 for c in calls if c[0][1] == 'list') == 1


def test_rbw_backend_value_cache(monkeypatch):
    # A hit is cached: the second lookup and peek() serve the value without a new `rbw get`.
    calls, fake = _rbw_fake(unlocked=True, get_out=b'topsecret\n', folder_names=('u@h',))
    monkeypatch.setattr(ss.subprocess, 'run', fake)
    b = ss.RbwBackend(); b._bin = '/usr/bin/rbw'
    spec = password_spec('h', 'u')
    assert b.lookup(spec) == 'topsecret'
    gets = sum(1 for c in calls if c[0][1] == 'get')
    assert b.lookup(spec) == 'topsecret'            # served from cache
    assert sum(1 for c in calls if c[0][1] == 'get') == gets   # no extra `get`
    assert b.peek('u@h') == 'topsecret'             # cache-only, still no new subprocess
    assert sum(1 for c in calls if c[0][1] == 'get') == gets
    # A fresh instance (the askpass subprocess) has no cache.
    assert ss.RbwBackend().peek('u@h') is None


def test_rbw_peek_refuses_when_locked_and_lock_clears_cache(monkeypatch):
    # Security: a locked agent must not serve cached secrets, and an explicit lock()
    # wipes the in-memory cache. rbw can auto-lock (lock_timeout) or be locked via the
    # Preferences button without clearing our cache, so peek() gates on live agent state.
    import time as _t
    b = ss.RbwBackend(); b._bin = '/usr/bin/rbw'
    b._values['u@h'] = ('cachedsecret', _t.monotonic())

    b.is_unlocked = lambda: True
    assert b.peek('u@h') == 'cachedsecret'
    b.is_unlocked = lambda: False
    assert b.peek('u@h') is None            # locked -> never serve the cached value

    b.is_unlocked = lambda: True
    b._values['u@h'] = ('cachedsecret', _t.monotonic())
    b.lock()                                 # explicit lock wipes plaintext from memory
    assert b.peek('u@h') is None


def test_rbw_value_cache_invalidated_on_store_and_delete(monkeypatch):
    calls, fake = _rbw_fake(unlocked=True, get_out=b'v1\n', folder_names=('u@h',))
    monkeypatch.setattr(ss.subprocess, 'run', fake)
    b = ss.RbwBackend(); b._bin = '/usr/bin/rbw'
    spec = password_spec('h', 'u')
    assert b.lookup(spec) == 'v1'
    assert b.peek('u@h') == 'v1'
    b.store(spec, 'v2')                 # a write must drop the stale cached value
    assert b.peek('u@h') is None
    b._values['u@h'] = ('v3', __import__('time').monotonic())
    b.delete(spec)                      # so must a delete
    assert b.peek('u@h') is None


def test_rbw_backend_store_add_then_edit(monkeypatch):
    spec = password_spec('h', 'u')
    # Not present (folder empty) -> `add`, item body piped on stdin (first line = password).
    calls, fake = _rbw_fake(unlocked=True, folder_names=())
    monkeypatch.setattr(ss.subprocess, 'run', fake)
    b = ss.RbwBackend(); b._bin = '/usr/bin/rbw'
    assert b.store(spec, 'secretvalue') is True
    assert calls[-1] == (['/usr/bin/rbw', 'add', '--folder', 'sshPilot', 'u@h'], b'secretvalue\nSaved by SSH Pilot\n')

    # Already present -> `edit` (update in place, no duplicate).
    calls, fake = _rbw_fake(unlocked=True, folder_names=('u@h',))
    monkeypatch.setattr(ss.subprocess, 'run', fake)
    b = ss.RbwBackend(); b._bin = '/usr/bin/rbw'
    assert b.store(spec, 'newsecret') is True
    assert calls[-1] == (['/usr/bin/rbw', 'edit', '--folder', 'sshPilot', 'u@h'], b'newsecret\nSaved by SSH Pilot\n')


def test_rbw_backend_delete(monkeypatch):
    calls, fake = _rbw_fake(unlocked=True)
    monkeypatch.setattr(ss.subprocess, 'run', fake)
    b = ss.RbwBackend(); b._bin = '/usr/bin/rbw'
    assert b.delete(password_spec('h', 'u')) is True
    assert calls[-1][0] == ['/usr/bin/rbw', 'remove', '--folder', 'sshPilot', 'u@h']


def test_rbw_registered_session_backed_and_availability(monkeypatch):
    monkeypatch.setattr(ss, 'is_macos', lambda: False)
    mgr = ss.SecretManager()
    assert 'rbw' in mgr.registered_backends()
    b = mgr.get_backend('rbw')
    assert isinstance(b, ss.RbwBackend)
    assert b.session_backed is True
    assert mgr.is_session_backed('rbw') is True
    monkeypatch.setattr(ss, 'resolve_host_binary', lambda name: None)
    assert b.is_available() is False
    monkeypatch.setattr(ss, 'resolve_host_binary', lambda name: ['/usr/bin/rbw'])
    assert b.is_available() is True


def test_rbw_backend_unlock_installs_stable_pinentry_helper(monkeypatch, tmp_path):
    """rbw ``config set`` stops the agent — install the helper once, never restore."""
    cfg = {"email": "a@example.com", "pinentry": "pinentry-gnome3"}
    calls = []
    seen_unlock_env = []

    class _R:
        def __init__(self, rc=0, out=b''):
            self.returncode = rc
            self.stdout = out
            self.stderr = b''

    def fake_run(argv, input=None, capture_output=None, env=None, check=None,
                 timeout=None, **kwargs):
        calls.append(list(argv))
        sub = argv[1]
        if sub == "unlocked":
            return _R(1)
        if sub == "config":
            if argv[2] == "show":
                return _R(0, json.dumps(cfg).encode())
            if argv[2] == "set" and argv[3] == "pinentry":
                cfg["pinentry"] = argv[4]
                return _R(0)
            if argv[2] == "unset":
                cfg.pop(argv[3], None)
                return _R(0)
        if sub == "unlock":
            seen_unlock_env.append(dict(env or {}))
            helper = cfg.get("pinentry")
            pinfile = (env or {}).get("PINENTRY_USER_DATA")
            assert helper and os.path.isfile(helper)
            assert pinfile and os.path.isfile(pinfile)
            with open(pinfile, "rb") as fh:
                assert fh.read() == b"sentinel-master"
            return _R(0)
        return _R(0)

    monkeypatch.setattr(ss.subprocess, "run", fake_run)
    monkeypatch.setattr(
        "sshpilot.platform_utils.get_managed_bw_cli_dir",
        lambda: str(tmp_path / "bin"),
    )
    backend = ss.RbwBackend()
    backend._bin = "/usr/bin/rbw"
    assert backend.unlock("sentinel-master") is True
    helper = cfg["pinentry"]
    if sys.platform == "win32":
        assert helper.endswith("rbw-pinentry.cmd")
        script = helper[: -len(".cmd")] + ".py"
    else:
        assert helper.endswith("rbw-pinentry")
        script = helper
    assert os.path.isfile(helper)
    with open(script, encoding="utf-8") as fh:
        assert "pinentry-gnome3" in fh.read()
    assert seen_unlock_env and seen_unlock_env[0].get("PINENTRY_USER_DATA")
    pin_leftovers = list((tmp_path / "bin").glob("rbw-pin-*"))
    assert pin_leftovers == []
    assert ["/usr/bin/rbw", "unlock"] in calls
    assert ["/usr/bin/rbw", "sync"] in calls
    set_calls = [c for c in calls if c[:4] == ["/usr/bin/rbw", "config", "set", "pinentry"]]
    assert len(set_calls) == 1
    calls.clear()
    seen_unlock_env.clear()
    assert backend.unlock("sentinel-master") is True
    assert [c for c in calls if c[:4] == ["/usr/bin/rbw", "config", "set", "pinentry"]] == []
    assert ["/usr/bin/rbw", "unlock"] in calls


# --- ssh-agent "don't store" null backend ------------------------------------

def test_ssh_agent_backend_is_null():
    a = ss.SSHAgentBackend()
    assert a.is_available() is True
    assert a.store(password_spec('h', 'u'), 's') is True   # claims success
    assert a.lookup(password_spec('h', 'u')) is None
    assert a.delete(password_spec('h', 'u')) is False


def test_persists_secrets_false_for_agent(manager):
    mgr, *_ = manager
    mgr.register_backend('agent', ss.SSHAgentBackend())
    assert mgr.persists_secrets() is True
    mgr.set_selected('agent')
    assert mgr.persists_secrets() is False
    mgr.set_selected('auto')
    assert mgr.persists_secrets() is True


def test_agent_selected_stores_nothing_and_blocks_fallback(manager):
    mgr, primary, fallback = manager
    mgr.register_backend('agent', ss.SSHAgentBackend())
    mgr.set_selected('agent')
    spec = password_spec('h', 'u')
    assert mgr.store(spec, 's') is True
    assert spec.keyring_account not in primary.data    # wrote nowhere
    assert spec.keyring_account not in fallback.data


def test_agent_selected_lookup_ignores_other_stores(manager):
    mgr, primary, fallback = manager
    mgr.register_backend('agent', ss.SSHAgentBackend())
    spec = password_spec('h', 'u')
    primary.data[spec.keyring_account] = 'leftover'
    mgr.set_selected('agent')
    assert mgr.lookup(spec) is None                     # authoritative: no read-through


def test_agent_selected_delete_only_consults_agent(manager):
    mgr, primary, fallback = manager
    mgr.register_backend('agent', ss.SSHAgentBackend())
    spec = password_spec('h', 'u')
    primary.data[spec.keyring_account] = 'x'
    fallback.data[spec.keyring_account] = 'y'
    mgr.set_selected('agent')
    assert mgr.delete(spec) is False
    assert spec.keyring_account in primary.data
    assert spec.keyring_account in fallback.data


# --- session-backed backends (unlock / lock / timeout) -----------------------

class FakeSessionBackend(ss.SecretBackend):
    session_backed = True

    def __init__(self, name='vault'):
        self.name = name
        self._unlocked = False
        self.data = {}

    def is_available(self):
        return True

    def is_unlocked(self):
        return self._unlocked

    def unlock(self, secret):
        self._unlocked = (secret == 'correct')
        return self._unlocked

    def lock(self):
        self._unlocked = False

    def store(self, spec, secret):
        if not self._unlocked:
            return False
        self.data[spec.keyring_account] = secret
        return True

    def lookup(self, spec):
        return self.data.get(spec.keyring_account) if self._unlocked else None

    def delete(self, spec):
        return self.data.pop(spec.keyring_account, None) is not None


def test_selected_needs_unlock_and_unlock_selected(manager):
    mgr, *_ = manager
    mgr.register_backend('vault', FakeSessionBackend())
    mgr.set_selected('vault')
    assert mgr.selected_needs_unlock() is True
    assert mgr.unlock_selected('wrong') is False
    assert mgr.selected_needs_unlock() is True
    assert mgr.unlock_selected('correct') is True
    assert mgr.selected_needs_unlock() is False


def test_lock_all_relocks_session_backend(manager):
    mgr, *_ = manager
    mgr.register_backend('vault', FakeSessionBackend())
    mgr.set_selected('vault')
    assert mgr.unlock_selected('correct') is True
    mgr.lock_all()
    assert mgr.selected_needs_unlock() is True


def test_store_no_fallback_when_selected_session_backend_locked(manager):
    # A selected, available-but-locked session backend must NOT silently fall back
    # to libsecret/keyring — otherwise the secret lands somewhere the user didn't pick.
    mgr, primary, fallback = manager
    vault = FakeSessionBackend('vault')          # session_backed, available, locked
    mgr.register_backend('vault', vault)
    mgr.set_selected('vault')
    spec = password_spec('h', 'u')

    assert mgr.store(spec, 's') is False          # stored nowhere
    assert spec.keyring_account not in primary.data
    assert spec.keyring_account not in fallback.data

    # Once unlocked, the secret goes to the selected backend (still no fallback).
    assert vault.unlock('correct') is True
    assert mgr.store(spec, 's') is True
    assert vault.data[spec.keyring_account] == 's'
    assert spec.keyring_account not in primary.data


def test_lookup_no_fallthrough_when_selected_session_backend_locked(manager):
    # Security: a locked (or failed-to-unlock) selected vault must NOT serve a stale
    # copy of the secret from another store. A wrong master password => no access.
    mgr, primary, fallback = manager
    vault = FakeSessionBackend('vault')          # session_backed, available, locked
    mgr.register_backend('vault', vault)
    mgr.set_selected('vault')
    spec = password_spec('h', 'u')
    primary.data[spec.keyring_account] = 'stale-libsecret-pw'   # legacy copy elsewhere

    assert mgr.unlock_selected('wrong') is False  # failed unlock -> still locked
    assert mgr.lookup(spec) is None               # must NOT fall through to libsecret

    # Unlocked but secret not in vault: still no read-through to legacy stores.
    assert vault.unlock('correct') is True
    assert mgr.lookup(spec) is None


def test_lookup_no_fallthrough_when_explicit_session_backend_unlocked(manager):
    mgr, primary, fallback = manager
    vault = FakeSessionBackend('vault')
    vault.unlock('correct')
    mgr.register_backend('vault', vault)
    mgr.set_selected('vault')
    spec = password_spec('h', 'u')
    primary.data[spec.keyring_account] = 'stale-libsecret-pw'
    fallback.data[spec.keyring_account] = 'stale-keyring-pw'
    assert mgr.lookup(spec) is None


def test_delete_only_selected_backend_when_explicit(manager):
    mgr, primary, fallback = manager
    spec = password_spec('h', 'u')
    primary.data[spec.keyring_account] = 'in-libsecret'
    fallback.data[spec.keyring_account] = 'in-keyring'
    mgr.set_selected('keyring')
    assert mgr.delete(spec) is True
    assert spec.keyring_account not in fallback.data
    assert spec.keyring_account in primary.data


def test_store_no_fallback_when_explicit_session_backend_unlocked(manager):
    # Unlocked vault selected but store fails -> must not land in libsecret/keyring.
    mgr, primary, fallback = manager
    vault = FakeSessionBackend('vault')
    vault.unlock('correct')

    def fail_store(spec, secret):
        return False

    vault.store = fail_store
    mgr.register_backend('vault', vault)
    mgr.set_selected('vault')
    spec = password_spec('h', 'u')
    assert mgr.store(spec, 's') is False
    assert spec.keyring_account not in primary.data
    assert spec.keyring_account not in fallback.data


def test_unavailable_explicit_backend_warns_and_no_fallthrough(manager, caplog):
    # Selecting a backend that is UNAVAILABLE (e.g. bitwarden with no `bw`) must not
    # silently resolve to nothing — it logs a warning — and must NOT read/write a stale
    # copy in another store.
    import logging
    mgr, primary, fallback = manager
    broken = FakeBackend('broken', available=False)
    broken.fail_store = True                       # an unavailable store fails
    mgr.register_backend('broken', broken)
    mgr.set_selected('broken')
    spec = password_spec('h', 'u')
    fallback.data[spec.keyring_account] = 'stale-keyring'   # a stale copy elsewhere

    with caplog.at_level(logging.WARNING):
        assert mgr.lookup(spec) is None            # no fallthrough to keyring
        assert mgr.store(spec, 's') is False       # not stored anywhere
    assert spec.keyring_account not in primary.data
    assert 'unavailable' in caplog.text.lower() and 'broken' in caplog.text.lower()


def test_unavailable_backend_warning_is_deduped(manager, caplog):
    import logging
    mgr, primary, fallback = manager
    mgr.register_backend('broken', FakeBackend('broken', available=False))
    mgr.set_selected('broken')
    spec = password_spec('h', 'u')
    with caplog.at_level(logging.WARNING):
        mgr.lookup(spec)
        mgr.lookup(spec)
        mgr.lookup(spec)
    hits = [r for r in caplog.records if 'unavailable' in r.getMessage().lower()]
    assert len(hits) == 1                          # warned once, not per call


def test_master_password_spec_uses_only_schema_attrs():
    spec = ss.master_password_spec('bitwarden', '')
    assert spec.keyring_account == 'bitwarden-master:default'
    assert spec.attributes == {
        'application': 'sshPilot',
        'type': 'vault_master',
        'key_path': 'bitwarden-master:default',
    }
    # libsecret's schema only has these attribute names; must not invent new ones.
    assert set(spec.attributes) <= {'application', 'type', 'key_path', 'host', 'username'}
    # distinct per account/profile so multiple accounts don't collide.
    assert ss.master_password_spec('bitwarden', '/data/work').keyring_account \
        != spec.keyring_account


def test_master_password_stored_in_keyring_not_selected_vault(manager):
    # The master password must land in the platform keyring (libsecret) even when a
    # session vault is the selected backend — it can't live in the vault it unlocks.
    mgr, primary, fallback = manager
    vault = FakeSessionBackend('vault')
    vault.unlock('correct')
    mgr.register_backend('vault', vault)
    mgr.set_selected('vault')
    spec = ss.master_password_spec('vault', '')

    assert mgr.store_in_keyring(spec, 'master-pw') is True
    assert primary.data[spec.keyring_account] == 'master-pw'     # libsecret got it
    assert spec.keyring_account not in vault.data                # NOT the selected vault
    assert mgr.lookup_in_keyring(spec) == 'master-pw'
    assert mgr.delete_in_keyring(spec) is True
    assert mgr.lookup_in_keyring(spec) is None


@pytest.mark.parametrize('status, refused', [(-25244, True), (-128, True), (-25300, False)])
def test_keychain_refusing_a_delete_is_not_reported_as_absent(monkeypatch, status, refused):
    # keyring raises PasswordDeleteError for both; only its cause differs.
    class _Keyring:
        @staticmethod
        def get_keyring():
            return object()

        @staticmethod
        def delete_password(service, account):
            raise RuntimeError("Can't delete password in keychain") from OSError(status, 'x')

    monkeypatch.setattr(ss, 'keyring', _Keyring)
    monkeypatch.setattr(ss.sys, 'platform', 'darwin')
    monkeypatch.setattr(
        ss.KeyringBackend, '_delete_with_macos_tool', staticmethod(lambda spec: False))
    mgr = ss.SecretManager()
    spec = ss.master_password_spec('keepassxc', '/db.kdbx')

    assert mgr.get_backend('keyring').delete(spec) is False
    if refused:
        with pytest.raises(ss.SecretDeleteRefused):
            mgr.delete_in_keyring(spec)
    else:
        assert mgr.delete_in_keyring(spec) is False


@pytest.mark.parametrize('status, tool_used', [(-25244, True), (-128, False)])
def test_entry_of_another_build_is_removed_and_replaced_on_macos(
        monkeypatch, status, tool_used):
    spec = ss.master_password_spec('keepassxc', '/db.kdbx')
    entries = {spec.keyring_account: 'old', 'another': 'kept'}
    foreign = {spec.keyring_account}
    commands = []

    class _Keyring:
        @staticmethod
        def get_keyring():
            return object()

        @staticmethod
        def delete_password(service, account):
            if account in foreign:
                raise RuntimeError('refused') from OSError(status, 'x')
            del entries[account]

        @classmethod
        def set_password(cls, service, account, secret):
            if account in entries:
                cls.delete_password(service, account)
            entries[account] = secret

    def _run(argv, **_kwargs):
        commands.append(argv)
        account = argv[argv.index('-a') + 1]
        entries.pop(account)
        foreign.discard(account)
        return ss.subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(ss, 'keyring', _Keyring)
    monkeypatch.setattr(ss.sys, 'platform', 'darwin')
    monkeypatch.setattr(ss.subprocess, 'run', _run)
    backend = ss.KeyringBackend()

    assert backend.store(spec, 'new') is tool_used
    assert entries[spec.keyring_account] == ('new' if tool_used else 'old')
    foreign.add(spec.keyring_account)
    assert backend.delete(spec) is tool_used
    assert (spec.keyring_account in entries) is not tool_used
    assert entries['another'] == 'kept'
    assert len(commands) == (2 if tool_used else 0)


def test_selected_master_spec_tracks_selection_and_profile(manager, monkeypatch):
    # The unlock dialog (save) and Preferences (forget) must key off the SAME spec.
    mgr, primary, fallback = manager
    mgr.register_backend('vault', FakeSessionBackend('vault'))
    mgr.set_selected('vault')
    monkeypatch.delenv('BITWARDENCLI_APPDATA_DIR', raising=False)
    assert ss.selected_master_spec(mgr).keyring_account == 'vault-master:default'
    monkeypatch.setenv('BITWARDENCLI_APPDATA_DIR', '/data/work')
    assert ss.selected_master_spec(mgr).keyring_account == 'vault-master:/data/work'


def test_lookup_in_keyring_ignores_non_keyring_backend_copy(manager):
    # A value present only in a non-keyring backend (e.g. `pass`) must not be returned by
    # the keyring-only lookup used for the master password.
    mgr, primary, fallback = manager
    extra = mgr._backends['pass']
    extra._available = True
    spec = ss.master_password_spec('bitwarden', '')
    extra.data[spec.keyring_account] = 'in-pass'
    assert mgr.lookup_in_keyring(spec) is None


def test_bitwarden_is_available_reresolves_bw(monkeypatch):
    # is_available() must reflect a `bw` that appears AFTER the backend is built,
    # so a newly-installed CLI is detected without restarting the app.
    from sshpilot import platform_utils

    present = {'ok': False}

    def fake_resolve():
        if not present['ok']:
            return None
        return ['/usr/local/bin/bw']

    # is_available() resolves the argv prefix via the non-verifying (cheap) path,
    # which never spawns `bw --version` on the GTK main thread.
    monkeypatch.setattr(platform_utils, 'resolve_bw_cli_unverified', fake_resolve)
    backend = ss.BitwardenBackend()
    assert backend.is_available() is False
    present['ok'] = True                          # bw installed after construction
    assert backend.is_available() is True


def _consume_spawn_options(args):
    """Pop leading flatpak-spawn options off ``args``; decode env forwarding.

    Mirrors the host side: only vars forwarded via ``--env-fd`` (``env -0``
    payload) or ``--env=`` reach the host process — the sandbox subprocess
    ``env=`` never does. Returns ``(host_env, remaining_args)``.
    """
    host_env = {}
    args = list(args)
    while args and args[0].startswith('--'):
        opt = args.pop(0)
        if opt.startswith('--env-fd='):
            data = os.pread(int(opt[len('--env-fd='):]), 65536, 0)
            host_env.update(
                item.split('=', 1) for item in data.decode().split('\0') if item
            )
        elif opt.startswith('--env='):
            key, _, value = opt[6:].partition('=')
            host_env[key] = value
    return host_env, args


def test_bitwarden_flatpak_uses_host_spawn(monkeypatch):
    from sshpilot import platform_utils

    calls = []

    def fake_resolve():
        return ['/usr/bin/flatpak-spawn', '--host', 'bw']

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return _Result(0, b'You are logged in!\n')

    monkeypatch.setattr(platform_utils, 'resolve_bw_cli_unverified', fake_resolve)
    monkeypatch.setattr(ss.subprocess, 'run', fake_run)
    backend = ss.BitwardenBackend()
    assert backend.is_available() is True
    assert backend.needs_login() is False
    assert len(calls) == 1
    argv = calls[0]
    assert argv[0:2] == ['/usr/bin/flatpak-spawn', '--host']
    assert argv[-4:] == ['bw', '--nointeraction', 'login', '--check']
    # Host spawn forwards env only via ``--env-fd`` between ``--host`` and ``bw``.
    for flag in argv[2:-4]:
        assert flag.startswith('--env-fd=')


def test_bitwarden_flatpak_forwards_password_via_env_fd(monkeypatch):
    """Regression: Flatpak host ``bw`` never sees sandbox ``BW_PASSWORD`` unless
    it is forwarded through ``flatpak-spawn --host --env-fd=…`` — otherwise unlock
    fails with ``Master password is required.`` even when the typed password is
    correct. And the secret must travel via the fd, never in argv itself.
    """
    from sshpilot import platform_utils

    captured = []

    def fake_resolve():
        return ['/usr/bin/flatpak-spawn', '--host', 'bw']

    def fake_run(argv, **kwargs):
        argv = list(argv)
        args = argv[2:] if argv[:2] == ['/usr/bin/flatpak-spawn', '--host'] else []
        host_env, args = _consume_spawn_options(args)
        captured.append((argv, host_env))
        if not args or args[0] != 'bw':
            return _Result(1, b'', b'unexpected argv')
        cmd = [a for a in args[1:] if a != '--nointeraction']
        if cmd[:1] == ['unlock']:
            if '--passwordenv' in cmd:
                name = cmd[cmd.index('--passwordenv') + 1]
                if not host_env.get(name):
                    return _Result(1, b'', b'Master password is required.')
            return _Result(0, b'SESSION\n')
        if cmd[:2] == ['list', 'items']:
            return _Result(0, b'[]')
        if cmd[:1] == ['sync']:
            return _Result(0, b'')
        return _Result(1, b'', b'unexpected: %s' % cmd)

    monkeypatch.setattr(platform_utils, 'resolve_bw_cli_unverified', fake_resolve)
    monkeypatch.setattr(ss.subprocess, 'run', fake_run)
    backend = ss.BitwardenBackend()
    assert backend.unlock('correct-master') is True

    unlock_argv, unlock_env = next(t for t in captured if 'unlock' in t[0])
    assert unlock_env.get('BW_PASSWORD') == 'correct-master'
    # The secret must never appear on the command line (/proc/<pid>/cmdline).
    assert all('correct-master' not in a for a in unlock_argv)
    host_i = unlock_argv.index('--host')
    bw_i = unlock_argv.index('bw')
    fd_i = next(i for i, a in enumerate(unlock_argv) if a.startswith('--env-fd='))
    assert host_i < fd_i < bw_i


def test_bitwarden_flatpak_login_forwards_password_via_env_fd(monkeypatch):
    from sshpilot import platform_utils

    captured = []

    def fake_resolve():
        return ['/usr/bin/flatpak-spawn', '--host', 'bw']

    def fake_run(argv, **kwargs):
        argv = list(argv)
        args = argv[2:] if argv[:2] == ['/usr/bin/flatpak-spawn', '--host'] else []
        host_env, args = _consume_spawn_options(args)
        captured.append((argv, host_env))
        cmd = [a for a in args[1:] if a != '--nointeraction'] if args and args[0] == 'bw' else []
        if cmd[:1] == ['login'] and '--passwordenv' in cmd:
            name = cmd[cmd.index('--passwordenv') + 1]
            if not host_env.get(name):
                return _Result(1, b'', b'Master password is required.')
            return _Result(0, json.dumps({"success": True, "data": "LOGIN_SESSION"}).encode())
        return _Result(1, b'', b'unexpected')

    monkeypatch.setattr(platform_utils, 'resolve_bw_cli_unverified', fake_resolve)
    monkeypatch.setattr(ss.subprocess, 'run', fake_run)
    backend = ss.BitwardenBackend()
    ok, detail, needs_2fa = backend.login_with_password('user@host', 'mp')
    assert ok is True and detail == '' and needs_2fa is False
    login_argv, login_env = next(t for t in captured if 'login' in t[0])
    assert login_env.get('BW_PASSWORD') == 'mp'
    assert all('mp' != a and 'BW_PASSWORD=mp' not in a for a in login_argv)


def test_non_session_backend_needs_no_unlock(manager):
    mgr, *_ = manager
    mgr.set_selected('keyring')
    assert mgr.selected_needs_unlock() is False
    assert mgr.unlock_selected('whatever') is True   # no-op success


# --- Bitwarden / Vaultwarden backend argv & session --------------------------

class _Result:
    def __init__(self, returncode=0, stdout=b'', stderr=b''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


# The note SSH Pilot writes on every item it creates; marks the item as its own.
OWN = "Saved by SSH Pilot"


class FakeBw:
    """In-memory stand-in for the ``bw`` CLI, installed as ``ss.subprocess.run``."""

    def __init__(self, status="locked", items=None, *, unlock_ok=True, folders=None,
                 premium=True):
        self.status = status
        self.premium = premium
        self.attachment_data = {}  # attachment id -> bytes
        self.fail_attachment_delete = False
        self.items = [dict(i) for i in (items or [])]
        self.folders = [dict(f) for f in (folders or [])]
        self.unlock_ok = unlock_ok
        self.calls = []            # each: bw args (without bin / --nointeraction)
        self.envs = []             # the env dict each call was spawned with
        self.search_terms = []     # search values seen on `list items` (None = full)
        self._n = 0

    @staticmethod
    def _bw_command(argv):
        args = list(argv)
        host_env = {}
        if len(args) >= 3 and os.path.basename(args[0]) == "flatpak-spawn" and args[1] == "--host":
            # Decode flatpak-spawn host options (``--env-fd``, ``--env=``, …).
            host_env, args = _consume_spawn_options(args[2:])
            if args:
                args = args[1:]  # drop host ``bw`` path/name
        elif args:
            args = args[1:]
        return [a for a in args if a != '--nointeraction'], host_env

    def run(self, argv, input=None, capture_output=None, env=None, check=None,
            timeout=None, pass_fds=(), creationflags=0):
        cmd, host_env = self._bw_command(argv)
        merged = dict(env or {})
        merged.update(host_env)
        self.calls.append(cmd)
        self.envs.append(merged)
        # Prefer host-forwarded secrets when present (Flatpak --env-fd path).
        env = merged
        if cmd[:1] == ['status']:
            return _Result(0, json.dumps({"status": self.status}).encode())
        if cmd[:2] == ['login', '--check']:
            if self.status == "unauthenticated":
                return _Result(1, b'', b'You are not logged in.')
            return _Result(0, b'You are logged in!\n')
        if cmd[:1] == ['unlock']:
            # Mirror real ``bw unlock --passwordenv``: empty/missing password →
            # "Master password is required." (the Flatpak env-forwarding bug).
            if '--passwordenv' in cmd:
                idx = cmd.index('--passwordenv')
                env_name = cmd[idx + 1] if idx + 1 < len(cmd) else 'BW_PASSWORD'
                if not (env or {}).get(env_name):
                    return _Result(1, b'', b'Master password is required.')
            if self.status == "unauthenticated" or not self.unlock_ok:
                return _Result(1, b'', b'unlock failed')
            self.status = "unlocked"
            return _Result(0, b'SESSION\n')
        if cmd[:1] == ['sync'] or cmd[:1] == ['config']:
            return _Result(0, b'')
        if cmd[:1] == ['logout']:
            self.status = "unauthenticated"
            return _Result(0, b'')
        if cmd[:1] == ['login']:
            if '--apikey' in cmd:
                if not (env or {}).get('BW_CLIENTID') or not (env or {}).get('BW_CLIENTSECRET'):
                    return _Result(1, b'', b'client id and secret required')
                self.status = "locked"
                return _Result(0, b'')
            if cmd[:2] == ['login', '--sso']:
                self.status = "locked"
                return _Result(0, b'')
            email = cmd[1] if len(cmd) > 1 and not cmd[1].startswith('-') else ''
            if email == 'bad@example.com':
                return _Result(1, b'', b'Invalid credentials')
            if '--code' not in cmd and email == '2fa@example.com':
                return _Result(
                    1,
                    b'{"success":false,"message":"Login failed."}',
                )
            if email:
                if '--passwordenv' in cmd:
                    env_name = cmd[cmd.index('--passwordenv') + 1]
                    if not (env or {}).get(env_name):
                        return _Result(1, b'', b'Master password is required.')
                if '--raw' in cmd:
                    self.status = "unlocked"
                    if '--response' in cmd:
                        return _Result(
                            0,
                            json.dumps({"success": True, "data": "LOGIN_SESSION"}).encode(),
                        )
                    return _Result(0, b'LOGIN_SESSION\n')
                self.status = "locked"
                return _Result(0, b'')
            return _Result(1, b'', b'email required')
        if cmd[:2] == ['list', 'items']:
            search = cmd[cmd.index('--search') + 1] if '--search' in cmd else None
            self.search_terms.append(search)
            items = self.items
            if search:
                items = [i for i in items if search.lower() in (i.get("name", "").lower())]
            return _Result(0, json.dumps(items).encode())
        if cmd[:2] == ['list', 'folders']:
            return _Result(0, json.dumps(self.folders).encode())
        if cmd[:2] == ['create', 'folder']:
            self._n += 1
            folder = json.loads(base64.b64decode(input).decode())
            folder["id"] = f"FOLDER{self._n}"
            self.folders.append(folder)
            return _Result(0, json.dumps(folder).encode())
        if cmd[:2] == ['create', 'item']:
            self._n += 1
            item = json.loads(base64.b64decode(input).decode())
            item["id"] = f"NEW{self._n}"
            self.items.append(item)
            return _Result(0, json.dumps(item).encode())
        if cmd[:2] == ['edit', 'item']:
            iid = cmd[2]
            item = json.loads(base64.b64decode(input).decode())
            for idx, it in enumerate(self.items):
                if it.get("id") == iid:
                    # Like real ``bw edit``: attachments are not editable fields.
                    item.pop("attachments", None)
                    if "attachments" in it:
                        item["attachments"] = it["attachments"]
                    self.items[idx] = item
            return _Result(0, json.dumps(item).encode())
        if cmd[:2] == ['delete', 'item']:
            iid = cmd[2]
            self.items = [it for it in self.items if it.get("id") != iid]
            return _Result(0, b'')
        if cmd[:2] == ['create', 'attachment']:
            if not self.premium:
                return _Result(1, b'', b'Premium status is required to use this feature.')
            path = cmd[cmd.index('--file') + 1]
            iid = cmd[cmd.index('--itemid') + 1]
            item = next(it for it in self.items if it.get("id") == iid)
            self._n += 1
            with open(path, 'rb') as fh:
                self.attachment_data[f"ATT{self._n}"] = fh.read()
            item.setdefault("attachments", []).append(
                {"id": f"ATT{self._n}", "fileName": os.path.basename(path)})
            return _Result(0, json.dumps(item).encode())
        if cmd[:2] == ['delete', 'attachment']:
            if self.fail_attachment_delete:
                return _Result(1, b'', b'Server error.')
            aid, iid = cmd[2], cmd[cmd.index('--itemid') + 1]
            item = next(it for it in self.items if it.get("id") == iid)
            item["attachments"] = [a for a in item.get("attachments", []) if a["id"] != aid]
            self.attachment_data.pop(aid, None)
            return _Result(0, b'')
        if cmd[:2] == ['get', 'attachment']:
            if not self.premium:
                return _Result(1, b'', b'Premium status is required to use this feature.')
            name, iid = cmd[2], cmd[cmd.index('--itemid') + 1]
            item = next((it for it in self.items if it.get("id") == iid), {})
            found = [a for a in item.get("attachments", []) if a["fileName"] == name]
            if len(found) != 1:
                return _Result(1, b'', b'Not found.')
            assert '--raw' in cmd
            return _Result(0, self.attachment_data[found[0]["id"]])
        return _Result(1, b'', b'unknown')


def _boom_bw(*_a, **_k):
    raise AssertionError("warm-cache operation must not spawn bw")


def _make_backend(monkeypatch, fake):
    """A BitwardenBackend wired to a FakeBw via ss.subprocess.run."""
    b = ss.BitwardenBackend()
    b._bin = '/usr/bin/bw'
    monkeypatch.setattr(ss.subprocess, 'run', fake.run)
    return b


@pytest.fixture(autouse=True)
def _clean_bw_session():
    # unlock() exports BW_SESSION to os.environ directly (not via monkeypatch), so
    # isolate it around every test.
    os.environ.pop('BW_SESSION', None)
    yield
    os.environ.pop('BW_SESSION', None)


def test_bitwarden_unlock_warms_full_cache(monkeypatch):
    # unlock() warms the whole-vault cache (one full `bw list items`) while the spinner
    # is up, so lookups afterwards are in-memory hits.
    fake = FakeBw(status="locked",
                  items=[{"id": "ID1", "name": "u@h", "notes": OWN, "login": {"password": "hunter2"}}])
    b = _make_backend(monkeypatch, fake)
    assert b.unlock('master') is True
    assert fake.status == "unlocked"
    assert ['unlock'] in [c[:1] for c in fake.calls]
    assert fake.search_terms == [None]              # one whole-vault list (no --search)
    assert b._cache_complete is True
    monkeypatch.setattr(ss.subprocess, 'run', _boom_bw)
    assert b.lookup(password_spec('h', 'u')) == 'hunter2'   # warm-cache hit, no spawn


def test_lookup_after_unlock_is_cache_hit(monkeypatch):
    # After unlock, lookups hit the warm full cache — both a hit and a definitive miss
    # spawn no bw.
    fake = FakeBw(status="locked",
                  items=[{"id": "ID1", "name": "u@h", "notes": OWN, "login": {"password": "pw"}}])
    b = _make_backend(monkeypatch, fake)
    assert b.unlock('master') is True
    monkeypatch.setattr(ss.subprocess, 'run', _boom_bw)
    assert b.lookup(password_spec('h', 'u')) == 'pw'     # hit
    assert b.lookup(password_spec('nope', 'x')) is None  # definitive miss (complete cache)


def test_unlock_full_load_failure_falls_back_to_search(monkeypatch):
    # If the whole-vault warm load fails, the cache is not 'complete' and lookups fall
    # back to a targeted search rather than silently missing.
    fake = FakeBw(status="locked",
                  items=[{"id": "ID1", "name": "u@h", "notes": OWN, "login": {"password": "pw"}}])
    b = _make_backend(monkeypatch, fake)
    real = fake.run
    fail = {"full": True}

    def flaky(argv, **k):
        cmd = [a for a in list(argv)[1:] if a != '--nointeraction']
        if cmd[:2] == ['list', 'items'] and '--search' not in cmd and fail["full"]:
            return _Result(1, b'', b'boom')         # whole-vault load fails
        return real(argv, **k)

    monkeypatch.setattr(ss.subprocess, 'run', flaky)
    assert b.unlock('m') is True
    assert b._cache_complete is False               # warm load failed
    assert b.lookup(password_spec('h', 'u')) == 'pw'  # falls back to targeted search
    assert 'u@h' in fake.search_terms


def test_bitwarden_lookup_cache_hit_no_spawn(monkeypatch):
    # A cache hit makes no bw spawn at all.
    b = ss.BitwardenBackend()
    b._bin = '/usr/bin/bw'
    b._items = {'u@h': {'name': 'u@h', 'id': 'ID1', 'login': {'password': 'cached'}}}
    monkeypatch.setattr(ss.subprocess, 'run', _boom_bw)
    assert b.lookup(password_spec('h', 'u')) == 'cached'


def test_bitwarden_logout_runs_bw_logout(monkeypatch):
    fake = FakeBw(status="unlocked")
    b = _make_backend(monkeypatch, fake)
    b._unlocked = True
    b._token = "TOK"
    assert b.logout() is True
    assert fake.calls == [['logout']]
    assert fake.status == "unauthenticated"
    assert b.is_unlocked() is False


def test_bitwarden_login_with_password(monkeypatch):
    fake = FakeBw(status="unauthenticated")
    b = _make_backend(monkeypatch, fake)
    ok, detail, needs_2fa = b.login_with_password("user@host", "secret")
    assert ok is True
    assert needs_2fa is False
    assert fake.status == "unlocked"
    assert '--raw' in fake.calls[0]
    assert '--response' in fake.calls[0]
    assert fake.calls[0][:3] == ['login', 'user@host', '--passwordenv']
    assert b.is_unlocked() is True
    # ANT-2026-5UBNLHML: kept in-process, handed only to a child that asks.
    assert os.environ.get("BW_SESSION") is None
    assert b.child_env() == {"BW_SESSION": "LOGIN_SESSION"}


def test_bitwarden_login_with_password_auth_challenge(monkeypatch):
    fake = FakeBw(status="unauthenticated")
    b = _make_backend(monkeypatch, fake)
    ok, _, _ = b.login_with_password(
        "user@host", "secret", auth_client_secret="challenge-secret",
    )
    assert ok is True
    assert fake.envs[0].get("BW_CLIENTSECRET") == "challenge-secret"


def test_bitwarden_login_with_password_needs_2fa(monkeypatch):
    fake = FakeBw(status="unauthenticated")
    b = _make_backend(monkeypatch, fake)
    ok, detail, needs_2fa = b.login_with_password("2fa@example.com", "secret")
    assert ok is False
    assert needs_2fa is True
    assert detail == "Login failed."
    ok, detail, needs_2fa = b.login_with_password(
        "2fa@example.com", "secret", twofa_method="1", twofa_code="123456",
    )
    assert ok is True
    assert needs_2fa is False


def test_bitwarden_login_needs_2fa_generic_login_failed():
    assert ss.BitwardenBackend._login_needs_2fa("Login failed.") is True
    assert ss.BitwardenBackend._login_needs_2fa("Login failed.", twofa_code="123456") is False
    assert ss.BitwardenBackend._login_needs_2fa("Invalid master password.") is False


def test_bitwarden_login_needs_2fa_no_provider_selected():
    # ``bw login`` (no --method) when 2FA is enabled fails with this message.
    assert ss.BitwardenBackend._login_needs_2fa("Login failed. No provider selected.") is True
    # Once a code is supplied, a repeat is a wrong-provider error, not a re-prompt.
    assert ss.BitwardenBackend._login_needs_2fa(
        "Login failed. No provider selected.", twofa_code="123456",
    ) is False


def test_bitwarden_login_needs_2fa_code_is_required():
    """The message a two-step account actually returns.

    ``bw login --response`` answers ``{"success": false, "message": "Code is
    required."}`` — it names neither "two-step" nor a provider, so the wizard
    used to treat it as an ordinary sign-in failure and send the user back to
    the email page, which re-asked for the master password instead of the
    two-step code.
    """
    assert ss.BitwardenBackend._login_needs_2fa("Code is required.") is True
    assert ss.BitwardenBackend._login_needs_2fa("Code required") is True
    # A code was already supplied: a repeat is a wrong-code error, not a re-prompt.
    assert ss.BitwardenBackend._login_needs_2fa(
        "Code is required.", twofa_code="123456",
    ) is False
    # Unrelated failures stay unrelated.
    assert ss.BitwardenBackend._login_needs_2fa(
        "Username or password is incorrect. Try again.",
    ) is False


def test_bitwarden_login_with_api_key(monkeypatch):
    fake = FakeBw(status="unauthenticated")
    b = _make_backend(monkeypatch, fake)
    ok, detail = b.login_with_api_key("user.clientId", "secret")
    assert ok is True
    assert fake.status == "locked"


def test_bitwarden_cold_lookup_uses_targeted_search(monkeypatch):
    # The askpass-subprocess case: no warm cache, an inherited BW_SESSION -> one targeted
    # `bw list items --search` (not a whole-vault load), and the hit is cached.
    fake = FakeBw(status="unlocked",
                  items=[{"id": "ID1", "name": "u@h", "notes": OWN, "login": {"password": "pw"}},
                         {"id": "ID2", "name": "other", "login": {"password": "x"}}])
    b = _make_backend(monkeypatch, fake)
    monkeypatch.setenv('BW_SESSION', 'TOK')                 # inherited session
    assert b._items is None                                 # cold
    assert b.lookup(password_spec('h', 'u')) == 'pw'
    assert fake.search_terms == ['u@h']                     # targeted, not a full list
    assert (b._items or {}).get('u@h') is not None          # hit cached
    monkeypatch.setattr(ss.subprocess, 'run', _boom_bw)
    assert b.lookup(password_spec('h', 'u')) == 'pw'        # repeat is a cache hit


def test_bitwarden_unlock_reports_progress(monkeypatch):
    # The spinner dialog's status text rides these stages.
    fake = FakeBw(status="locked")
    b = _make_backend(monkeypatch, fake)
    stages = []
    assert b.unlock('m', progress=stages.append) is True
    assert stages == ['starting', 'unlocking', 'loading']


def test_unlock_selected_forwards_progress(monkeypatch):
    fake = FakeBw(status="locked")
    b = _make_backend(monkeypatch, fake)
    mgr = ss.SecretManager()
    mgr._backends = {'bitwarden': b}
    mgr.set_selected('bitwarden')
    stages = []
    assert mgr.unlock_selected('m', progress=stages.append) is True
    assert 'unlocking' in stages


def test_bitwarden_stays_unlocked_after_unlock(monkeypatch):
    # Regression: after a successful unlock, is_unlocked() stays True (no re-prompt on
    # every connection) without spawning bw.
    fake = FakeBw(status="locked",
                  items=[{"id": "ID1", "name": "u@h", "login": {"password": "pw"}}])
    b = _make_backend(monkeypatch, fake)
    assert b.unlock('m') is True
    monkeypatch.setattr(ss.subprocess, 'run', _boom_bw)  # is_unlocked must not spawn bw
    assert b.is_unlocked() is True

    mgr = SecretManager()
    mgr._backends = {'bitwarden': b}
    mgr.set_selected('bitwarden')
    assert mgr.selected_needs_unlock() is False   # -> no re-prompt on the next connect


def test_bitwarden_idle_timeout(monkeypatch):
    # With a non-zero idle timeout the session is dropped after the window, so the next
    # is_unlocked() is False (the connect will re-prompt).
    monkeypatch.setenv('SSHPILOT_SECRET_SESSION_TIMEOUT', '60')
    clock = {'t': 1000.0}
    monkeypatch.setattr(ss.time, 'monotonic', lambda: clock['t'])
    fake = FakeBw(status='locked')
    b = _make_backend(monkeypatch, fake)
    assert b.unlock('m') is True
    assert b.is_unlocked() is True            # within the window
    clock['t'] += 61                          # idle past 60s
    assert b.is_unlocked() is False           # expired -> re-locked
    assert b._token is None
    assert os.environ.get('BW_SESSION') is None


def _warm_bw_session(monkeypatch, timeout):
    monkeypatch.setenv('SSHPILOT_SECRET_SESSION_TIMEOUT', timeout)
    clock = {'t': 1000.0}
    monkeypatch.setattr(ss.time, 'monotonic', lambda: clock['t'])
    b = ss.BitwardenBackend()
    b._bin = '/usr/bin/bw'
    b._token = 'TOK'
    b._unlocked = True
    b._items = {'u@h': {'name': 'u@h', 'id': 'ID1', 'login': {'password': 'cached'}}}
    b._cache_complete = True
    b._touch_deadline()
    monkeypatch.setattr(ss.subprocess, 'run', _boom_bw)
    return b, clock


def test_bitwarden_cache_reads_honour_idle_timeout(monkeypatch):
    # Reads served from the warm item cache must not outlive the session: once the
    # idle window passes, lookup/iter_credentials return nothing and drop the cache.
    b, clock = _warm_bw_session(monkeypatch, '60')
    assert b.lookup(password_spec('h', 'u')) == 'cached'
    assert len(b.iter_credentials()) == 1
    clock['t'] += 61
    assert b.lookup(password_spec('h', 'u')) is None
    assert b._items is None and b._token is None
    assert b.iter_credentials() == []


def test_bitwarden_cache_hit_extends_idle_window(monkeypatch):
    b, clock = _warm_bw_session(monkeypatch, '60')
    clock['t'] += 50
    assert b.lookup(password_spec('h', 'u')) == 'cached'   # activity slides the window
    clock['t'] += 50
    assert b.lookup(password_spec('h', 'u')) == 'cached'


def test_bitwarden_no_idle_timeout_by_default(monkeypatch):
    monkeypatch.setenv('SSHPILOT_SECRET_SESSION_TIMEOUT', '0')   # default = keep unlocked
    clock = {'t': 1000.0}
    monkeypatch.setattr(ss.time, 'monotonic', lambda: clock['t'])
    fake = FakeBw(status='locked')
    b = _make_backend(monkeypatch, fake)
    assert b.unlock('m') is True
    clock['t'] += 10_000_000                   # far future
    assert b.is_unlocked() is True             # never expires


def test_bitwarden_is_unlocked_locked_no_spawn(monkeypatch):
    # When locked (no token, no inherited BW_SESSION), is_unlocked() is False and spawns
    # no bw.
    monkeypatch.delenv('BW_SESSION', raising=False)
    b = ss.BitwardenBackend()
    b._bin = '/usr/bin/bw'
    monkeypatch.setattr(ss.subprocess, 'run', _boom_bw)
    assert b.is_unlocked() is False


def test_bitwarden_store_creates_enriched_item(monkeypatch):
    fake = FakeBw(status="locked")   # empty vault
    b = _make_backend(monkeypatch, fake)
    assert b.unlock('m') is True
    assert b.store(password_spec('h', 'u'), 'secret') is True
    assert ['create', 'item'] in [c[:2] for c in fake.calls]
    created = [i for i in fake.items if i.get("name") == "u@h"]
    assert len(created) == 1
    item = created[0]
    assert item['login']['password'] == 'secret'
    assert item['login']['username'] == 'u'                        # enriched
    assert item['login']['uris'] == [{'match': None, 'uri': 'ssh://h'}]
    assert item['notes'] == 'Saved by SSH Pilot'


def test_bitwarden_store_updates_cache(monkeypatch):
    fake = FakeBw(status="locked")
    b = _make_backend(monkeypatch, fake)
    assert b.unlock('m') is True
    assert b.store(password_spec('h', 'u'), 'secret') is True
    monkeypatch.setattr(ss.subprocess, 'run', _boom_bw)
    assert b.lookup(password_spec('h', 'u')) == 'secret'   # served from updated cache, no spawn


def test_bitwarden_store_edits_existing(monkeypatch):
    fake = FakeBw(status="locked",
                  items=[{"id": "ID1", "name": "u@h", "notes": OWN, "login": {"password": "old"}}])
    b = _make_backend(monkeypatch, fake)
    assert b.unlock('m') is True
    assert b.store(password_spec('h', 'u'), 'new') is True
    assert ['edit', 'item'] in [c[:2] for c in fake.calls]
    assert fake.items[0]["login"]["password"] == "new"


def test_bitwarden_delete(monkeypatch):
    fake = FakeBw(status="locked",
                  items=[{"id": "ID1", "name": "u@h", "notes": OWN, "login": {"password": "pw"}}])
    b = _make_backend(monkeypatch, fake)
    assert b.unlock('m') is True
    assert b.delete(password_spec('h', 'u')) is True
    assert ['delete', 'item'] in [c[:2] for c in fake.calls]
    assert fake.items == []
    monkeypatch.setattr(ss.subprocess, 'run', _boom_bw)
    assert b.lookup(password_spec('h', 'u')) is None       # cache dropped, no spawn


def test_bitwarden_lock_clears_session(monkeypatch):
    # lock() drops the in-process session + cache and the BW_SESSION env, instantly,
    # without spawning `bw lock`.
    fake = FakeBw(status="locked")
    b = _make_backend(monkeypatch, fake)
    assert b.unlock('m') is True
    assert os.environ.get('BW_SESSION') is None
    assert b.child_env() == {'BW_SESSION': 'SESSION'}
    monkeypatch.setattr(ss.subprocess, 'run', _boom_bw)  # lock must not spawn bw
    b.lock()
    assert b._items is None
    assert b._token is None
    assert b._unlocked is False
    assert b._cache_complete is False
    assert b.child_env() == {}


def test_bitwarden_needs_login(monkeypatch):
    # `bw login --check` exit 1 surfaces as needs_login() so the UI can tell the user
    # to run `bw login` instead of failing silently.
    fake = FakeBw(status="unauthenticated")
    b = _make_backend(monkeypatch, fake)
    assert b.needs_login() is True

    mgr = SecretManager()
    mgr._backends = {'bitwarden': b}
    mgr.set_selected('bitwarden')
    assert mgr.selected_needs_login() is True


def test_bitwarden_needs_login_is_cached_between_connections(monkeypatch):
    # The connect gate asks on every connection attempt. A signed-out result is stable,
    # so only the first attempt should pay for the slow `bw` Node process startup.
    fake = FakeBw(status="unauthenticated")
    b = _make_backend(monkeypatch, fake)

    assert b.needs_login() is True
    assert b.needs_login() is True
    assert b.needs_login() is True
    assert fake.calls == [['login', '--check']]


def test_bitwarden_cached_needs_login_never_spawns_bw(monkeypatch):
    # The daemon's backend registry describes every backend while holding the
    # secrets service lock, so it must be able to read known account state
    # without paying for (and blocking every other secrets query behind) a cold
    # `bw login --check` Node start-up.
    fake = FakeBw(status="unauthenticated")
    b = _make_backend(monkeypatch, fake)

    assert b.cached_needs_login() is None           # never probed -> unknown
    assert fake.calls == []

    assert b.needs_login() is True
    assert b.cached_needs_login() is True
    assert fake.calls == [['login', '--check']]

    # A different CLI profile invalidates the cache the same way needs_login() does.
    monkeypatch.setenv("BITWARDENCLI_APPDATA_DIR", "/profiles/work")
    assert b.cached_needs_login() is None
    assert fake.calls == [['login', '--check']]


def test_bitwarden_needs_login_force_refresh_detects_external_login(monkeypatch):
    # Preferences can explicitly refresh after the account changes outside sshPilot.
    fake = FakeBw(status="unauthenticated")
    b = _make_backend(monkeypatch, fake)
    assert b.needs_login() is True

    fake.status = "locked"
    assert b.needs_login() is True                  # cached connection hot path
    assert b.needs_login(force_refresh=True) is False
    assert b.needs_login() is False                 # refreshed state is now cached
    assert fake.calls == [['login', '--check'], ['login', '--check']]


def test_bitwarden_needs_login_cache_is_scoped_to_profile(monkeypatch):
    fake = FakeBw(status="unauthenticated")
    b = _make_backend(monkeypatch, fake)
    monkeypatch.setenv("BITWARDENCLI_APPDATA_DIR", "/profiles/personal")
    assert b.needs_login() is True

    fake.status = "locked"
    monkeypatch.setenv("BITWARDENCLI_APPDATA_DIR", "/profiles/work")
    assert b.needs_login() is False
    assert fake.calls == [['login', '--check'], ['login', '--check']]


def test_bitwarden_login_and_logout_update_cached_account_state(monkeypatch):
    fake = FakeBw(status="unauthenticated")
    b = _make_backend(monkeypatch, fake)
    assert b.needs_login() is True

    assert b.login_with_api_key("client", "secret") == (True, "")
    monkeypatch.setattr(ss.subprocess, 'run', _boom_bw)
    assert b.needs_login() is False                 # no post-login status spawn

    monkeypatch.setattr(ss.subprocess, 'run', fake.run)
    assert b.logout() is True
    monkeypatch.setattr(ss.subprocess, 'run', _boom_bw)
    assert b.needs_login() is True                  # no post-logout status spawn


def test_one_session_backend_no_vaultwarden(monkeypatch):
    # Bitwarden + Vaultwarden were merged into one `bw` backend; there is no separate
    # 'vaultwarden' backend, and availability is bin-only (no server URL gate).
    assert not hasattr(ss, 'VaultwardenBackend')
    mgr = ss.SecretManager()
    assert 'vaultwarden' not in mgr.registered_backends()
    assert 'bitwarden' in mgr.registered_backends()
    b = ss.BitwardenBackend()
    b._bin = '/usr/bin/bw'
    assert b.is_available() is True            # no server URL required
    assert b.describe() == 'bitwarden'


def test_bitwarden_profile_env_passed_to_bw(monkeypatch):
    # Selecting an account profile sets BITWARDENCLI_APPDATA_DIR in the environment, which
    # every `bw` spawn (and the inherited askpass subprocess) must carry.
    monkeypatch.setenv('BITWARDENCLI_APPDATA_DIR', '/home/u/.config/Bitwarden CLI Work')
    fake = FakeBw(status='locked',
                  items=[{"id": "ID1", "name": "u@h", "login": {"password": "pw"}}])
    b = _make_backend(monkeypatch, fake)
    assert b.unlock('m') is True
    assert fake.envs, "no bw spawn captured"
    assert all(e.get('BITWARDENCLI_APPDATA_DIR') == '/home/u/.config/Bitwarden CLI Work'
               for e in fake.envs)


def test_bitwarden_no_profile_env_when_unset(monkeypatch):
    monkeypatch.delenv('BITWARDENCLI_APPDATA_DIR', raising=False)
    fake = FakeBw(status='locked')
    b = _make_backend(monkeypatch, fake)
    assert b.unlock('m') is True
    assert all('BITWARDENCLI_APPDATA_DIR' not in e for e in fake.envs)


# --- sshPilot folder organization -------------------------------------------

def test_bitwarden_creates_and_files_new_item_in_sshpilot_folder(monkeypatch):
    fake = FakeBw(status="unlocked", items=[], folders=[])
    b = _make_backend(monkeypatch, fake)
    monkeypatch.setenv('BW_SESSION', 'TOK')
    assert b.store(password_spec('h', 'u'), 'pw') is True
    # A sshPilot folder was created and the new login item filed under it.
    assert [f['name'] for f in fake.folders] == ['sshPilot']
    fid = fake.folders[0]['id']
    created = next(i for i in fake.items if i.get('name') == 'u@h')
    assert created.get('folderId') == fid
    # Folder id is cached — a second store does NOT create another folder.
    assert b.store(ss.sudo_password_spec('h', 'u'), 'pw2') is True
    assert sum(1 for c in fake.calls if c[:2] == ['create', 'folder']) == 1


def test_bitwarden_reuses_existing_sshpilot_folder(monkeypatch):
    fake = FakeBw(status="unlocked", items=[], folders=[{"id": "F1", "name": "sshPilot"}])
    b = _make_backend(monkeypatch, fake)
    monkeypatch.setenv('BW_SESSION', 'TOK')
    assert b.store(password_spec('h', 'u'), 'pw') is True
    assert sum(1 for c in fake.calls if c[:2] == ['create', 'folder']) == 0   # reused
    created = next(i for i in fake.items if i.get('name') == 'u@h')
    assert created.get('folderId') == 'F1'


def test_bitwarden_existing_item_keeps_its_folder(monkeypatch):
    fake = FakeBw(status="unlocked",
                  items=[{"id": "ID1", "name": "u@h",
                          "login": {"password": "old"}, "folderId": "OTHER"}],
                  folders=[{"id": "F1", "name": "sshPilot"}])
    b = _make_backend(monkeypatch, fake)
    monkeypatch.setenv('BW_SESSION', 'TOK')
    assert b.store(password_spec('h', 'u'), 'newpw') is True   # updates existing (edit path)
    updated = next(i for i in fake.items if i.get('id') == 'ID1')
    assert updated.get('folderId') == 'OTHER'                  # not moved into sshPilot


def test_bitwarden_secure_note_filed_in_sshpilot_folder(monkeypatch):
    fake = FakeBw(status="unlocked", items=[], folders=[])
    b = _make_backend(monkeypatch, fake)
    monkeypatch.setenv('BW_SESSION', 'TOK')
    item_id = b.create_or_update_secure_note("sshPilot Backup X", "SSHPILOT-BACKUP-v1\n...")
    assert item_id
    note = next(i for i in fake.items if i.get('id') == item_id)
    assert note.get('folderId') == fake.folders[0]['id']
    assert note.get('type') == 2


class StaleFolderBw(FakeBw):
    """A ``bw`` whose local copy still lists a folder the server has deleted (#1494)."""

    def __init__(self, **kwargs):
        super().__init__(status="unlocked",
                         folders=[{"id": "GONE", "name": "sshPilot"}], **kwargs)

    def run(self, argv, **kwargs):
        cmd, _env = self._bw_command(argv)
        if cmd[:1] == ['sync']:
            self.folders = [f for f in self.folders if f["id"] != "GONE"]
        if cmd[:2] in (['create', 'item'], ['edit', 'item']):
            item = json.loads(base64.b64decode(kwargs["input"]).decode())
            if item.get("folderId") == "GONE":
                self.calls.append(cmd)
                return _Result(1, b'', b'Invalid folder')
        return super().run(argv, **kwargs)

    def count(self, *cmd):
        return sum(1 for c in self.calls if c[:len(cmd)] == list(cmd))


def test_bitwarden_note_is_refiled_when_its_folder_was_deleted(monkeypatch):
    fake = StaleFolderBw()
    b = _make_backend(monkeypatch, fake)
    monkeypatch.setenv('BW_SESSION', 'TOK')
    item_id = b.create_or_update_secure_note("sshPilot Backup X", "SSHPILOT-BACKUP-v1\n...")
    assert item_id
    note = next(i for i in fake.items if i["id"] == item_id)
    assert [f["id"] for f in fake.folders] == [note["folderId"]]


def test_bitwarden_logins_in_a_deleted_folder_are_refiled_with_one_sync(monkeypatch):
    items = [{"id": f"ID{n}", "name": f"u@h{n}", "notes": OWN, "folderId": "GONE",
              "login": {"password": "old"}} for n in range(3)]
    fake = StaleFolderBw(items=items)
    b = _make_backend(monkeypatch, fake)
    monkeypatch.setenv('BW_SESSION', 'TOK')
    for n in range(3):
        assert b.store(password_spec(f'h{n}', 'u'), 'new') is True
    assert {i["login"]["password"] for i in fake.items} == {'new'}
    assert {i["folderId"] for i in fake.items} == {fake.folders[0]["id"]}
    # Only the first one had to find out.
    assert fake.count('sync') == 1
    assert fake.count('edit', 'item') == 4


def test_bitwarden_refused_note_is_not_retried_and_says_why(monkeypatch, caplog):
    fake = FakeBw(status="unlocked", folders=[{"id": "F1", "name": "sshPilot"}])
    real_run = fake.run
    creates = []

    def run(argv, **kwargs):
        if 'create' in argv and 'item' in argv:
            creates.append(argv)
            return _Result(1, b'', b'Server on fire')
        return real_run(argv, **kwargs)

    b = _make_backend(monkeypatch, fake)
    monkeypatch.setattr(ss.subprocess, 'run', run)
    monkeypatch.setenv('BW_SESSION', 'TOK')

    from sshpilot.backup_backends import BackupError, BitwardenBackupBackend
    with pytest.raises(BackupError) as raised:
        BitwardenBackupBackend(b, item_name="sshPilot Backup X").export({"version": 1})
    assert raised.value.transfer_message.diagnostic == 'Server on fire'
    assert 'Server on fire' in caplog.text
    assert len(creates) == 1


def _store_while_bw_waits(monkeypatch, during):
    """Run ``during(backend)`` while a store of u@h waits on ``bw create item``."""
    fake = FakeBw(status="locked", folders=[{"id": "F1", "name": "sshPilot"}],
                  items=[{"id": "ID1", "name": "u@other", "notes": OWN,
                          "login": {"password": "pw"}}])
    b = _make_backend(monkeypatch, fake)
    monkeypatch.setattr(b, '_start_background_sync', lambda _token: None)
    assert b.unlock('m') is True
    real_run = fake.run
    started, release = threading.Event(), threading.Event()

    def run(argv, **kwargs):
        if 'create' in argv and 'item' in argv:
            started.set()
            assert release.wait(120)  # outlasts the wait for the reader below
        return real_run(argv, **kwargs)

    monkeypatch.setattr(ss.subprocess, 'run', run)
    writer = threading.Thread(target=b.store, args=(password_spec('h', 'u'), 'new'), daemon=True)
    writer.start()
    assert started.wait(30)
    done = threading.Event()
    reader = threading.Thread(target=lambda: (during(b), done.set()), daemon=True)
    reader.start()
    try:
        assert done.wait(60), "blocked behind the bw write"
    finally:
        release.set()
        writer.join(30)
    return b


def test_bitwarden_lookup_does_not_wait_for_a_write(monkeypatch):
    seen = []
    _store_while_bw_waits(
        monkeypatch, lambda b: seen.append(b.lookup(password_spec('other', 'u'))))
    assert seen == ['pw']


def test_bitwarden_lock_during_a_write_leaves_nothing_cached(monkeypatch):
    b = _store_while_bw_waits(monkeypatch, lambda b: b.lock())
    assert not b._items


def _lock_during_search(monkeypatch, call):
    """Run ``call(backend)`` on a cold cache and lock the vault while its search runs."""
    fake = FakeBw(status="unlocked", folders=[{"id": "F1", "name": "sshPilot"}],
                  items=[{"id": "ID1", "name": "u@h", "notes": OWN,
                          "login": {"password": "old"}}])
    b = _make_backend(monkeypatch, fake)
    with b._lock:
        b._store_session_token('SESSION')
    searching, resume = threading.Event(), threading.Event()

    def run(argv, **kwargs):
        result = fake.run(argv, **kwargs)
        if '--search' in argv:
            searching.set()
            assert resume.wait(60)
        return result

    monkeypatch.setattr(ss.subprocess, 'run', run)
    results = []
    worker = threading.Thread(target=lambda: results.append(call(b)), daemon=True)
    worker.start()
    assert searching.wait(60)
    b.lock()
    resume.set()
    worker.join(60)
    assert not worker.is_alive()
    assert b.lookup(password_spec('h', 'u')) is None
    assert not b._items
    return results[0], fake


def test_bitwarden_late_search_does_not_undo_a_lock(monkeypatch):
    found, _fake = _lock_during_search(
        monkeypatch, lambda b: b.lookup(password_spec('h', 'u')))
    assert found is None


@pytest.mark.parametrize("write", [
    lambda b: b.store(password_spec('h', 'u'), 'new'),
    lambda b: b.store(password_spec('unsaved', 'u'), 'new'),
    lambda b: b.delete(password_spec('h', 'u')),
], ids=["edit", "create", "delete"])
def test_bitwarden_lock_abandons_a_pending_write(monkeypatch, write):
    saved, fake = _lock_during_search(monkeypatch, write)
    assert saved is False
    assert [(i["id"], i["login"]["password"]) for i in fake.items] == [("ID1", "old")]


def _lock_when(monkeypatch, b, fake, *command):
    """Lock the vault as ``bw <command>`` answers."""
    def run(argv, **kwargs):
        result = fake.run(argv, **kwargs)
        if fake.calls[-1][:len(command)] == list(command):
            b.lock()
        return result

    monkeypatch.setattr(ss.subprocess, 'run', run)
    with b._lock:
        b._store_session_token('SESSION')


def test_bitwarden_lock_during_folder_listing_creates_no_folder(monkeypatch):
    fake = FakeBw(status="unlocked", folders=[])
    b = _make_backend(monkeypatch, fake)
    _lock_when(monkeypatch, b, fake, 'list', 'folders')
    assert b.store(password_spec('h', 'u'), 'pw') is False
    assert ['list', 'folders'] in fake.calls
    assert not [c for c in fake.calls if c[0] == 'create']
    assert b._folder_id is None


def test_bitwarden_lock_before_the_upload_leaves_no_partial_backup(monkeypatch, tmp_path):
    fake = FakeBw(status="unlocked", folders=[{"id": "F1", "name": "sshPilot"}])
    b = _attachment_backend(monkeypatch, tmp_path, fake)
    monkeypatch.delenv('BW_SESSION')
    _lock_when(monkeypatch, b, fake, 'create', 'item')
    assert b.store_secure_note_attachment("sshPilot Backup X", "p", "one.txt", b"one") is None
    assert fake.attachment_data == {}
    assert fake.items == []


def _attachment_backend(monkeypatch, tmp_path, fake):
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'data'))
    b = _make_backend(monkeypatch, fake)
    monkeypatch.setenv('BW_SESSION', 'TOK')
    return b


def _temp_root(tmp_path):
    return tmp_path / 'data' / 'sshpilot' / 'bw-tmp'


def test_bitwarden_secure_note_attachment_roundtrip(monkeypatch, tmp_path):
    fake = FakeBw(status="unlocked", items=[], folders=[])
    b = _attachment_backend(monkeypatch, tmp_path, fake)
    item_id = b.store_secure_note_attachment("sshPilot Backup X", "pointer",
                                             "backup.txt", b"payload")
    note = next(i for i in fake.items if i.get('id') == item_id)
    assert note["notes"] == "pointer"
    assert [a["fileName"] for a in note["attachments"]] == ["backup.txt"]
    assert b.read_secure_note_attachment(item_id, "backup.txt") == b"payload"
    # The plaintext payload never outlives the bw call.
    assert os.listdir(_temp_root(tmp_path)) == []


def test_bitwarden_attachment_without_premium_removes_the_new_note(monkeypatch, tmp_path):
    fake = FakeBw(status="unlocked", items=[], folders=[], premium=False)
    b = _attachment_backend(monkeypatch, tmp_path, fake)
    with pytest.raises(ss.BitwardenPremiumRequired):
        b.store_secure_note_attachment("sshPilot Backup X", "pointer", "backup.txt", b"x")
    assert [i for i in fake.items if i.get("type") == 2] == []
    assert any(c[:2] == ['delete', 'item'] and '--permanent' in c for c in fake.calls)
    assert os.listdir(_temp_root(tmp_path)) == []


def test_bitwarden_attachment_without_premium_keeps_an_existing_note(monkeypatch, tmp_path):
    fake = FakeBw(status="unlocked", premium=False, folders=[],
                  items=[{"id": "N1", "type": 2, "name": "sshPilot Backup X",
                          "notes": "old backup"}])
    b = _attachment_backend(monkeypatch, tmp_path, fake)
    with pytest.raises(ss.BitwardenPremiumRequired):
        b.store_secure_note_attachment("sshPilot Backup X", "pointer", "backup.txt", b"x")
    assert fake.items == [{"id": "N1", "type": 2, "name": "sshPilot Backup X",
                           "notes": "old backup"}]


def test_bitwarden_attachment_upload_failure_removes_the_new_note(monkeypatch, tmp_path):
    fake = FakeBw(status="unlocked", items=[], folders=[])
    real_run = fake.run

    def run(argv, **kwargs):
        if 'attachment' in argv:
            return _Result(1, b'', b'Not enough storage available.')
        return real_run(argv, **kwargs)

    fake.run = run
    b = _attachment_backend(monkeypatch, tmp_path, fake)
    monkeypatch.setattr(ss.subprocess, 'run', run)
    assert b.store_secure_note_attachment("sshPilot Backup X", "p", "backup.txt", b"x") is None
    assert [i for i in fake.items if i.get("type") == 2] == []


def test_bitwarden_attachment_replaces_the_previous_upload(monkeypatch, tmp_path):
    fake = FakeBw(status="unlocked", items=[], folders=[])
    b = _attachment_backend(monkeypatch, tmp_path, fake)
    item_id = b.store_secure_note_attachment("sshPilot Backup X", "p1", "one.txt", b"one")
    assert b.store_secure_note_attachment("sshPilot Backup X", "p2", "two.txt", b"two") == item_id
    note = next(i for i in fake.items if i.get('id') == item_id)
    assert note["notes"] == "p2"
    assert [a["fileName"] for a in note["attachments"]] == ["two.txt"]
    assert b.read_secure_note_attachment(item_id, "two.txt") == b"two"


def test_bitwarden_failed_attachment_cleanup_leaves_the_new_backup_readable(monkeypatch, tmp_path):
    fake = FakeBw(status="unlocked", items=[], folders=[])
    b = _attachment_backend(monkeypatch, tmp_path, fake)
    item_id = b.store_secure_note_attachment("sshPilot Backup X", "p1", "one.txt", b"one")
    fake.fail_attachment_delete = True
    assert b.store_secure_note_attachment("sshPilot Backup X", "p2", "two.txt", b"two") == item_id
    assert b.read_secure_note_attachment(item_id, "two.txt") == b"two"


def test_bitwarden_inline_note_drops_an_earlier_attachment(monkeypatch, tmp_path):
    fake = FakeBw(status="unlocked", items=[], folders=[])
    b = _attachment_backend(monkeypatch, tmp_path, fake)
    item_id = b.store_secure_note_attachment("sshPilot Backup X", "p", "one.txt", b"one")
    assert b.create_or_update_secure_note("sshPilot Backup X", "small") == item_id
    note = next(i for i in fake.items if i.get('id') == item_id)
    assert note["notes"] == "small"
    assert note["attachments"] == []
    assert fake.attachment_data == {}


def test_bitwarden_read_attachment_without_premium_raises(monkeypatch, tmp_path):
    fake = FakeBw(status="unlocked", items=[], folders=[])
    b = _attachment_backend(monkeypatch, tmp_path, fake)
    item_id = b.store_secure_note_attachment("sshPilot Backup X", "p", "one.txt", b"one")
    fake.premium = False
    with pytest.raises(ss.BitwardenPremiumRequired):
        b.read_secure_note_attachment(item_id, "one.txt")


def test_bitwarden_read_attachment_failure_returns_none(monkeypatch, tmp_path):
    fake = FakeBw(status="unlocked", items=[], folders=[])
    b = _attachment_backend(monkeypatch, tmp_path, fake)
    item_id = b.store_secure_note_attachment("sshPilot Backup X", "p", "one.txt", b"one")
    assert b.read_secure_note_attachment(item_id, "gone.txt") is None


def test_bitwarden_attachment_upload_sweeps_a_crashed_export_only(monkeypatch, tmp_path):
    fake = FakeBw(status="unlocked", items=[], folders=[])
    b = _attachment_backend(monkeypatch, tmp_path, fake)
    root = _temp_root(tmp_path)
    (root / 'crashed').mkdir(parents=True)
    (root / 'crashed' / 'backup.txt').write_text('secret')
    (root / 'in-use').mkdir()
    old = time.time() - b._STALE_TEMPDIR_SECONDS - 60
    os.utime(root / 'crashed', (old, old))
    b.store_secure_note_attachment("sshPilot Backup X", "p", "one.txt", b"one")
    assert os.listdir(root) == ['in-use']


def test_bitwarden_ignores_items_it_did_not_create(monkeypatch):
    # ANT-2026-T5W93UE6: items are matched by name, so an unrelated vault item
    # named like a connection (a mailbox login) or one an organization shares
    # must never be read, edited or deleted for that connection.
    fake = FakeBw(status="unlocked", folders=[{"id": "F", "name": "sshPilot"}], items=[
        {"id": "MAIL", "name": "alice@mail.example", "login": {"password": "mailbox"}},
        {"id": "ORG", "name": "bob@h", "organizationId": "O", "folderId": "F",
         "notes": OWN, "login": {"password": "org"}},
        {"id": "MINE", "name": "carol@h", "folderId": "F", "login": {"password": "mine"}},
    ])
    b = _make_backend(monkeypatch, fake)
    monkeypatch.setenv('BW_SESSION', 'TOK')
    assert b.lookup(password_spec('mail.example', 'alice')) is None
    assert b.lookup(password_spec('h', 'bob')) is None
    assert b.lookup(password_spec('h', 'carol')) == 'mine'
    assert b.delete(password_spec('mail.example', 'alice')) is False
    assert any(i["id"] == "MAIL" for i in fake.items)
    assert b.store(password_spec('mail.example', 'alice'), 'new') is True
    mail = next(i for i in fake.items if i["id"] == "MAIL")
    assert mail["login"]["password"] == "mailbox"


def test_rbw_pinentry_never_answers_a_two_step_prompt_with_the_password(tmp_path):
    # ANT-2026-PCFRWYUJ: rbw asks the second factor through the same helper,
    # which answered it with the master password, sent to the server.
    import subprocess
    import sys

    helper = tmp_path / "pinentry"
    helper.write_text(ss._RBW_PINENTRY_HELPER.format(fallback=repr("/bin/false")))
    pin = tmp_path / "pin"
    pin.write_bytes(b"master-pw")
    session = (
        "SETPROMPT Master Password\nGETPIN\n"
        "SETPROMPT Authenticator App\nGETPIN\n"
        "BYE\n"
    )
    out = subprocess.run(
        [sys.executable, str(helper)], input=session.encode(), capture_output=True,
        env={"PINENTRY_USER_DATA": str(pin), "PATH": "/usr/bin:/bin"},
    ).stdout
    assert out.count(b"D master-pw") == 1
    assert b"ERR 83886179" in out


def test_only_a_store_that_could_ask_the_user_reports_so(monkeypatch):
    """Background work skips saved secrets when reading one could prompt."""
    from types import SimpleNamespace

    mgr = ss.SecretManager()
    mgr.register_backend("pass", ss.PassBackend())
    mgr.register_backend("libsecret", ss.LibSecretBackend())
    monkeypatch.setattr(ss.PassBackend, "is_available", lambda self: True)
    monkeypatch.setattr(ss.LibSecretBackend, "is_available", lambda self: True)
    locked = [False]
    monkeypatch.setattr(ss, "_get_secret", lambda: SimpleNamespace(
        COLLECTION_DEFAULT="default",
        ServiceFlags=SimpleNamespace(NONE=0),
        CollectionFlags=SimpleNamespace(NONE=0),
        Service=SimpleNamespace(get_sync=lambda *_a: object()),
        Collection=SimpleNamespace(
            for_alias_sync=lambda *_a: SimpleNamespace(get_locked=lambda: locked[0])
        ),
    ))

    mgr.set_selected("pass")
    assert mgr.lookup_may_prompt() is True
    mgr.set_selected("libsecret")
    assert mgr.lookup_may_prompt() is False
    locked[0] = True
    assert mgr.lookup_may_prompt() is True
