from __future__ import annotations

import io
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.models.identity import (
    DeployKeyRequest,
    ListAuthorizedKeysRequest,
)
from sshpilot.api.models.keys import KeyStoreScope, KeySummary, KeyList
from sshpilot.daemon.identity_service import DaemonIdentityService
from sshpilot.daemon.identity_service import (
    _deploy_failure_code,
    _identity_launch_failure_code,
)
from sshpilot.api.models.operations import IdentityFailureCode
from sshpilot.daemon.operation_runtime import OperationRuntime
from sshpilot.core.identity_service import IdentityStateService
from sshpilot.api.models import is_terminal_operation_state


class _Completed:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = io.StringIO(stdout)
        self.stderr = stderr
        # Key deployment is daemon-owned and now reaches the process registry,
        # which identifies a child by pid and creation time.
        self.pid = 4244

    def communicate(self, *_args, **_kwargs):
        return self.stdout.getvalue(), self.stderr

    def wait(self, *_args, **_kwargs):
        return self.returncode

    def terminate(self):
        return None

    def kill(self):
        return None


@pytest.mark.parametrize(
    ("diagnostic", "code"),
    (
        ("Permission denied (publickey)", IdentityFailureCode.AUTHENTICATION_FAILED),
        ("connect: Connection refused", IdentityFailureCode.CONNECTION_REFUSED),
        ("ssh: No route to host", IdentityFailureCode.SERVER_UNREACHABLE),
        ("ssh: Name or service not known", IdentityFailureCode.SERVER_UNREACHABLE),
        ("Connection timed out", IdentityFailureCode.CONNECTION_TIMED_OUT),
        ("vendor exit status 23", IdentityFailureCode.INSTALLATION_FAILED),
    ),
)
def test_ssh_copy_id_diagnostic_classification_is_structured(diagnostic, code):
    assert _deploy_failure_code(diagnostic) is code


@pytest.mark.parametrize(
    ("error_code", "failure_code"),
    (
        (ErrorCode.CONNECTION_NOT_FOUND, IdentityFailureCode.CONNECTION_NOT_FOUND),
        (
            ErrorCode.UNSUPPORTED_SESSION_PROTOCOL,
            IdentityFailureCode.SSH_CONNECTION_REQUIRED,
        ),
        (ErrorCode.VALIDATION_FAILED, IdentityFailureCode.HOST_IDENTIFIER_MISSING),
        (
            ErrorCode.UNSUPPORTED_CAPABILITY,
            IdentityFailureCode.SSH_COPY_ID_UNAVAILABLE,
        ),
        (
            ErrorCode.INTERNAL_ERROR,
            IdentityFailureCode.LAUNCH_PREPARATION_UNAVAILABLE,
        ),
    ),
)
def test_ssh_copy_id_launch_errors_use_stable_error_codes(
    error_code, failure_code
):
    assert _identity_launch_failure_code(error_code) is failure_code


# A leading slash is absolute on POSIX and not on Windows. abspath leaves a
# POSIX absolute path unchanged and gives Windows a drive-qualified one.
_PRIVATE_KEY = os.path.abspath("/home/test/.ssh/id_ed25519")


class _KeyService:
    def list_keys(self, _request):
        return KeyList(
            keys=(
                KeySummary(
                    key_id="key:one",
                    name="id_ed25519",
                    private_path=_PRIVATE_KEY,
                    public_path=_PRIVATE_KEY + ".pub",
                    public_key_available=True,
                ),
            )
        )

    def read_public_key(self, request):
        assert request.key_id == "key:one"
        return SimpleNamespace(text="ssh-ed25519 AAAA test\n")


class _Provider:
    def __init__(self):
        self.calls = []

    def prepare_copy_id_launch(self, connection_id, public_path, *, force=False):
        self.calls.append((connection_id, public_path, force))
        return ["ssh-copy-id", "-i", public_path, "HostAlias"], {"PATH": "/usr/bin"}

    def prepare_remote_command_launch(self, connection_id, command, *, interaction_policy="broker"):
        return ["ssh", connection_id, command], {"PATH": "/usr/bin"}


class _Broker:
    """Minimal broker double.

    Daemon-owned OpenSSH children must always have one: the daemon has no
    terminal, so an unbrokered child's password/host-key prompt would have
    nowhere to go.
    """

    def __init__(self):
        self.authenticated = []
        self.cancelled = []

    def prepare_operation_launch(self, argv, environment, **kwargs):
        return tuple(argv), {**environment, "SSH_ASKPASS": "/helper"}

    def mark_authenticated(self, scope_id):
        assert scope_id not in self.cancelled
        self.authenticated.append(scope_id)

    def cancel_session(self, scope_id):
        self.cancelled.append(scope_id)


def _finished(service, operation_id):
    """The operation once it has finished. Its body's cleanup (a temporary
    key file) runs before it turns terminal. The deadline only ends a hung
    run; nothing here depends on how fast the worker thread is."""
    deadline = time.monotonic() + 60
    while True:
        operation = service._operations.get_operation(operation_id)
        if is_terminal_operation_state(operation.state) or time.monotonic() > deadline:
            return operation
        time.sleep(0.01)


def _service(tmp_path, popen, *, state_environ=None, base_environ=None, broker=None):
    state = IdentityStateService(
        tmp_path / "identity.json",
        environ={"PATH": "/usr/bin", **(state_environ or {})},
        ssh_copy_id_probe=lambda: True,
    )
    return DaemonIdentityService(
        state,
        _KeyService(),
        OperationRuntime(),
        launch_provider=_Provider(),
        popen=popen,
        environ={"PATH": "/usr/bin", **(base_environ or {})},
        interaction_broker=broker or _Broker(),
    )


def test_agent_empty_is_not_unavailable(tmp_path):
    calls = []

    def popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return _Completed(returncode=1)

    service = _service(tmp_path, popen)
    result = service.list_agent_keys()
    assert result.keys == ()
    assert calls[0][0] == ["ssh-add", "-l"]
    assert calls[0][1]["env"]["PATH"] == "/usr/bin"


def test_agent_failure_is_typed(tmp_path):
    service = _service(tmp_path, lambda *_args, **_kwargs: _Completed(returncode=2))
    with pytest.raises(SshPilotError) as raised:
        service.list_agent_keys()
    assert raised.value.details["code"] == "agent_unavailable"


def test_provider_agent_keys_scope_to_named_provider_not_selection(tmp_path):
    """A provider-scoped listing runs ``ssh-add -l`` against the *named*
    provider's agent environment, not the currently selected one."""
    calls = []

    def popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return _Completed(
            returncode=0,
            stdout="256 SHA256:abc123 ed25519 user@host (ED25519)\n",
        )

    service = _service(
        tmp_path,
        popen,
        state_environ={"SSH_AUTH_SOCK": "/run/user/1000/agent.sock"},
    )
    result = service.list_provider_agent_keys("auto")
    assert len(result.keys) == 1
    assert result.keys[0].fingerprint == "SHA256:abc123"
    assert calls[0][0] == ["ssh-add", "-l"]
    # The system-agent provider forwards the daemon's inherited SSH_AUTH_SOCK.
    assert calls[0][1]["env"]["SSH_AUTH_SOCK"] == "/run/user/1000/agent.sock"


def test_provider_agent_keys_use_fixed_socket_provider(tmp_path, monkeypatch):
    # expanduser follows HOME on POSIX and USERPROFILE on Windows.
    home = os.path.abspath("/home/test")
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)
    calls = []

    def popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return _Completed(returncode=0, stdout="")

    service = _service(tmp_path, popen)
    result = service.list_provider_agent_keys("onepassword")
    assert result.keys == ()
    assert calls[0][0] == ["ssh-add", "-l"]
    assert calls[0][1]["env"]["SSH_AUTH_SOCK"] == os.path.expanduser(
        "~/.1password/agent.sock"
    )
    assert "SSH_AGENT_PID" not in calls[0][1]["env"]


def test_provider_agent_keys_unavailable_is_typed(tmp_path):
    service = _service(tmp_path, lambda *_args, **_kwargs: _Completed(returncode=2))
    with pytest.raises(SshPilotError) as raised:
        service.list_provider_agent_keys("auto")
    assert raised.value.details["code"] == "agent_unavailable"


def test_provider_agent_keys_requires_provider_id(tmp_path):
    service = _service(tmp_path, lambda *_args, **_kwargs: _Completed())
    with pytest.raises(TypeError):
        service.list_provider_agent_keys("")


def test_ssh_copy_id_deployment_registers_operation(tmp_path):
    calls = []

    def popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return _Completed(returncode=0, stdout="Number of key(s) added: 1\n")

    service = _service(tmp_path, popen)
    summary = service.deploy_key(
        DeployKeyRequest("HostAlias", "key:one", KeyStoreScope.DEFAULT, force=True)
    )
    assert summary.operation_id
    operation = _finished(service, summary.operation_id)
    assert operation.kind.value == "key_deployment"
    assert calls
    assert calls[0][0][0] == "ssh-copy-id"
    assert "-i" in calls[0][0]
    # Windows has no POSIX process groups, so the launcher omits the flag.
    if os.name == "nt":
        assert "start_new_session" not in calls[0][1]
    else:
        assert calls[0][1]["start_new_session"] is True
    service._operations.shutdown()


def test_ssh_copy_id_failure_logs_exit_status_and_transcript(tmp_path, caplog):
    caplog.set_level(logging.INFO)

    def popen(argv, **kwargs):
        return _Completed(
            returncode=255,
            stdout=(
                "Permission denied (publickey)\n"
                "ssh: disconnecting\n"
            ),
        )

    service = _service(tmp_path, popen)
    summary = service.deploy_key(
        DeployKeyRequest("HostAlias", "key:one", KeyStoreScope.DEFAULT, force=True)
    )
    operation = _finished(service, summary.operation_id)
    service._operations.shutdown()

    assert operation is not None
    assert operation.state.value == "failed"
    assert operation.failure.code is IdentityFailureCode.AUTHENTICATION_FAILED
    assert "Permission denied (publickey)" in operation.failure.diagnostic
    assert "disconnecting" in operation.failure.diagnostic
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "exit=255" in text
    assert "Permission denied (publickey)" in text
    assert "disconnecting" in text


def test_ssh_copy_id_pasted_public_key_uses_temp_file(tmp_path):
    calls = []
    seen_paths = []

    def popen(argv, **kwargs):
        calls.append((argv, kwargs))
        idx = argv.index("-i")
        seen_paths.append(argv[idx + 1])
        return _Completed(returncode=0, stdout="Number of key(s) added: 1\n")

    pub = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyMaterialForUnitTest pasted@host"
    service = _service(tmp_path, popen)
    summary = service.deploy_key(
        DeployKeyRequest("HostAlias", public_key=pub, force=False)
    )
    assert summary.operation_id
    assert is_terminal_operation_state(_finished(service, summary.operation_id).state)
    assert calls
    assert calls[0][0][0] == "ssh-copy-id"
    assert seen_paths
    temp_path = seen_paths[0]
    assert temp_path.endswith(".pub")
    # The daemon-owned temp file is removed after the child exits.
    assert not Path(temp_path).exists()
    service._operations.shutdown()


def test_authorized_key_request_keeps_host_alias_opaque(tmp_path):
    _service(tmp_path, lambda *_args, **_kwargs: _Completed())
    request = ListAuthorizedKeysRequest("host;touch /tmp/unsafe")
    assert request.connection_id == "host;touch /tmp/unsafe"
    from sshpilot.daemon import identity_service
    assert "cat" in identity_service._REMOTE_READ_COMMAND


# ---------------------------------------------------------------------------
# Pinning an agent key as an IdentityFile (issue #1455)
# ---------------------------------------------------------------------------

from sshpilot.api.models.identity import PinAgentKeyRequest  # noqa: E402
from tests.helpers.real_ssh_agent import start_real_agent  # noqa: E402


@pytest.fixture
def real_agent(tmp_path):
    agent, stop = start_real_agent(
        tmp_path / "agent", comments=("work laptop key", "deploy@ci")
    )
    if agent is None:
        pytest.skip("OpenSSH agent tools are not installed")
    yield agent
    stop()


def _real_agent_service(tmp_path, agent, folder_name="agent keys dir"):
    import subprocess

    state = IdentityStateService(
        tmp_path / "identity.json", environ=agent.environ,
        ssh_copy_id_probe=lambda: True,
    )
    return DaemonIdentityService(
        state,
        _KeyService(),
        OperationRuntime(),
        popen=subprocess.Popen,
        environ=agent.environ,
        agent_key_dir=tmp_path / folder_name,
    )


def test_pin_agent_key_writes_the_agents_public_key(tmp_path, real_agent):
    service = _real_agent_service(tmp_path, real_agent)
    listed = {key.comment: key.fingerprint for key in service.list_agent_keys().keys}
    line, fingerprint = real_agent.keys["work laptop key"]
    assert listed["work laptop key"] == fingerprint

    pinned = service.pin_agent_key(PinAgentKeyRequest(fingerprint=fingerprint))

    path = Path(pinned.identity_file)
    assert path.parent == tmp_path / "agent keys dir"
    assert path.name.startswith("work_laptop_key-") and path.suffix == ".pub"
    # LF only, one line: the agent's own public key with its comment.
    assert path.read_bytes() == (line + "\n").encode()
    # OpenSSH reads it back to the same key.
    import subprocess

    assert subprocess.run(
        ["ssh-keygen", "-lf", str(path)], capture_output=True, text=True, check=True
    ).stdout.split()[1] == fingerprint


def test_pin_agent_key_reuses_the_file_and_keeps_keys_apart(tmp_path, real_agent):
    service = _real_agent_service(tmp_path, real_agent)
    first = service.pin_agent_key(
        PinAgentKeyRequest(fingerprint=real_agent.keys["work laptop key"][1])
    )
    again = service.pin_agent_key(
        PinAgentKeyRequest(fingerprint=real_agent.keys["work laptop key"][1])
    )
    other = service.pin_agent_key(
        PinAgentKeyRequest(fingerprint=real_agent.keys["deploy@ci"][1])
    )
    assert first == again
    assert other.identity_file != first.identity_file
    assert sorted(p.name for p in (tmp_path / "agent keys dir").iterdir()) == sorted(
        [Path(first.identity_file).name, Path(other.identity_file).name]
    )


def test_pin_agent_key_not_in_agent_is_typed(tmp_path, real_agent):
    service = _real_agent_service(tmp_path, real_agent)
    with pytest.raises(SshPilotError) as raised:
        service.pin_agent_key(
            PinAgentKeyRequest(fingerprint="SHA256:notLoadedAnywhere0000000000000000000000000")
        )
    assert raised.value.code is ErrorCode.KEY_NOT_FOUND
    assert raised.value.details["code"] == "agent_key_not_loaded"
    assert not (tmp_path / "agent keys dir").exists()


def test_pin_agent_key_matches_md5_fingerprints(tmp_path, real_agent):
    import subprocess

    line, _sha = real_agent.keys["deploy@ci"]
    md5 = subprocess.run(
        ["ssh-keygen", "-E", "md5", "-lf", "-"], input=line + "\n",
        capture_output=True, text=True, check=True,
    ).stdout.split()[1]
    service = _real_agent_service(tmp_path, real_agent)
    pinned = service.pin_agent_key(PinAgentKeyRequest(fingerprint=md5))
    assert Path(pinned.identity_file).read_text() == line + "\n"


def test_pin_agent_key_certificate_only_falls_back_to_ssh_keygen(tmp_path):
    """An agent holding only a certificate lists the key's fingerprint."""
    import subprocess

    key = tmp_path / "k"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "c",
                    "-f", str(key)], check=True)
    subprocess.run(["ssh-keygen", "-q", "-s", str(key), "-I", "id", "-n", "me",
                    f"{key}.pub"], check=True)
    cert_line = (tmp_path / "k-cert.pub").read_text().strip()
    fingerprint = subprocess.run(
        ["ssh-keygen", "-lf", f"{key}.pub"], capture_output=True, text=True, check=True
    ).stdout.split()[1]

    def popen(argv, **kwargs):
        if argv[:2] == ["ssh-add", "-L"]:
            return _Completed(stdout=cert_line + "\n")
        return subprocess.Popen(argv, **kwargs)

    # The real environment: Win32 ssh-keygen cannot start its crypto without
    # SYSTEMROOT, which the production daemon passes and a bare PATH lacks.
    service = _service(tmp_path, popen, base_environ=dict(os.environ))
    service._agent_key_dir = tmp_path / "pins"
    pinned = service.pin_agent_key(PinAgentKeyRequest(fingerprint=fingerprint))
    assert Path(pinned.identity_file).read_text() == cert_line + "\n"


def test_pin_agent_key_empty_and_unreachable_agent(tmp_path):
    empty = _service(tmp_path, lambda *_a, **_k: _Completed(returncode=1))
    with pytest.raises(SshPilotError) as raised:
        empty.pin_agent_key(PinAgentKeyRequest(fingerprint="SHA256:x"))
    assert raised.value.details["code"] == "agent_key_not_loaded"

    down = _service(tmp_path, lambda *_a, **_k: _Completed(returncode=2))
    with pytest.raises(SshPilotError) as raised:
        down.pin_agent_key(PinAgentKeyRequest(fingerprint="SHA256:x"))
    assert raised.value.details["code"] == "agent_unavailable"
