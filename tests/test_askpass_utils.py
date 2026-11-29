import os

import pytest


class DummySecretModule:
    class SchemaAttributeType:
        STRING = object()

    class SchemaFlags:
        NONE = 0

    class ServiceFlags:
        NONE = 0

    class Service:
        @staticmethod
        def get_sync(_flags):
            return object()

    COLLECTION_DEFAULT = object()

    class Schema:
        @staticmethod
        def new(*_args, **_kwargs):
            return object()

    store = {}

    @classmethod
    def password_store_sync(cls, _schema, attributes, _collection, _label, secret, _cancellable):
        cls.store[attributes["key_path"]] = secret

    @classmethod
    def password_lookup_sync(cls, _schema, attributes, _cancellable):
        return cls.store.get(attributes["key_path"])

    @classmethod
    def password_clear_sync(cls, _schema, attributes, _cancellable):
        return 1 if cls.store.pop(attributes["key_path"], None) is not None else 0


@pytest.fixture(autouse=True)
def _reset_dummy_store():
    DummySecretModule.store = {}
    yield
    DummySecretModule.store = {}


def test_lookup_passphrase_handles_home_relative_alias(monkeypatch, tmp_path):
    from sshpilot import askpass_utils, secret_storage

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("SSHPILOT_SECRET_BACKEND", raising=False)

    # Storage now lives in secret_storage; patch the backend layer there and
    # rebuild the manager singleton against the dummy libsecret.
    monkeypatch.setattr(secret_storage, "Secret", DummySecretModule, raising=False)
    monkeypatch.setattr(secret_storage, "keyring", None, raising=False)
    monkeypatch.setattr(secret_storage, "is_macos", lambda: False, raising=False)
    monkeypatch.setattr(secret_storage, "_SCHEMA", None, raising=False)
    monkeypatch.setattr(secret_storage, "_MANAGER", None, raising=False)

    key_path = "~/.ssh/example_key"
    absolute_path = os.path.realpath(os.path.expanduser(key_path))

    assert askpass_utils.store_passphrase(key_path, "super-secret")
    # Stored under the home-relative title so it stays portable across machines.
    assert DummySecretModule.store == {"~/.ssh/example_key": "super-secret"}

    # Resolvable by the absolute path, the ~ alias, or the raw input on this machine.
    assert askpass_utils.lookup_passphrase(absolute_path) == "super-secret"
    assert askpass_utils.lookup_passphrase(key_path) == "super-secret"


def test_resolve_passphrase_for_ipc_rbw_cache_only(monkeypatch):
    """The IPC server resolver answers rbw only from the warm value cache; a cold miss
    returns '' (client falls back locally) instead of blocking on a slow `rbw get`."""
    from sshpilot import askpass_utils, secret_storage

    class FakeRbw:
        def __init__(self):
            self._cache = {}
        def peek(self, name):
            return self._cache.get(name)

    class FakeManager:
        def __init__(self, rbw):
            self._rbw = rbw
        def get_backend(self, name):
            return self._rbw if name == "rbw" else None
        def lookup(self, spec):          # used by the background warm thread
            return None

    rbw = FakeRbw()
    monkeypatch.setenv("SSHPILOT_SECRET_BACKEND", "rbw")
    monkeypatch.setattr(secret_storage, "get_secret_manager", lambda: FakeManager(rbw))
    monkeypatch.setattr(askpass_utils, "get_askpass_log_path", lambda: "/dev/null", raising=False)

    # Cold cache -> "" (fast miss, no blocking); warm cache -> the value.
    assert askpass_utils.resolve_passphrase_for_ipc("~/.ssh/k") == ""
    from sshpilot.secret_storage import passphrase_spec
    rbw._cache[passphrase_spec("~/.ssh/k").keyring_account] = "warmpass"
    assert askpass_utils.resolve_passphrase_for_ipc("~/.ssh/k") == "warmpass"


def _use_dummy_libsecret(monkeypatch):
    from sshpilot import secret_storage
    monkeypatch.setattr(secret_storage, "Secret", DummySecretModule, raising=False)
    monkeypatch.setattr(secret_storage, "keyring", None, raising=False)
    monkeypatch.setattr(secret_storage, "is_macos", lambda: False, raising=False)
    monkeypatch.setattr(secret_storage, "_SCHEMA", None, raising=False)
    monkeypatch.delenv("SSHPILOT_SECRET_BACKEND", raising=False)


def _set_home(monkeypatch, home):
    from sshpilot import secret_storage
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(secret_storage, "_MANAGER", None, raising=False)   # rebuild singleton


def test_passphrase_autofills_across_different_home(monkeypatch, tmp_path):
    """A passphrase stored on one machine (home A) autofills on another (home B) — the
    portable-vault case (KDBX/pass moved between machines with different $HOME/username)."""
    from sshpilot import askpass_utils
    _use_dummy_libsecret(monkeypatch)

    alice = tmp_path / "alice"; alice.mkdir()
    bob = tmp_path / "bob"; bob.mkdir()

    _set_home(monkeypatch, alice)
    assert askpass_utils.store_passphrase("~/.ssh/id_ed25519", "pw")
    assert DummySecretModule.store == {"~/.ssh/id_ed25519": "pw"}   # home-relative title

    # Same vault, different machine: the key lives at bob's absolute path now.
    _set_home(monkeypatch, bob)
    assert askpass_utils.lookup_passphrase(str(bob / ".ssh" / "id_ed25519")) == "pw"
    assert askpass_utils.lookup_passphrase("~/.ssh/id_ed25519") == "pw"


def test_passphrase_legacy_absolute_entry_still_resolves(monkeypatch, tmp_path):
    """Entries saved by an older version under an absolute title keep resolving (the lookup
    still tries the absolute candidate)."""
    from sshpilot import askpass_utils
    _use_dummy_libsecret(monkeypatch)
    _set_home(monkeypatch, tmp_path)

    legacy_abs = os.path.realpath(os.path.join(str(tmp_path), ".ssh", "old_key"))
    DummySecretModule.store = {legacy_abs: "legacy-pw"}

    assert askpass_utils.lookup_passphrase("~/.ssh/old_key") == "legacy-pw"
    assert askpass_utils.lookup_passphrase(legacy_abs) == "legacy-pw"


def test_clear_passphrase_removes_legacy_alias(monkeypatch, tmp_path):
    from sshpilot import askpass_utils, secret_storage

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("SSHPILOT_SECRET_BACKEND", raising=False)

    monkeypatch.setattr(secret_storage, "Secret", DummySecretModule, raising=False)
    monkeypatch.setattr(secret_storage, "keyring", None, raising=False)
    monkeypatch.setattr(secret_storage, "is_macos", lambda: False, raising=False)
    monkeypatch.setattr(secret_storage, "_SCHEMA", None, raising=False)
    monkeypatch.setattr(secret_storage, "_MANAGER", None, raising=False)

    legacy_key_path = "~/.ssh/key_symlink"
    canonical_path = os.path.realpath(os.path.expanduser(legacy_key_path))

    DummySecretModule.store = {legacy_key_path: "legacy-secret"}

    assert askpass_utils.clear_passphrase(canonical_path)
    assert DummySecretModule.store == {}


def test_lookup_via_main_app_roundtrip(monkeypatch, tmp_path):
    # The askpass subprocess resolves a passphrase from the main app over the IPC
    # socket (warm cache) instead of cold-loading the vault itself.
    import json
    import socket
    import threading
    from sshpilot import askpass_utils

    sock_path = str(tmp_path / "askpass.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(1)
    received = {}

    def _serve():
        conn, _ = server.accept()
        with conn:
            data = b""
            while b"\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            received['req'] = json.loads(data.split(b"\n", 1)[0].decode())
            conn.sendall(
                (json.dumps({"ok": True, "passphrase": "sekret"}) + "\n").encode())

    threading.Thread(target=_serve, daemon=True).start()
    monkeypatch.setenv("SSHPILOT_ASKPASS_SOCKET", sock_path)
    monkeypatch.setenv("SSHPILOT_ASKPASS_TOKEN", "tok123")
    try:
        value = askpass_utils._lookup_via_main_app("/home/u/.ssh/id", lambda *_a: None)
    finally:
        server.close()

    assert value == "sekret"
    assert received['req'] == {
        "token": "tok123", "type": "lookup", "key_path": "/home/u/.ssh/id",
    }


def test_lookup_via_main_app_no_socket(monkeypatch):
    from sshpilot import askpass_utils
    monkeypatch.delenv("SSHPILOT_ASKPASS_SOCKET", raising=False)
    monkeypatch.delenv("SSHPILOT_ASKPASS_TOKEN", raising=False)
    assert askpass_utils._lookup_via_main_app("/k", lambda *_a: None) is None


def test_hostkey_prompt_classifies_as_hostkey():
    from sshpilot.askpass_utils import classify_prompt

    prompt = (
        "The authenticity of host '192.168.8.1 (192.168.8.1)' can't be established.\n"
        "ED25519 key fingerprint is SHA256:abc.\n"
        "Are you sure you want to continue connecting (yes/no/[fingerprint])? "
    )
    assert classify_prompt(prompt) == 'hostkey'
    # OTP/verification-code prompts stay 'interactive' (typed secret).
    assert classify_prompt('Enter verification code:') == 'interactive'


def test_hostkey_prompt_routes_to_yes_no_confirm(monkeypatch):
    # A host-key confirmation must use the yes/no confirm dialog, not the
    # obscured verification-code challenge dialog.
    from sshpilot import askpass_utils

    monkeypatch.delenv("SSH_ASKPASS_PROMPT", raising=False)
    monkeypatch.delenv("SSHPILOT_ASKPASS_AUTOFILL_ONLY", raising=False)
    calls = []

    def _confirm(prompt, log):
        calls.append(prompt)
        return "yes"

    monkeypatch.setattr(askpass_utils, "_handle_confirm_prompt", _confirm)
    monkeypatch.setattr(
        askpass_utils, "_handle_challenge_prompt",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("host-key must not reach the challenge dialog")))

    prompt = "Are you sure you want to continue connecting (yes/no/[fingerprint])? "
    assert askpass_utils.handle_askpass_cli(prompt) == "yes"
    assert calls == [prompt]


def test_handle_askpass_cli_resolves_via_backend_first(monkeypatch):
    # The askpass subprocess resolves via the selected backend first (Bitwarden -> a
    # targeted `bw` lookup, libsecret/keyring -> in-process). The main-app IPC is only a
    # fallback, so a backend hit must NOT reach it.
    from sshpilot import askpass_utils

    monkeypatch.delenv("SSHPILOT_SESSION_PASSPHRASE_FILE", raising=False)
    monkeypatch.setattr(askpass_utils, "lookup_passphrase", lambda _kp: "viabackend")

    def _must_not_run(*_a, **_k):
        raise AssertionError("IPC fallback must not run when the backend resolves it")

    monkeypatch.setattr(askpass_utils, "_lookup_via_main_app", _must_not_run)

    prompt = "Enter passphrase for key '/home/u/.ssh/id_ed25519':"
    assert askpass_utils.handle_askpass_cli(prompt) == "viabackend"


def test_handle_askpass_cli_ipc_fallback(monkeypatch):
    # When the backend finds nothing, fall back to the main-app IPC.
    from sshpilot import askpass_utils

    monkeypatch.delenv("SSHPILOT_SESSION_PASSPHRASE_FILE", raising=False)
    monkeypatch.delenv("SSHPILOT_SECRET_BACKEND", raising=False)   # auto = non-session
    monkeypatch.setattr(askpass_utils, "lookup_passphrase", lambda _kp: "")
    monkeypatch.setattr(askpass_utils, "_lookup_via_main_app", lambda _kp, _log: "viaipc")

    prompt = "Enter passphrase for key '/home/u/.ssh/id_ed25519':"
    assert askpass_utils.handle_askpass_cli(prompt) == "viaipc"


def test_handle_askpass_cli_session_backend_prefers_ipc(monkeypatch):
    # For a session vault (Bitwarden) the warm-cache IPC lookup runs BEFORE the local
    # `bw` lookup (which would cold-start the CLI), so a cache hit avoids the spawn.
    from sshpilot import askpass_utils

    monkeypatch.delenv("SSHPILOT_SESSION_PASSPHRASE_FILE", raising=False)
    monkeypatch.setenv("SSHPILOT_SECRET_BACKEND", "bitwarden")

    def _must_not_run(_kp):
        raise AssertionError("local bw lookup must not run when IPC resolves it")

    monkeypatch.setattr(askpass_utils, "lookup_passphrase", _must_not_run)
    monkeypatch.setattr(askpass_utils, "_lookup_via_main_app", lambda _kp, _log: "viaipc")

    prompt = "Enter passphrase for key '/home/u/.ssh/id_ed25519':"
    assert askpass_utils.handle_askpass_cli(prompt) == "viaipc"


def test_handle_askpass_cli_session_backend_falls_back_to_local(monkeypatch):
    # Session vault but the main app is unreachable (IPC returns None) -> local lookup.
    from sshpilot import askpass_utils

    monkeypatch.delenv("SSHPILOT_SESSION_PASSPHRASE_FILE", raising=False)
    monkeypatch.setenv("SSHPILOT_SECRET_BACKEND", "bitwarden")
    monkeypatch.setattr(askpass_utils, "_lookup_via_main_app", lambda _kp, _log: None)
    monkeypatch.setattr(askpass_utils, "lookup_passphrase", lambda _kp: "vialocal")

    prompt = "Enter passphrase for key '/home/u/.ssh/id_ed25519':"
    assert askpass_utils.handle_askpass_cli(prompt) == "vialocal"


@pytest.mark.parametrize("autofill_only", [False, True])
def test_handle_askpass_cli_declines_ssh_add_retry(monkeypatch, autofill_only):
    # ssh-add re-asks forever until askpass fails, so answering its retry from
    # storage would feed it the same rejected passphrase until it is killed.
    from sshpilot import askpass_utils

    monkeypatch.delenv("SSHPILOT_SESSION_PASSPHRASE_FILE", raising=False)
    monkeypatch.delenv("SSHPILOT_ASKPASS_NO_UI", raising=False)
    if autofill_only:
        monkeypatch.setenv("SSHPILOT_ASKPASS_AUTOFILL_ONLY", "1")
    else:
        monkeypatch.delenv("SSHPILOT_ASKPASS_AUTOFILL_ONLY", raising=False)

    def _must_not_run(*_a, **_k):
        raise AssertionError("a rejected passphrase must not be looked up again")

    monkeypatch.setattr(askpass_utils, "lookup_passphrase", _must_not_run)
    monkeypatch.setattr(askpass_utils, "_lookup_via_main_app", _must_not_run)

    prompt = "Bad passphrase, try again for /home/u/.ssh/id_ed25519: "
    assert askpass_utils.handle_askpass_cli(prompt) is None


def test_run_askpass_fails_on_ssh_add_retry_so_ssh_add_stops(monkeypatch):
    from sshpilot import askpass_utils

    monkeypatch.setattr(askpass_utils, "handle_askpass_cli", lambda _prompt: None)

    assert askpass_utils.run_askpass_and_write("Bad passphrase, try again for k: ") == 1


def test_frozen_build_native_askpass_script_dispatches_via_internal_flag(monkeypatch):
    # sys.executable is this application's own binary in a frozen build, not
    # a Python interpreter — "exec sys.executable helper.py" would relaunch
    # the GUI instead of running run_askpass_and_write, the same hazard fixed
    # for the daemon's own askpass helper (see GH #1166).
    import sys

    from sshpilot import askpass_utils

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/fake/SSHPilot", raising=False)
    monkeypatch.setattr(askpass_utils, "_ASKPASS_DIR", None)
    monkeypatch.setattr(askpass_utils, "_ASKPASS_SCRIPT", None)

    script_path = askpass_utils.force_regenerate_askpass_script()

    with open(script_path, encoding="utf-8") as f:
        content = f.read()

    assert content == '#!/bin/sh\nexec "/fake/SSHPilot" --internal-native-askpass "$@"\n'
    assert ".py" not in content
    # No separate helper module is written in the frozen case — the
    # dispatch flag routes straight into the already-bundled package.
    assert not os.path.exists(
        os.path.join(os.path.dirname(script_path), "askpass_helper.py")
    )


def test_frozen_windows_native_askpass_is_the_console_exe(monkeypatch, tmp_path):
    # OpenSSH for Windows starts SSH_ASKPASS with CreateProcess, which cannot
    # run a shell script (error 193), and a .cmd would let cmd.exe parse the
    # prompt: a '"' in it ends the quoting and the rest runs as commands.
    import sys

    from sshpilot import askpass_utils
    from sshpilot.platform.windows import askpass_launcher

    gui = tmp_path / "sshPilot.exe"
    console = tmp_path / "sshpilot-cli.exe"
    gui.write_bytes(b"")
    console.write_bytes(b"")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(gui), raising=False)
    monkeypatch.setattr(askpass_utils, "_ASKPASS_DIR", None)
    monkeypatch.setattr(askpass_utils, "_ASKPASS_SCRIPT", None)

    assert askpass_utils.force_regenerate_askpass_script() == str(console)
    assert askpass_utils._ASKPASS_DIR is None
    env = askpass_utils.get_ssh_env_with_askpass("force")
    assert env["SSH_ASKPASS"] == str(console)
    assert env[askpass_launcher.ASKPASS_MODE_VARIABLE] == askpass_launcher.NATIVE_MODE
