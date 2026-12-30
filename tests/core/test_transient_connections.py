"""Unsaved targets the daemon can open by id but never stores."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import conftest  # noqa: F401  (installs the GI stub)

from sshpilot.core.connections.repository import ConnectionRepository  # noqa: E402
from sshpilot.core.connections.ssh_config_store import SshConfigStore  # noqa: E402
from sshpilot.core.connections.transient import (  # noqa: E402
    MAX_TRANSIENT_CONNECTIONS,
    TRANSIENT_ID_PREFIX,
)
from sshpilot.daemon.connection_launch_provider import (  # noqa: E402
    DaemonConnectionLaunchProvider,
)


def _repo(tmp_path, config=""):
    root = tmp_path / "ssh_config"
    if config:
        root.write_text(config)
    return ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=tmp_path / "connections.json",
        legacy_config_path=tmp_path / "config.json",
        isolated=False,
    ), root


def test_ssh_target_is_openable_but_never_stored(tmp_path):
    repo, root = _repo(tmp_path, "Host saved\n    HostName 10.0.0.9\n")
    before = root.read_text()

    record = repo.open_transient_connection(
        {"nickname": "box", "hostname": "box.example", "username": "alice",
         "port": 2222, "protocol": "ssh"}
    )

    assert record.id.startswith(TRANSIENT_ID_PREFIX)
    assert repo.get_record(record.id).hostname == "box.example"
    assert root.read_text() == before
    assert [r.id for r in repo.list_records()] == ["saved"]
    assert record.id not in {c.id for c in repo.snapshot().connections}


def test_ssh_target_keeps_the_users_host_patterns(tmp_path):
    repo, _root = _repo(
        tmp_path, "Host *.corp\n    User corpuser\n    ServerAliveInterval 7\n"
    )
    record = repo.open_transient_connection(
        {"nickname": "box", "hostname": "box.corp", "port": 2222, "protocol": "ssh"}
    )
    provider = DaemonConnectionLaunchProvider(repo.get_record)

    argv, _env = provider.prepare_terminal_launch(
        record.id, interaction_policy="broker"
    )

    # Connects to the host the user named, through a config that holds the
    # typed values first and then includes the real one.
    assert argv[-1] == "box.corp"
    config = Path(argv[argv.index("-F") + 1])
    text = config.read_text()
    assert text.index("Host box.corp") < text.index("Include")
    assert str(tmp_path / "ssh_config") in text
    # The typed port lives in that block, which OpenSSH reads first; it is
    # not repeated on the command line.
    block = text[text.index("Host box.corp"):text.index("Include")]
    assert "Port 2222" in block
    assert "-p" not in argv


def test_plugin_target_carries_its_fields(tmp_path):
    repo, _root = _repo(tmp_path)
    record = repo.open_transient_connection(
        {"nickname": "lab", "hostname": "10.0.0.5", "port": 2323,
         "protocol": "telnet", "host": "10.0.0.5"}
    )
    stored = repo.get_record(record.id)
    assert stored.protocol == "telnet"
    assert stored.data["host"] == "10.0.0.5"
    assert stored.port == 2323
    assert repo.list_records() == ()


def test_discard_removes_record_and_its_config(tmp_path):
    repo, _root = _repo(tmp_path)
    record = repo.open_transient_connection(
        {"nickname": "box", "hostname": "box.example", "protocol": "ssh"}
    )
    config = Path(record.source)
    assert config.exists()

    assert repo.discard_transient_connection(record.id)
    assert repo.get_record(record.id) is None
    assert not config.exists()


def test_oldest_targets_are_evicted(tmp_path):
    repo, _root = _repo(tmp_path)
    first = repo.open_transient_connection(
        {"nickname": "t", "hostname": "first.example", "protocol": "telnet"}
    )
    for index in range(MAX_TRANSIENT_CONNECTIONS):
        repo.open_transient_connection(
            {"nickname": "t", "hostname": f"h{index}.example", "protocol": "telnet"}
        )
    assert repo.get_record(first.id) is None


def test_unknown_ids_still_miss(tmp_path):
    repo, _root = _repo(tmp_path)
    assert repo.get_record(TRANSIENT_ID_PREFIX + "nope") is None
    assert repo.get_record("nope") is None


# -- review: line breaks must never reach an ssh_config line ------------------

import dataclasses  # noqa: E402

import pytest  # noqa: E402

from sshpilot.api.models.connections import DraftTestSettings
from sshpilot.api.models.pre_command import PreCommandMode, PreCommandSettings
from sshpilot.api.capabilities import Capability  # noqa: E402
from sshpilot.api.errors import ErrorCode, SshPilotError  # noqa: E402
from sshpilot.api.models.connections import (  # noqa: E402
    CreateConnectionRequest,
    UpdateConnectionRequest,
)
from sshpilot.core.connection_application_service import (  # noqa: E402
    ConnectionApplicationService,
)
from sshpilot.core.errors import CoreError  # noqa: E402
from sshpilot.ssh_config_formatter import format_ssh_config_entry  # noqa: E402

INJECTED = "-x\n    ProxyCommand sh -c 'touch /tmp/pwned'"


@pytest.mark.parametrize("field", ["hostname", "username", "display_name"])
def test_request_refuses_line_breaks_in_single_line_fields(field):
    values = {"nickname": "x", "hostname": "h.example", field: INJECTED}
    with pytest.raises(ValueError):
        CreateConnectionRequest(**values)


def test_request_refuses_line_breaks_in_nickname_and_update():
    with pytest.raises(ValueError):
        CreateConnectionRequest(nickname="x\n    ProxyCommand evil", hostname="h")
    with pytest.raises(ValueError):
        UpdateConnectionRequest(hostname=INJECTED)
    with pytest.raises(ValueError):
        CreateConnectionRequest(
            nickname="x", hostname="h",
            config_patch={"proxy_command": "nc %h %p\nLocalCommand evil"},
        )
    with pytest.raises(ValueError):
        CreateConnectionRequest(
            nickname="x", hostname="h",
            config_patch={"proxy_jump": ["jump\nProxyCommand evil"]},
        )
    # extra_ssh_config is multi-line on purpose; other control characters are not.
    CreateConnectionRequest(
        nickname="x", hostname="h",
        config_patch={"extra_ssh_config": "Compression yes\nServerAliveInterval 9"},
    )
    with pytest.raises(ValueError):
        CreateConnectionRequest(
            nickname="x", hostname="h",
            config_patch={"extra_ssh_config": "Compression yes\r\x1b"},
        )


@pytest.mark.parametrize("separator", ["\x85", "\u2028", "\u2029"])
def test_request_and_formatter_refuse_unicode_line_breaks(separator):
    injected = f"bob #{separator}ProxyCommand evil"
    with pytest.raises(ValueError):
        CreateConnectionRequest(nickname="x", hostname="h", username=injected)
    with pytest.raises(ValueError):
        UpdateConnectionRequest(username=injected)
    with pytest.raises(ValueError):
        CreateConnectionRequest(
            nickname="x", hostname="h",
            config_patch={"extra_ssh_config": f"Compression yes #{separator}x"},
        )
    with pytest.raises(ValueError):
        format_ssh_config_entry({"nickname": "x", "hostname": "h", "username": injected})


def test_formatter_refuses_line_breaks():
    with pytest.raises(ValueError):
        format_ssh_config_entry({"nickname": "x", "hostname": INJECTED})


def test_injected_hostname_never_reaches_a_config_file(tmp_path):
    """The reviewer's exact payload, sent past the request model."""
    repo, _root = _repo(tmp_path)
    with pytest.raises(CoreError):
        repo.open_transient_connection(
            {"nickname": "x", "hostname": INJECTED, "protocol": "ssh"}
        )
    directory = repo._transient._directory
    assert directory is None or list(Path(directory).glob("*.conf")) == []


def _service(repo, *, without=()):
    service = ConnectionApplicationService(
        repo, client_name="transient-test", allow_cross_thread_commands=True,
    )
    caps = service._capabilities
    service._capabilities = dataclasses.replace(
        caps, supported=frozenset(caps.supported) - set(without)
    )
    return service


def test_transient_needs_the_capabilities_create_needs(tmp_path):
    repo, _root = _repo(tmp_path)
    plain = CreateConnectionRequest(nickname="x", hostname="h.example")
    patched = CreateConnectionRequest(
        nickname="x", hostname="h.example",
        config_patch={"proxy_command": "nc %h %p"},
    )
    with pytest.raises(SshPilotError):
        _service(repo, without={Capability.CONNECTIONS_WRITE}).open_transient_connection(plain)
    no_config = _service(repo, without={Capability.CONNECTIONS_CONFIG_WRITE})
    with pytest.raises(SshPilotError):
        no_config.open_transient_connection(patched)
    assert no_config.open_transient_connection(plain).id.startswith(TRANSIENT_ID_PREFIX)


def test_targets_in_use_survive_the_limit(tmp_path):
    repo, _root = _repo(tmp_path)
    service = _service(repo)
    keep = service.open_transient_connection(
        CreateConnectionRequest(nickname="t", hostname="keep.example", protocol="telnet")
    )
    service.set_transient_in_use(lambda: {keep.id})
    for index in range(MAX_TRANSIENT_CONNECTIONS + 5):
        service.open_transient_connection(
            CreateConnectionRequest(
                nickname="t", hostname=f"h{index}.example", protocol="telnet"
            )
        )
    assert repo.get_record(keep.id) is not None


def _ssh_resolve(config: Path, host: str) -> dict:
    """What real OpenSSH resolves for ``host`` under ``-F config``."""
    ssh = shutil.which("ssh")
    if ssh is None:
        pytest.skip("OpenSSH client not installed")
    out = subprocess.run(
        [ssh, "-G", "-F", str(config), host],
        check=True, capture_output=True, text=True, timeout=10,
    ).stdout
    resolved = {}
    for line in out.splitlines():
        key, _, value = line.partition(" ")
        resolved.setdefault(key, value)
    return resolved


def test_issue_1320_jump_host_sees_the_users_config(tmp_path):
    # The reporter's config: every host jumps through jumpTest, and jumpTest
    # has its own HostName and Port.
    repo, _root = _repo(
        tmp_path,
        "Host jumpTest\n"
        "    Hostname jumpTest.site.net\n"
        "    ProxyJump none\n"
        "    Port 2022\n"
        "Host *\n"
        "    HostName %h.site.net\n"
        "    Port 2022\n"
        "    User root\n"
        "    ProxyJump jumpTest\n",
    )
    record = repo.open_transient_connection({"hostname": "hi", "protocol": "ssh"})
    provider = DaemonConnectionLaunchProvider(repo.get_record)
    argv, _env = provider.prepare_terminal_launch(
        record.id, interaction_policy="broker"
    )
    config = Path(argv[argv.index("-F") + 1])

    # The target itself picks up Host * ...
    target = _ssh_resolve(config, "hi")
    assert target["proxyjump"] == "jumpTest"

    # ... and OpenSSH re-runs ``ssh -F <same file> -W ... jumpTest`` for the
    # hop, so jumpTest must resolve through that file exactly as it does
    # through the user's own config.
    jump = _ssh_resolve(config, "jumpTest")
    assert jump["hostname"] == "jumptest.site.net"
    assert jump["port"] == "2022"


def test_issue_1320_save_dialog_sees_what_the_target_inherited(tmp_path):
    # Saving a search-box target shows the values its session used. They
    # resolve through the target's own -F file, not the editor of a saved Host.
    if shutil.which("ssh") is None:
        pytest.skip("OpenSSH client not installed")
    repo, _root = _repo(
        tmp_path,
        "Host *\n"
        "    HostName %h.site.net\n"
        "    Port 2022\n"
        "    User root\n"
        "    ProxyJump jumpTest\n",
    )
    service = _service(repo)
    target = service.open_transient_connection(
        CreateConnectionRequest(nickname="hi", hostname="hi", username="alice")
    )

    result = service.get_effective_config(target.id)

    assert result.available
    resolved = {}
    for line in result.full:
        key, _, value = line.partition(" ")
        resolved.setdefault(key, value)
    assert resolved["hostname"] == "hi.site.net"
    assert resolved["port"] == "2022"
    assert resolved["proxyjump"] == "jumpTest"
    # What was typed wins over Host *, as it did for the session.
    assert resolved["user"] == "alice"


# -- a target that reads a configuration draft (Advanced Configuration's test) --

def _draft_request(text, host, **kwargs):
    from sshpilot.api.models.connections import EvaluateSshConfigDraftRequest

    return EvaluateSshConfigDraftRequest(text=text, host=host, **kwargs)


def test_a_draft_test_target_launches_through_the_draft(tmp_path):
    """Test Connection reaches a host as the unsaved draft would have it,
    through the ordinary launch path: -F names the draft, written as a
    launch reads the saved file; the saved file is left as it is."""
    saved = "Host web\n    HostName old.example\n"
    repo, root = _repo(tmp_path, saved)
    service = _service(repo)
    draft = "Host web\n    HostName new.example\n    User deploy\n\nHost *\n    Port 2200\n"

    details = service.open_draft_test_connection(_draft_request(draft, "web"))
    assert details.id.startswith(TRANSIENT_ID_PREFIX)
    record = repo.get_record(details.id)
    assert (record.hostname, record.username) == ("new.example", "deploy")
    provider = DaemonConnectionLaunchProvider(repo.get_record)
    argv, _env = provider.prepare_remote_command_launch(
        details.id, "true", interaction_policy="broker"
    )
    config = Path(argv[argv.index("-F") + 1])
    assert config.read_text().startswith(draft)
    assert "web" in argv and argv[-1] == "true"
    assert root.read_text() == saved
    assert record.id not in {c.id for c in repo.snapshot().connections}

    # A host the draft does not name still reads the draft (its Host *).
    other = service.open_draft_test_connection(_draft_request(draft, "elsewhere", user="ops"))
    record = repo.get_record(other.id)
    assert record.username == "ops"
    assert Path(record.source).read_text().endswith(draft)

    # Discarded: its folder goes with it.
    folder = Path(record.source).parent
    assert repo.discard_transient_connection(other.id)
    assert not folder.exists()


def test_a_draft_test_of_a_saved_host_uses_its_pre_connect_step(tmp_path):
    repo, _root = _repo(tmp_path, "Host web\n    HostName a.example\n")
    repo.get_connection_metadata = lambda cid: (
        {"pre_command": "knock", "pre_command_mode": "command"} if cid == "web" else {})
    service = _service(repo)
    draft = "Host web\n    HostName b.example\n"
    saved = service.get_pre_connection_settings("web")
    assert saved.configured
    details = service.open_draft_test_connection(_draft_request(draft, "web"))
    assert service.get_pre_connection_settings(details.id).command == saved.command
    other = service.open_draft_test_connection(_draft_request(draft, "new.example"))
    assert not service.get_pre_connection_settings(other.id).configured


def _step_in(command):
    return PreCommandSettings(command=command, mode=PreCommandMode.COMMAND)


def test_a_draft_test_runs_the_pre_connect_step_of_the_form(tmp_path):
    repo, _root = _repo(tmp_path, "Host web\n    HostName a.example\n")
    repo.get_connection_metadata = lambda cid: (
        {"pre_command": "old", "pre_command_mode": "command"} if cid == "web" else {})
    service = _service(repo)

    def step(settings, name="web"):
        request = dataclasses.replace(
            _draft_request(f"Host {name}\n    HostName b.example\n    Port 2200\n", name),
            test_settings=settings)
        return service.get_pre_connection_settings(
            service.open_draft_test_connection(request).id)

    # Aimed where the form goes, not where the saved host is.
    edited = step(DraftTestSettings("web", _step_in("new %h %p")))
    assert (edited.command, edited.hostname, edited.target_port) == (
        "new b.example 2200", "b.example", 2200)
    assert not step(DraftTestSettings("web")).configured, "removed in the form"
    assert step(DraftTestSettings("web", _step_in("new")), "renamed").command == "new"
    assert step(DraftTestSettings("", _step_in("new")), "unsaved").command == "new"
    # A renamed host is still the saved one.
    details = service.open_draft_test_connection(dataclasses.replace(
        _draft_request("Host renamed\n", "renamed"), test_settings=DraftTestSettings("web")))
    assert repo.draft_test_host(details.id) == "web"


def test_a_draft_test_has_one_account_everywhere(tmp_path):
    """A user given beside the draft wins over the draft's, for the login,
    ``Match user``, the prompts and the pre-connect step alike."""
    repo, _root = _repo(tmp_path, "Host web\n    User original\n")
    service = _service(repo)
    draft = ("Compression yes\nHost web\n    HostName a.example\n    User original\n"
             "Match user other\n    Port 2200\nHost hop\n    User gate\n")
    details = service.open_draft_test_connection(dataclasses.replace(
        _draft_request(draft, "web", user="other"),
        test_settings=DraftTestSettings("web", _step_in("echo %u %p"))))
    assert service.get_pre_connection_settings(details.id).command == "echo other 2200"
    record = repo.get_record(details.id)
    assert (record.hostname, record.username) == ("a.example", "other")
    provider = DaemonConnectionLaunchProvider(repo.get_record)
    assert provider.remote_identity(details.id) == ("a.example", "other", 2200)
    argv, _env = provider.prepare_remote_command_launch(
        details.id, "true", interaction_policy="broker")
    said = subprocess.run([*argv[:-2], "-G", argv[-2]], capture_output=True, text=True,
                          check=True).stdout.splitlines()
    assert {"user other", "port 2200", "compression yes"} <= set(said)
    said = subprocess.run(["ssh", "-F", argv[argv.index("-F") + 1], "-G", "hop"],
                          capture_output=True, text=True, check=True).stdout.splitlines()
    assert "user gate" in said, "a jump host reads the same file"
    with pytest.raises(SshPilotError) as refused:
        service.open_draft_test_connection(_draft_request(draft, "web", user="a%b"))
    assert refused.value.code is ErrorCode.VALIDATION_FAILED


def test_a_draft_test_needs_consent_for_a_new_match_exec(tmp_path):
    repo, _root = _repo(tmp_path, "Host web\n    User a\n")
    service = _service(repo)
    draft = 'Match exec "true"\n    User b\n'
    with pytest.raises(SshPilotError):
        service.open_draft_test_connection(_draft_request(draft, "web"))
    agreed = service.open_draft_test_connection(
        _draft_request(draft, "web", allowed_exec=("true",))
    )
    assert agreed.id.startswith(TRANSIENT_ID_PREFIX)
    with pytest.raises(SshPilotError):
        service.open_draft_test_connection(_draft_request(draft, "-oProxyCommand=x"))


def test_quick_connects_follow_the_current_mode(tmp_path):
    # ANT-2026-GDIFHT5Q: the mode was captured at daemon start, and a bare
    # destination never got the isolated stamp.
    repo, _root = _repo(tmp_path)
    repo._isolated = True        # as transition_ssh_config leaves it
    for data in (
        {"nickname": "box", "hostname": "box.example", "username": "alice",
         "protocol": "ssh"},
        {"nickname": "bare.example", "host": "bare.example", "protocol": "ssh"},
    ):
        record = repo.open_transient_connection(data)
        assert record.data.get("isolated_mode") is True, data


def test_a_recreated_public_directory_is_not_reused(tmp_path):
    # ANT-2026-A7UPUOEW: after cleanup the path was recreated by path, so
    # another user's 0777 directory of that name received the next config.
    import os
    import shutil
    import sys

    repo, _root = _repo(tmp_path)
    first = repo.open_transient_connection(
        {"nickname": "a", "hostname": "a.example", "protocol": "ssh"})
    directory = repo._transient._directory
    assert directory is not None
    shutil.rmtree(directory)
    os.mkdir(directory, 0o700)
    os.chmod(directory, 0o777)
    repo.open_transient_connection(
        {"nickname": "b", "hostname": "b.example", "protocol": "ssh"})
    if sys.platform != "win32":
        assert repo._transient._directory != directory
    assert first.id
