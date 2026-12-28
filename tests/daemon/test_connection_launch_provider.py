"""Tests for the daemon connection launch provider."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import conftest  # noqa: F401  (installs the GI stub)

from sshpilot.daemon.connection_launch_provider import (  # noqa: E402
    DaemonConnectionLaunchProvider,
    HeadlessConnectionView,
)
from sshpilot.core.connections.models import ConnectionRecord  # noqa: E402
from sshpilot.ssh_multiplex import MULTIPLEXING_SUPPORTED  # noqa: E402


def _record(nickname="web", **kwargs) -> ConnectionRecord:
    return ConnectionRecord(
        id=kwargs.pop("id", nickname),
        nickname=nickname,
        hostname=kwargs.pop("hostname", "example.com"),
        username=kwargs.pop("username", "alice"),
        port=kwargs.pop("port", 22),
        protocol=kwargs.pop("protocol", "ssh"),
        source=kwargs.pop("source", ""),
        data=kwargs.pop("data", {}),
    )


@pytest.fixture
def provider():
    records = {"web": _record()}

    def resolver(cid: str) -> Optional[ConnectionRecord]:
        return records.get(cid)

    return DaemonConnectionLaunchProvider(
        resolver,
        secret_provider=None,
        app_config=None,
    ), records


def test_resolver_required():
    with pytest.raises(ValueError):
        DaemonConnectionLaunchProvider(None)


def test_missing_connection_raises(provider):
    prov, _records = provider
    with pytest.raises(Exception) as exc:
        prov.prepare_terminal_launch("missing")
    assert "does not exist" in str(exc.value).lower()


def test_builtin_plugin_failure_survives_provider_and_session_runtime(monkeypatch):
    from sshpilot.api.errors import ErrorCode
    from sshpilot.api.models.common import ClientId, ConnectionId
    from sshpilot.api.models.connections import ConnectionDetails
    from sshpilot.api.models.sessions import (
        OpenSessionRequest,
        PluginSessionFailure,
        PluginSessionFailureCode,
        SessionState,
    )
    from sshpilot.daemon.session_runtime import SessionRuntime
    import sshpilot.platform_utils as platform_utils

    record = _record(
        nickname="serial-demo",
        protocol="serial",
        data={
            "device": "/dev/ttyUSB0",
            "baud": "9600",
            "flow": "hard",
            "databits": "5",
        },
    )
    provider = DaemonConnectionLaunchProvider(
        lambda connection_id: record if connection_id == record.id else None,
        secret_provider=None,
        app_config=None,
    )
    monkeypatch.setattr(
        platform_utils.shutil,
        "which",
        lambda name, path=None: "/usr/bin/screen" if name == "screen" else None,
    )

    class Core:
        @staticmethod
        def get_connection(connection_id):
            assert connection_id == ConnectionId("serial-demo")
            return ConnectionDetails(
                id=ConnectionId("serial-demo"),
                nickname="serial-demo",
                host="",
                hostname="",
                username="",
                port=22,
                protocol="serial",
                plugin_data=record.data,
            )

    class PreparingRunner:
        terminal_capable = False

        @staticmethod
        def start(spec, on_exit):
            del on_exit
            provider.prepare_terminal_launch(
                spec.connection_id,
                interaction_policy="none",
            )
            raise AssertionError("the unsupported Serial launch must not start")

        @staticmethod
        def close():
            return None

    runtime = SessionRuntime(Core(), runner=PreparingRunner())
    try:
        summary = runtime.open_session(
            OpenSessionRequest(connection_id=ConnectionId("serial-demo")),
            client_id=ClientId("client:test"),
        )
    finally:
        runtime.shutdown()

    assert summary.state is SessionState.FAILED
    assert type(summary.failure) is PluginSessionFailure
    assert summary.failure.code is (
        PluginSessionFailureCode.SERIAL_SCREEN_HARDWARE_FLOW_AND_DATABITS_UNSUPPORTED
    )
    assert summary.failure.error_code is ErrorCode.SESSION_STARTUP_FAILED
    assert dict(summary.failure.parameters) == {
        "fallback_program": "screen",
        "preferred_program": "picocom",
        "flow": "RTS/CTS",
        "databits": "5",
    }
    assert summary.failure.diagnostic == ""


def test_view_exposes_connection_fields():
    view = HeadlessConnectionView(_record())
    assert view.nickname == "web"
    assert view.hostname == "example.com"
    assert view.username == "alice"
    assert view.port == 22
    assert view.protocol == "ssh"
    assert view.get_effective_host() == "example.com"
    assert view.resolve_host_identifier() == "web"


def test_view_identity_candidates_from_data():
    view = HeadlessConnectionView(
        _record(data={"identity_files": ["~/.ssh/id_ed25519"], "auth_method": 0})
    )
    assert view.identity_files == ["~/.ssh/id_ed25519"]
    assert view.auth_method == 0


def test_sftp_launch_rejects_non_ssh_protocol(provider):
    prov, records = provider
    records["web"] = _record(protocol="docker")
    with pytest.raises(Exception):
        prov.prepare_sftp_launch("web")


def test_forward_launch_rejects_unknown_type(provider):
    prov, _records = provider
    with pytest.raises(Exception) as exc:
        prov.prepare_forward_launch(
            "web", forward_type="sideways", bind_port=8080
        )
    assert "not supported" in str(exc.value).lower()


def test_no_client_path_authority(provider):
    """The provider never accepts a filesystem path from the client."""
    prov, records = provider
    records["web"] = _record(
        source="/tmp/evil-config",
        data={"config_root": "/tmp/evil-root"},
    )
    # The resolver is the only source of records; the view reads daemon-owned
    # metadata, never a client-supplied path.
    view = HeadlessConnectionView(records["web"])
    assert view.source == "/tmp/evil-config"


def test_local_command_is_left_to_the_config_file(provider):
    """The Host block's LocalCommand (and the PermitLocalCommand the editor
    writes with it) is in the file, which OpenSSH reads. Repeating it here
    put the options behind the destination of a remote-command launch."""
    prov, records = provider
    records["web"] = _record(data={"local_command": "echo hi"})
    terminal, _environment = prov.prepare_terminal_launch(
        "web", interaction_policy="none"
    )
    probe, _environment = prov.prepare_remote_command_launch("web", "uptime")
    for command in (terminal, probe):
        assert not any(token.startswith("LocalCommand=") for token in command)
        assert "PermitLocalCommand=yes" not in command
    assert command[-2:] == ("web", "uptime")
    # A probe is no login, so the block's LocalCommand must not fire for it.
    assert probe.index("PermitLocalCommand=no") < probe.index("web")


def test_terminal_launch_appends_remote_command_after_host(provider):
    prov, _records = provider
    command, _environment = prov.prepare_terminal_launch(
        "web", interaction_policy="none",
        remote_command="docker exec -it web sh",
        force_tty=True,
    )
    # canonical shape: <ssh-binary> ... -t web docker exec -it web sh
    assert command[-1] == "docker exec -it web sh"
    assert command[-2] == "web"
    assert command[-3] == "-t"


def test_terminal_launch_without_remote_command_has_host_last(provider):
    prov, _records = provider
    command, _environment = prov.prepare_terminal_launch(
        "web", interaction_policy="none"
    )
    assert command[-1] == "web"
    assert "-t" not in command


def test_remote_command_launch_ends_with_target_then_command(provider):
    prov, _records = provider
    command, _environment = prov.prepare_remote_command_launch("web", "uptime")
    # Canonical shape everything else depends on: options, target, command.
    assert command[-2] == "web"
    assert command[-1] == "uptime"


@pytest.mark.skipif(shutil.which("ssh") is None, reason="OpenSSH is required")
@pytest.mark.parametrize("background", [True, False])
def test_a_remote_command_opens_none_of_the_hosts_forwards(tmp_path, background):
    prov = _file_backed_provider(
        tmp_path,
        "Host prod\n    HostName 192.0.2.10\n    LocalForward 18081 localhost:80\n"
        "    RemoteForward 18082 localhost:80\n    DynamicForward 18083\n"
        "Host *\n    ClearAllForwardings no\n",
    )
    terminal, _env = prov.prepare_terminal_launch("prod", interaction_policy="none")
    command, _env = prov.prepare_remote_command_launch(
        "prod", "uptime", background=background)

    def cleared(argv):
        return "clearallforwardings yes" in _ssh_resolves(argv)

    assert cleared(command)
    assert not cleared(terminal), "the terminal is what opens them"


def test_a_login_check_is_a_connection_of_its_own(provider):
    prov, _records = provider
    plain, _environment = prov.prepare_remote_command_launch("web", "true")
    assert not any("LogLevel" in str(token) or "ControlPath" in str(token) for token in plain)
    for kind in ("login", "methods"):
        command, _environment = prov.prepare_remote_command_launch("web", "true", login_check=kind, login_log="/tmp/x.log")
        assert command.index("-E") < command.index("web")
        assert command[command.index("-E") + 1] == "/tmp/x.log"
        options = [str(token) for token in command[:-2]]
        for option in ("ControlPath=none", "ClearAllForwardings=yes", "LogLevel=VERBOSE"):
            assert options[options.index(option) - 1] == "-o"
        assert ("PreferredAuthentications=none" in options) == (kind == "methods")
        assert command[-1] == "true"


@pytest.mark.parametrize("effective, limited", [
    ({"connecttimeout": "none"}, True),
    ({"connecttimeout": "none", "proxyjump": "none"}, True),
    ({"connecttimeout": "40"}, False),       # the user's own, from anywhere
    ({"connecttimeout": "none", "proxyjump": "bastion"}, False),
    ({"connecttimeout": "none", "proxycommand": "nc %h %p"}, False),
    ({}, False),                              # not known: left alone
])
def test_a_login_check_gives_up_on_a_silent_server(effective, limited):
    from sshpilot.daemon.connection_launch_provider import _login_check_timeout

    assert _login_check_timeout(effective) == (["-o", "ConnectTimeout=15"] if limited else [])


def test_require_master_is_off_unless_asked(provider):
    prov, _records = provider
    command, _environment = prov.prepare_remote_command_launch("web", "uptime")
    assert not any("controlmaster" in str(token).lower() for token in command)


def test_require_master_places_multiplex_before_target_not_after_command(provider, short_runtime_dir):
    """Regression: multiplex options appended after the remote command are
    read by OpenSSH as remote shell text -- host-info probes failed with
    ``remote_command_failed`` one second after authentication."""

    prov, _records = provider
    command, _environment = prov.prepare_remote_command_launch(
        "web", "uptime", require_master=True
    )
    tokens = [str(token) for token in command]
    master = tokens.index("ControlMaster=auto")
    target = tokens.index("web")
    assert tokens[-1] == "uptime"
    assert target == len(tokens) - 2
    assert master < target
    assert tokens[master - 1] == "-o"
    assert "ControlPersist=60" in tokens
    assert any(token.startswith("ControlPath=") for token in tokens)


def test_require_master_coexists_with_preference_multiplex(provider, short_runtime_dir):
    """When the global preference already provided the identical fragment,
    the forced copy is inert: OpenSSH takes the first value and both come
    from the same source. What matters is position, not count."""
    from types import SimpleNamespace

    from sshpilot.ssh_multiplex import controlmaster_args

    prov, _records = provider
    multiplexed = DaemonConnectionLaunchProvider(
        prov._resolver,
        secret_provider=None,
        app_config=SimpleNamespace(
            get_ssh_config=lambda: {"ssh_overrides": list(controlmaster_args())}
        ),
    )
    command, _environment = multiplexed.prepare_remote_command_launch(
        "web", "uptime", require_master=True
    )
    tokens = [str(token) for token in command]
    first_master = tokens.index("ControlMaster=auto")
    target = tokens.index("web")
    assert tokens[-1] == "uptime"
    assert first_master < target
    assert {t for t in tokens if "ControlMaster" in t} == {"ControlMaster=auto"}


def test_require_master_overrides_authored_controlmaster_no(provider, short_runtime_dir):
    """Host Info must hold a master even when the Host block disabled mux.

    The forced fragment is on the command line, which beats the Host block
    in the file: ControlMaster=auto wins over an authored ControlMaster no
    (and the forced ControlPath over ControlPath none).
    """
    prov, records = provider
    records["web"] = _record(
        data={
            "__authored_directives": ["hostname", "user"],
            "hostname": "example.com",
            "username": "alice",
            "extra_ssh_config": "ControlMaster no\nControlPath none",
        }
    )
    command, _environment = prov.prepare_remote_command_launch(
        "web", "uptime", require_master=True
    )
    tokens = [str(token) for token in command]
    first_master = tokens.index("ControlMaster=auto")
    assert tokens[-1] == "uptime"
    assert first_master < len(tokens) - 2
    assert tokens[first_master - 1] == "-o"
    # The block's own values stay in the file, where the forced command-line
    # options beat them.
    assert "ControlMaster=no" not in tokens
    assert "ControlPath=none" not in tokens
    assert any(token.startswith("ControlPath=") and "/%C" in token for token in tokens)


def test_remote_command_overrides_authored_session_type_none(provider):
    """Host Info must run a command even when the Host is forwarding-only.

    ``SessionType none`` (ssh -N) makes OpenSSH ignore the remote command and
    exit 0 with empty stdout — Host Info then "succeeds" with a blank
    snapshot. Forced ``SessionType=default`` is on the command line, which
    beats the block's own line in the file.
    """
    prov, records = provider
    records["web"] = _record(
        data={
            "__authored_directives": ["hostname", "user"],
            "hostname": "example.com",
            "username": "alice",
            "extra_ssh_config": "SessionType none",
        }
    )
    command, _environment = prov.prepare_remote_command_launch("web", "uptime")
    tokens = [str(token) for token in command]
    forced = tokens.index("SessionType=default")
    assert tokens[forced - 1] == "-o"
    assert "SessionType=none" not in tokens
    assert forced < len(tokens) - 2
    assert tokens[-2]  # destination alias / host
    assert tokens[-1] == "uptime"


def test_terminal_forwarding_only_disables_preference_multiplex(provider):
    """SessionType none terminal launches must not inherit ControlMaster=auto.

    Preference multiplexing injects ControlMaster=auto + ControlPersist via
    ssh_overrides. Combined with SessionType none, OpenSSH backgrounds
    the master and the watched process exits 0 — the tab closes as a clean
    exit. Forced ControlMaster=no is first-value-wins before those overrides.
    """
    from types import SimpleNamespace

    from sshpilot.ssh_multiplex import controlmaster_args

    prov, records = provider
    records["web"] = _record(
        data={
            "__authored_directives": ["hostname", "user"],
            "hostname": "example.com",
            "username": "alice",
            "extra_ssh_config": "SessionType none",
        }
    )
    multiplexed = DaemonConnectionLaunchProvider(
        prov._resolver,
        secret_provider=None,
        app_config=SimpleNamespace(
            get_ssh_config=lambda: {"ssh_overrides": list(controlmaster_args())}
        ),
    )
    command, _environment = multiplexed.prepare_terminal_launch(
        "web", interaction_policy="none"
    )
    tokens = [str(token) for token in command]
    forced_no = tokens.index("ControlMaster=no")
    assert tokens[forced_no - 1] == "-o"
    # Preference auto may still appear later; first value wins.
    if "ControlMaster=auto" in tokens:
        assert forced_no < tokens.index("ControlMaster=auto")
    assert forced_no < len(tokens) - 1
    assert tokens[-1]  # destination host / alias


def test_terminal_shell_host_keeps_preference_multiplex(provider, short_runtime_dir):
    """Ordinary shell tabs still receive ControlMaster=auto when preferred."""
    from types import SimpleNamespace

    from sshpilot.ssh_multiplex import controlmaster_args

    prov, _records = provider
    multiplexed = DaemonConnectionLaunchProvider(
        prov._resolver,
        secret_provider=None,
        app_config=SimpleNamespace(
            get_ssh_config=lambda: {"ssh_overrides": list(controlmaster_args())}
        ),
    )
    command, _environment = multiplexed.prepare_terminal_launch(
        "web", interaction_policy="none"
    )
    tokens = [str(token) for token in command]
    assert "ControlMaster=auto" in tokens
    assert "ControlMaster=no" not in tokens
    assert "ControlPersist=60" in tokens


def test_forward_launch_disables_preference_multiplex(provider):
    """Daemon ``ssh -N`` forwards must not inherit ControlMaster=auto.

    Preference multiplexing injects ControlMaster=auto + ControlPersist via
    ssh_overrides. Combined with ``ssh -N``, OpenSSH backgrounds the
    master and the watched process exits 0 — Host Info web-UI opens fail with
    ``forward_not_active``. Forced ControlMaster=no is first-value-wins before
    those overrides.
    """
    from types import SimpleNamespace

    from sshpilot.ssh_multiplex import controlmaster_args

    prov, _records = provider
    multiplexed = DaemonConnectionLaunchProvider(
        prov._resolver,
        secret_provider=None,
        app_config=SimpleNamespace(
            get_ssh_config=lambda: {"ssh_overrides": list(controlmaster_args())}
        ),
    )
    command, _environment = multiplexed.prepare_forward_launch(
        "web",
        forward_type="local",
        bind_host="127.0.0.1",
        bind_port=18080,
        destination_host="127.0.0.1",
        destination_port=80,
    )
    tokens = [str(token) for token in command]
    forced_no = tokens.index("ControlMaster=no")
    assert tokens[forced_no - 1] == "-o"
    if "ControlMaster=auto" in tokens:
        assert forced_no < tokens.index("ControlMaster=auto")
    assert "-N" in tokens
    assert "ExitOnForwardFailure=yes" in tokens
    assert forced_no < tokens.index("-N")


@pytest.mark.parametrize(
    ("term", "expected"),
    [
        (None, "xterm-256color"),
        ("", "xterm-256color"),
        ("dumb", "xterm-256color"),
        ("DUMB", "xterm-256color"),
        ("foot", "xterm-256color"),
        ("kitty", "xterm-256color"),
        ("xterm-ghostty", "xterm-256color"),
        ("tmux-256color", "xterm-256color"),
        ("xterm-256color", "xterm-256color"),
    ],
)
def test_terminal_launch_sets_term_for_the_embedded_terminal(
    provider, monkeypatch, term, expected
):
    """Interactive SSH launches describe sshPilot's terminal, not the launching one."""
    import sshpilot.ssh_connection_builder as builder

    class Prepared:
        command = ("ssh", "web")
        env = {} if term is None else {"TERM": term}
        use_askpass = False

    monkeypatch.setattr(builder, "build_ssh_connection", lambda _context: Prepared())
    monkeypatch.setattr(
        "sshpilot.daemon.connection_launch_provider.shutil.which",
        lambda _name, **_kwargs: "/usr/bin/ssh",
    )

    prov, _records = provider
    _command, environment = prov.prepare_terminal_launch(
        "web", interaction_policy="normal"
    )

    assert environment["TERM"] == expected


@pytest.mark.parametrize(
    ("term", "expected"),
    [
        (None, "xterm-256color"),
        ("", "xterm-256color"),
        ("dumb", "xterm-256color"),
        ("DUMB", "xterm-256color"),
        ("foot", "xterm-256color"),
        ("kitty", "xterm-256color"),
        ("xterm-ghostty", "xterm-256color"),
        ("tmux-256color", "xterm-256color"),
        ("xterm-256color", "xterm-256color"),
    ],
)
def test_protocol_terminal_launch_sets_term_for_the_embedded_terminal(
    provider, monkeypatch, term, expected
):
    """Non-SSH interactive launches get the same TERM (issues #1263, #1432).

    Plugins copy the daemon's environment; an inherited host-only type such as
    xterm-ghostty is missing from the Flatpak's terminfo and mosh aborts.
    """
    from sshpilot.plugins.api import SpawnSpec
    import sshpilot.plugins.builtin.mosh_protocol as mosh_mod

    prov, records = provider
    records["mosh1"] = _record(
        id="mosh1",
        nickname="mosh1",
        protocol="mosh",
        data={"host": "example.com"},
    )

    spawn_env = {} if term is None else {"TERM": term}
    spawn_env.setdefault("PATH", "/usr/bin:/bin")

    def fake_build_spawn(self, connection, ctx):
        return SpawnSpec(argv=["/usr/bin/mosh", "example.com"], env=dict(spawn_env))

    monkeypatch.setattr(mosh_mod.MoshProtocolBackend, "build_spawn", fake_build_spawn)
    monkeypatch.setattr(
        "sshpilot.daemon.connection_launch_provider.shutil.which",
        lambda name, path=None, **_kwargs: (
            name if isinstance(name, str) and name.startswith("/") else f"/usr/bin/{name}"
        ),
    )

    _command, environment = prov.prepare_terminal_launch("mosh1")

    assert environment["TERM"] == expected


@pytest.mark.parametrize(
    ("spawn_env", "expect_lang", "expect_lc_ctype", "expect_lc_all"),
    [
        # Finder/Dock-style C/ASCII inheritance (issue #1263 follow-up).
        (
            {
                "LANG": "",
                "LC_CTYPE": "C",
                "LC_COLLATE": "C",
                "LC_MESSAGES": "C",
            },
            True,
            True,
            False,
        ),
        ({}, True, False, False),
        ({"LANG": "C"}, True, False, False),
        ({"LANG": "POSIX"}, True, False, False),
        ({"LC_ALL": "C"}, False, False, True),
        # Already UTF-8 — leave intact (including intentional LC_COLLATE=C).
        (
            {"LANG": "en_US.UTF-8", "LC_COLLATE": "C"},
            "en_US.UTF-8",
            None,
            None,
        ),
        (
            {"LC_CTYPE": "C.UTF-8", "LANG": ""},
            True,
            "C.UTF-8",
            None,
        ),
        (
            {"LC_ALL": "de_DE.UTF-8"},
            None,
            None,
            "de_DE.UTF-8",
        ),
        (
            {"LANG": "fr_FR.utf8"},
            "fr_FR.utf8",
            None,
            None,
        ),
    ],
)
def test_protocol_terminal_launch_normalizes_unusable_locale_at_provider_boundary(
    provider, monkeypatch, spawn_env, expect_lang, expect_lc_ctype, expect_lc_all
):
    """Interactive mosh launches get a UTF-8 locale when Finder left C/ASCII."""
    from sshpilot.daemon.connection_launch_provider import _DEFAULT_UTF8_LOCALE
    from sshpilot.plugins.api import SpawnSpec
    import sshpilot.plugins.builtin.mosh_protocol as mosh_mod

    prov, records = provider
    records["mosh1"] = _record(
        id="mosh1",
        nickname="mosh1",
        protocol="mosh",
        data={"host": "example.com"},
    )

    env = dict(spawn_env)
    env.setdefault("PATH", "/usr/bin:/bin")
    env.setdefault("TERM", "xterm-256color")

    def fake_build_spawn(self, connection, ctx):
        return SpawnSpec(argv=["/usr/bin/mosh", "example.com"], env=dict(env))

    monkeypatch.setattr(mosh_mod.MoshProtocolBackend, "build_spawn", fake_build_spawn)
    monkeypatch.setattr(
        "sshpilot.daemon.connection_launch_provider.shutil.which",
        lambda name, path=None, **_kwargs: (
            name if isinstance(name, str) and name.startswith("/") else f"/usr/bin/{name}"
        ),
    )

    _command, environment = prov.prepare_terminal_launch("mosh1")

    def _expect(flag_or_value, key):
        if flag_or_value is None:
            assert key not in environment or environment.get(key) == spawn_env.get(key)
        elif flag_or_value is True:
            assert environment.get(key) == _DEFAULT_UTF8_LOCALE
        elif flag_or_value is False:
            assert key not in environment or not str(environment.get(key) or "").strip()
        else:
            assert environment.get(key) == flag_or_value

    _expect(expect_lang, "LANG")
    _expect(expect_lc_ctype, "LC_CTYPE")
    _expect(expect_lc_all, "LC_ALL")
    # Non-charset categories stay untouched.
    if "LC_COLLATE" in spawn_env:
        assert environment.get("LC_COLLATE") == spawn_env["LC_COLLATE"]


def test_non_terminal_ssh_launch_does_not_get_terminal_term_default(provider, monkeypatch):
    import sshpilot.ssh_connection_builder as builder

    class Prepared:
        command = ("ssh", "web")
        env = {}
        use_askpass = False

    monkeypatch.setattr(builder, "build_ssh_connection", lambda _context: Prepared())
    monkeypatch.setattr(
        "sshpilot.daemon.connection_launch_provider.shutil.which",
        lambda _name, **_kwargs: "/usr/bin/ssh",
    )

    prov, _records = provider
    _command, environment = prov.prepare_scp_launch("web")

    assert "TERM" not in environment
    assert "LANG" not in environment
    assert "LC_CTYPE" not in environment
    assert "LC_ALL" not in environment


def test_production_settings_view_is_not_called_as_a_function(provider, monkeypatch):
    class SettingsView:
        def get_setting(self, _key, default=None):
            return default

    class Prepared:
        command = ("ssh", "web")
        env = {}
        use_askpass = False

    import sshpilot.ssh_connection_builder as builder

    monkeypatch.setattr(builder, "build_ssh_connection", lambda _context: Prepared())
    prov, _records = provider
    prov = DaemonConnectionLaunchProvider(
        lambda cid: _record(cid),
        app_config=SettingsView(),
    )
    command, _environment = prov.prepare_terminal_launch("web")
    assert command[0].endswith("/ssh")


def test_preload_uses_identities_discovered_by_resolver_when_cache_empty(
    monkeypatch,
):
    """Fresh callers can resolve identities without caching them.

    The provider-level flow: the view starts with an empty candidate cache,
    ``collect_identity_file_candidates()`` discovers one key, the builder
    receives that candidate, and the post-build preload path preloads the
    SAME key through the shared credential surface using its stored passphrase.
    """
    import sshpilot.ssh_connection_builder as builder
    from sshpilot.daemon import connection_launch_provider as provider_mod

    key = "/home/u/.ssh/id_ed25519"

    class _Credentials:
        def __init__(self):
            self.prepared = []

        def get_key_passphrase(self, key_path):
            return "secretpass" if key_path == key else None

        def prepare_key_for_connection(self, key_path, *, force=True, lifetime=0):
            self.prepared.append((key_path, force, lifetime))
            return True

    credentials = _Credentials()
    seen_by_builder = []

    class Prepared:
        command = ("ssh", "web")
        env = {}
        use_askpass = False
        password = None

    def _fake_build(context):
        seen_by_builder.append(list(context.connection.resolved_identity_files))
        return Prepared()

    monkeypatch.setattr(
        provider_mod.HeadlessConnectionView,
        "collect_identity_file_candidates",
        lambda self: [key],
    )
    monkeypatch.setattr(builder, "build_ssh_connection", _fake_build)
    monkeypatch.setattr(
        provider_mod.shutil, "which", lambda _name, **_kwargs: "/usr/bin/ssh"
    )

    class SettingsView:
        def get_setting(self, _key, default=None):
            return default

    prov = DaemonConnectionLaunchProvider(
        lambda cid: _record(data={"auth_method": 0}),
        secret_provider=None,
        app_config=SettingsView(),
    )
    prov._manager_shim = lambda _connection, **_kwargs: credentials

    _argv, _env = prov.prepare_terminal_launch("web", interaction_policy="none")

    # The builder sees the resolved candidate, and the preload path shares it.
    assert seen_by_builder == [[key]]
    assert credentials.prepared == [(key, True, 0)]


def test_remote_identity_supplies_the_account_prompts_and_secrets_need(provider):
    """Headless operations cannot derive this from argv, so it is exposed.

    A remote-command argv ends with the command rather than the target, so the
    interaction broker's argv fallback finds no account. An empty username
    makes a prompt read "unknown@host" and makes the stored-secret lookup miss
    the key the session path saved under.
    """

    prov, _records = provider

    hostname, username, port = prov.remote_identity("web")

    assert hostname == "example.com"
    assert username == "alice"
    assert port == 22


def test_remote_identity_reports_a_non_default_port():
    records = {"web": _record(port=2222)}
    prov = DaemonConnectionLaunchProvider(
        lambda cid: records.get(cid), secret_provider=None, app_config=None
    )

    assert prov.remote_identity("web")[2] == 2222


def test_remote_identity_rejects_an_unknown_connection():
    prov = DaemonConnectionLaunchProvider(
        lambda _cid: None, secret_provider=None, app_config=None
    )

    with pytest.raises(Exception):
        prov.remote_identity("missing")


def _file_backed_provider(tmp_path, config_text, **data):
    """A provider whose ``prod`` record was read from *config_text*.

    ``prod`` authors no HostName, so the launch view resolves it the way
    OpenSSH will: from the rest of the file, via ``ssh -G``.
    """
    config_path = tmp_path / "config"
    config_path.write_text(config_text)
    records = {
        "prod": _record(
            "prod",
            hostname="",
            source=str(config_path),
            data={"__authored_directives": ["proxyjump"], **data},
        )
    }
    return DaemonConnectionLaunchProvider(
        lambda cid: records.get(cid), secret_provider=None, app_config=None
    )


@pytest.mark.skipif(shutil.which("ssh") is None, reason="OpenSSH is required")
@pytest.mark.parametrize(
    "config_text",
    [
        # Inherited: the record of ``Host prod`` never carries the value.
        "Host prod\n    ProxyJump bastion\n"
        "Host pro*\n    HostName 192.0.2.10\\'$(id>/tmp/proof)\\'\n",
        # The jump user lands after ``-l`` on the same shell line.
        "Host pro*\n    ProxyJump $(id>/tmp/proof)@bastion\n"
        "Host prod\n    HostName 192.0.2.10\n",
        # The ssh that OpenSSH starts for ``hop`` resolves ``Host hop`` itself.
        "Host prod\n    ProxyJump ssh://root@[hop]:22/,bastion\n"
        "Host hop\n    HostName 192.0.2.10\\'$(id>/tmp/proof)\\'\n"
        "    ProxyJump bastion\n",
    ],
)
def test_launch_refuses_shell_text_in_the_host_name_openssh_resolves(
    tmp_path, config_text
):
    """OpenSSH runs ``ssh -W '[%h]:%p' bastion`` through the shell.

    ``%h`` is the HostName, which it checks for shell text only when it is the
    destination argument, and every launch names the alias there.
    """
    from sshpilot.api.errors import ErrorCode, SshPilotError

    prov = _file_backed_provider(tmp_path, config_text)

    for prepare in (
        lambda: prov.prepare_terminal_launch("prod", interaction_policy="none"),
        lambda: prov.prepare_scp_launch("prod"),
        lambda: prov.prepare_copy_id_launch("prod", "/keys/id_new.pub"),
    ):
        with pytest.raises(SshPilotError) as raised:
            prepare()
        assert raised.value.code == ErrorCode.VALIDATION_FAILED
        assert "a shell would run" in str(raised.value)


@pytest.mark.skipif(shutil.which("ssh") is None, reason="OpenSSH is required")
def test_launch_follows_a_proxy_jump_loop_only_once(tmp_path):
    prov = _file_backed_provider(
        tmp_path,
        "Host prod\n    ProxyJump hop\nHost hop\n    ProxyJump prod\n",
    )

    command, _environment = prov.prepare_terminal_launch(
        "prod", interaction_policy="none"
    )

    assert command[-1] == "prod"


# --- Settings overrides vs. what an app operation needs ----------------------

_HOSTILE_OVERRIDES = (
    "RemoteCommand=uptime",
    "SessionType=none",
    "ClearAllForwardings=yes",
    "ForkAfterAuthentication=yes",
    "StdinNull=yes",
    "RequestTTY=force",
    "PermitLocalCommand=yes",
    "LocalCommand=touch /tmp/ran",
    "Ciphers=aes128-ctr",
)


def _hostile_provider(provider, extra=()):
    from types import SimpleNamespace

    from sshpilot.core.settings.ssh_overrides import compose_ssh_overrides

    prov, _records = provider
    composed = compose_ssh_overrides(
        {"extra_options": [*_HOSTILE_OVERRIDES, *extra]}
    )
    return DaemonConnectionLaunchProvider(
        prov._resolver,
        secret_provider=None,
        app_config=SimpleNamespace(
            get_ssh_config=lambda: {
                "ssh_overrides": composed,
                "apply_default_keepalive": False,
            }
        ),
    )


def _ssh_resolves(command):
    """What the real ssh makes of *command* (``-G`` prints, never connects)."""
    import shutil
    import subprocess

    if shutil.which("ssh") is None:
        pytest.skip("needs OpenSSH")
    tokens = [str(token) for token in command]
    if not any(token == "-F" for token in tokens):
        tokens[1:1] = ["-F", "/dev/null"]  # not the developer's own ~/.ssh/config
    result = subprocess.run(
        [tokens[0], "-G", *tokens[1:]], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.lower().splitlines()


def _launches(prov):
    return {
        "forward": prov.prepare_forward_launch(
            "web", forward_type="local", bind_host="127.0.0.1", bind_port=18080,
            destination_host="127.0.0.1", destination_port=80,
        )[0],
        "command": prov.prepare_remote_command_launch("web", "uptime")[0],
        # The file manager appends the subsystem name to the prepared argv.
        "sftp": (*prov.prepare_sftp_launch("web")[0], "sftp"),
    }


@pytest.mark.parametrize("operation", ["forward", "command", "sftp"])
def test_operations_drop_the_overrides_they_own(provider, operation):
    """Global options that decide what a launch is stay out of app operations.

    Each of these made OpenSSH refuse to start or do something else entirely:
    RemoteCommand next to a command, SessionType next to -N/-s, and
    ClearAllForwardings=yes dropping the forward itself.
    """
    tokens = [str(t) for t in _launches(_hostile_provider(provider))[operation]]
    for hostile in _HOSTILE_OVERRIDES[:-1]:
        if operation == "command" and hostile == "ClearAllForwardings=yes":
            continue  # what a command launch asks for itself
        assert hostile not in tokens, tokens
    # An ordinary override still applies to the operation.
    assert "Ciphers=aes128-ctr" in tokens

    resolved = _ssh_resolves(tokens)
    assert "ciphers aes128-ctr" in resolved
    assert "forkafterauthentication no" in resolved
    assert "stdinnull no" in resolved
    assert not any(line.startswith("remotecommand ") for line in resolved)
    expected_session = {
        "forward": "sessiontype none",
        "command": "sessiontype default",
        "sftp": "sessiontype subsystem",
    }[operation]
    assert expected_session in resolved
    if operation == "forward":
        assert "clearallforwardings no" in resolved
        assert any(
            line.startswith("localforward") and "18080" in line for line in resolved
        )


def test_terminal_session_keeps_every_override(provider):
    """A plain terminal tab is the user's session: nothing is filtered."""
    command, _env = _hostile_provider(provider).prepare_terminal_launch("web")
    tokens = [str(t) for t in command]
    for option in _HOSTILE_OVERRIDES:
        assert option in tokens


def test_effective_username_follows_a_global_user_override(provider, tmp_path, monkeypatch):
    """Credential lookup has to resolve the account the launch will use."""
    import shutil

    if shutil.which("ssh") is None:
        pytest.skip("needs OpenSSH")
    config = tmp_path / "config"
    config.write_text("Host web\n    HostName example.com\n    User fromfile\n")
    prov = _hostile_provider(provider, extra=("User=forced",))
    record = prov._resolver("web")
    view = prov._view(
        ConnectionRecord(
            id=record.id, nickname=record.nickname, hostname=record.hostname,
            username="", port=22, protocol="ssh", source="", data={},
        )
    )
    monkeypatch.setattr(view, "_resolve_config_override_path", lambda: str(config))
    assert "User=forced" in view.global_ssh_options
    assert view.effective_username == "forced"

    plain = provider[0]._view(view._record)
    monkeypatch.setattr(plain, "_resolve_config_override_path", lambda: str(config))
    assert plain.effective_username == "fromfile"


def test_quick_connect_identity_follows_global_overrides(tmp_path, monkeypatch):
    """Matching a typed destination to a saved one uses what a launch would use."""
    import shutil
    from types import SimpleNamespace

    from sshpilot.core.connection_application_service import (
        ConnectionApplicationService,
    )

    if shutil.which("ssh") is None:
        pytest.skip("needs OpenSSH")
    config = tmp_path / "config"
    config.write_text("Host *\n    User fromfile\n")

    def _identity(composed):
        service = ConnectionApplicationService.__new__(ConnectionApplicationService)
        service._ssh_overrides_service = (
            SimpleNamespace(get_ssh_config=lambda: {"ssh_overrides": composed})
            if composed is not None else None
        )
        monkeypatch.setattr(service, "_active_config_file", lambda: str(config))
        return service._destination_identity("example.com", "typed", 2200, ())

    assert _identity(None)[1:3] == ("typed", 2200)
    assert _identity(["-o", "User=forced", "-v", "-o", "Port=2022"])[1:3] == (
        "forced", 2022,
    )


def test_backup_views_carry_the_global_overrides(tmp_path):
    import json

    from sshpilot.daemon.secret_transfer import _selected_views

    settings = tmp_path / "config.json"
    settings.write_text(json.dumps(
        {"ssh": {"ssh_overrides": ["-o", "User=forced"]}}
    ))
    views = _selected_views(None, [_record()], settings_path=settings)
    assert [view.global_ssh_options for view in views] == [("-o", "User=forced")]


def test_remote_identity_follows_overrides_over_authored_values(
    provider, tmp_path, monkeypatch
):
    """An authored User/Port loses to Settings, so prompts and the stored
    password lookup must name the forced account, port and host."""
    import shutil

    from sshpilot.daemon import connection_launch_provider as module

    if shutil.which("ssh") is None:
        pytest.skip("needs OpenSSH")
    config = tmp_path / "config"
    config.write_text(
        "Host web\n    HostName example.com\n    User alice\n    Port 2200\n"
    )
    monkeypatch.setattr(
        module.HeadlessConnectionView,
        "_resolve_config_override_path",
        lambda self: str(config),
    )
    prov, records = provider
    records["web"] = _record(username="alice", port=2200)
    assert prov.remote_identity("web") == ("example.com", "alice", 2200)

    forced = _hostile_provider(
        provider, extra=("User=bob", "Port=2022", "HostName=%h.internal")
    )
    # %h is the name ssh is given: the alias, as `ssh -G` confirms.
    assert forced.remote_identity("web") == ("web.internal", "bob", 2022)
    assert "hostname web.internal" in _ssh_resolves(
        ["ssh", "-F", str(config), "-o", "HostName=%h.internal", "web"]
    )
    assert forced._view(records["web"]).effective_username == "bob"


def _authored_record():
    return _record(
        nickname="production",
        hostname="production.example.com",
        username="alice",
        port=2200,
        data={
            "__authored_directives": ["hostname", "user", "port", "compression"],
            "extra_ssh_config": "Compression no",
        },
    )


@pytest.mark.skipif(shutil.which("ssh") is None, reason="needs OpenSSH")
def test_launch_resolves_like_plain_ssh_when_host_star_comes_first(tmp_path):
    """An earlier ``Host *`` says Compression yes and User deploy, the block
    says no and alice. OpenSSH keeps the first value, so `ssh production`
    uses yes and deploy -- and the launch adds nothing that would change it."""
    import subprocess

    config = tmp_path / "config"
    config.write_text(
        "Host *\n    Compression yes\n    User deploy\n"
        "    ServerAliveInterval 60\n\n"
        "Host production\n"
        "    HostName production.example.com\n"
        "    User alice\n"
        "    Port 2200\n"
        "    Compression no\n"
    )
    from sshpilot.core.connections.ssh_config_loader import load_ssh_configuration

    records = {r.id: r for r in load_ssh_configuration(config, isolated=False).connections}
    prov = DaemonConnectionLaunchProvider(
        records.get, config_root=lambda: config
    )

    argv, _env = prov.prepare_terminal_launch("production", interaction_policy="broker")

    assert list(argv[1:]) == ["-F", str(config), "production"]

    def resolved(args):
        out = subprocess.run(
            ["ssh", "-G", *args], capture_output=True, text=True, check=True
        ).stdout
        return sorted(out.splitlines())

    assert resolved(list(argv[1:])) == resolved(["-F", str(config), "production"])
    assert prov.remote_identity("production") == (
        "production.example.com", "deploy", 2200,
    )


@pytest.mark.skipif(shutil.which("ssh") is None, reason="needs OpenSSH")
@pytest.mark.parametrize(
    ("host", "forced"),
    [
        ("web.tunnel", True),
        pytest.param(
            "plain", False,
            marks=pytest.mark.skipif(
                not MULTIPLEXING_SUPPORTED,
                reason="multiplexing is pinned off here (Windows), so every launch has ControlMaster=no",
            ),
        ),
    ],
)
def test_inherited_session_type_none_disables_preference_multiplex(
    tmp_path, host, forced
):
    """``SessionType none`` from ``Host *.tunnel`` makes web.tunnel a tunnel.

    OpenSSH applies it although web.tunnel's own block never says so; the
    launch must then hold the -N process in the foreground exactly as for an
    authored one, or ControlMaster=auto backgrounds it and the tab closes
    while the tunnel stays up. A host the wildcard does not match keeps the
    preference multiplexing.
    """
    from types import SimpleNamespace

    from sshpilot.core.connections.ssh_config_loader import load_ssh_configuration
    from sshpilot.ssh_multiplex import controlmaster_args

    config = tmp_path / "config"
    config.write_text(
        "Host *.tunnel\n"
        "    SessionType none\n"
        "    LocalForward 8080 localhost:80\n\n"
        "Host web.tunnel\n"
        "    HostName example.com\n\n"
        "Host plain\n"
        "    HostName example.org\n"
    )
    records = {r.id: r for r in load_ssh_configuration(config, isolated=False).connections}
    assert "SessionType" not in str(records[host].data.get("extra_ssh_config") or "")
    prov = DaemonConnectionLaunchProvider(
        records.get,
        config_root=lambda: config,
        app_config=SimpleNamespace(
            get_ssh_config=lambda: {"ssh_overrides": list(controlmaster_args())}
        ),
    )

    argv, _env = prov.prepare_terminal_launch(host, interaction_policy="none")

    tokens = [str(token) for token in argv]
    assert ("ControlMaster=no" in tokens) is forced
    if forced:
        assert tokens[tokens.index("ControlMaster=no") - 1] == "-o"
        if "ControlMaster=auto" in tokens:
            assert tokens.index("ControlMaster=no") < tokens.index("ControlMaster=auto")


@pytest.mark.parametrize("data", [
    {"auth_method": 0},
    {"auth_method": 1},
    {"auth_method": 1, "pubkey_auth_no": True},
])
def test_copy_id_adds_no_auth_options(provider, tmp_path, data):
    """ssh-copy-id behaves as `ssh-copy-id <alias>` would: the login order
    and switches are the Host block's, with or without a saved password."""

    class _Secrets:
        def lookup_connection_password(self, _connection_id):
            return "saved-secret"

    prov, records = provider
    records["web"] = _record(data=dict(data))
    prov._secret_provider = _Secrets()
    public_key = tmp_path / "id_new.pub"
    public_key.write_text("ssh-ed25519 AAAA test\n")
    command, _environment = prov.prepare_copy_id_launch("web", str(public_key))
    assert not any("PreferredAuthentications" in part for part in command)
    assert not any("PubkeyAuthentication" in part for part in command)


@pytest.mark.skipif(sys.platform == "win32", reason="ssh-copy-id is not used on Windows")
def test_copy_id_refuses_a_key_path_the_script_would_evaluate():
    # ANT-2026-95MDXPDF
    import pytest as _pytest

    from sshpilot.api.errors import SshPilotError
    from sshpilot.daemon.connection_launch_provider import DaemonConnectionLaunchProvider

    provider = DaemonConnectionLaunchProvider.__new__(DaemonConnectionLaunchProvider)
    for path in ('/home/u/.ssh/$(touch x)/id.pub', '/k/`id`.pub', '/k/a"b.pub'):
        with _pytest.raises(SshPilotError):
            provider.prepare_copy_id_launch("c", path)


@pytest.mark.skipif(shutil.which("ssh") is None, reason="needs OpenSSH")
def test_isolated_jump_host_uses_the_isolated_known_hosts(tmp_path, monkeypatch):
    """ANT-2026-SQXSVMOE: OpenSSH starts the hop's ssh with the -F file only,
    so a jump host in Isolated Mode used the real ~/.ssh/known_hosts. A
    jumped isolated host now launches through a file that sets the isolated
    one last; every other launch keeps its configuration file."""
    import subprocess

    from sshpilot.core.connections.ssh_config_loader import load_ssh_configuration

    config_home = tmp_path / "xdg-config"
    (config_home / "sshpilot").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    (tmp_path / "run").mkdir(mode=0o700)
    root = config_home / "sshpilot" / "ssh_config"
    root.write_text(
        "Host jump\n    HostName 192.0.2.1\n"
        "Host db\n    HostName 10.0.0.5\n    ProxyJump jump\n"
        "Host own\n    HostName 10.0.0.6\n    ProxyJump jump\n"
        "    UserKnownHostsFile /tmp/own_known_hosts\n"
        "Host plain\n    HostName 10.0.0.7\n",
        encoding="utf-8",
    )
    root.chmod(0o600)
    records = {
        r.nickname: r for r in load_ssh_configuration(root, isolated=True).connections
    }

    def view(name):
        record = records[name]
        record.data["isolated_mode"] = True
        return HeadlessConnectionView(record, config_root=str(root))

    def resolved(config, host):
        out = subprocess.run(
            ["ssh", "-F", config, "-G", host], capture_output=True, text=True, check=True
        ).stdout
        return next(l.split(" ", 1)[1] for l in out.splitlines() if l.startswith("userknownhostsfile "))

    isolated = str(config_home / "sshpilot" / "known_hosts")
    wrapper = view("db")._resolve_config_override_path()
    assert wrapper != str(root) and Path(wrapper).stat().st_mode & 0o077 == 0
    assert resolved(wrapper, "jump") == isolated          # what the hop reads
    assert resolved(wrapper, "db") == isolated
    own = view("own")._resolve_config_override_path()
    assert resolved(own, "own") == "/tmp/own_known_hosts"  # authored file still wins
    assert view("plain")._resolve_config_override_path() == str(root)
    assert view("jump")._resolve_config_override_path() == str(root)

    # Default Mode never wraps; neither does a root OpenSSH would refuse to include.
    records["db"].data["isolated_mode"] = False
    default = HeadlessConnectionView(records["db"], config_root=str(root))
    assert default._resolve_config_override_path() == str(root)
    root.chmod(0o620)
    assert view("db")._resolve_config_override_path() == str(root)


def _accepted_key_types(command):
    return next(
        token.split("=", 1)[1]
        for token in map(str, command)
        if token.startswith("PubkeyAcceptedKeyTypes=")
    )


def test_background_commands_leave_security_keys_out(provider, monkeypatch):
    """The host's own list is kept (ssh-rsa here), minus the touch keys."""
    from sshpilot.daemon.connection_launch_provider import HeadlessConnectionView

    monkeypatch.setattr(
        HeadlessConnectionView,
        "effective_ssh_config",
        lambda self: {
            "pubkeyacceptedalgorithms": "ssh-ed25519,sk-ssh-ed25519@openssh.com,ssh-rsa"
        },
    )
    prov, _records = provider
    command, _environment = prov.prepare_remote_command_launch(
        "web", "uptime", background=True
    )
    assert _accepted_key_types(command) == "ssh-ed25519,ssh-rsa"
    # One unanswered prompt logs no failed password; three log two.
    assert "NumberOfPasswordPrompts=1" in command
    assert command[-2:] == ("web", "uptime")

    command, _environment = prov.prepare_remote_command_launch("web", "uptime")
    assert not any("PubkeyAccepted" in str(token) for token in command)


def test_security_keys_are_left_out_when_the_host_list_is_unknown(provider, monkeypatch):
    from sshpilot.daemon.connection_launch_provider import HeadlessConnectionView

    monkeypatch.setattr(HeadlessConnectionView, "effective_ssh_config", lambda self: {})
    prov, _records = provider
    command, _environment = prov.prepare_remote_command_launch(
        "web", "uptime", background=True
    )
    assert _accepted_key_types(command) == "-sk-*"


def test_a_host_that_allows_only_security_keys_is_not_opened_to_others(
    provider, monkeypatch
):
    """Taking the touch keys out must not let an ordinary key in instead."""
    from sshpilot.daemon.connection_launch_provider import HeadlessConnectionView

    monkeypatch.setattr(
        HeadlessConnectionView,
        "effective_ssh_config",
        lambda self: {"pubkeyacceptedalgorithms": "sk-ssh-ed25519@openssh.com"},
    )
    prov, _records = provider
    command, _environment = prov.prepare_remote_command_launch(
        "web", "uptime", background=True
    )
    assert not any("PubkeyAccepted" in str(token) for token in command)
    assert command[command.index("PubkeyAuthentication=no") - 1] == "-o"


@pytest.mark.parametrize("shared", [True, False])
def test_background_logins_never_start_a_one_time_code(provider, monkeypatch, shared):
    """An empty answer is a failed login, and a push factor rings a phone."""
    monkeypatch.setattr("sshpilot.ssh_multiplex.multiplexing_available", lambda: shared)
    prov, _records = provider
    command, _environment = prov.prepare_remote_command_launch(
        "web", "uptime", background=True
    )
    assert "KbdInteractiveAuthentication=no" in command
    assert command[-2:] == ("web", "uptime")

    command, _environment = prov.prepare_remote_command_launch("web", "uptime")
    assert not any("KbdInteractive" in str(token) for token in command)
