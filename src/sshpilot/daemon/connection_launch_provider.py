"""Daemon connection launch provider.

The core ``ConnectionApplicationService`` delegates launch preparation to an
injected launch provider; this module is the daemon's implementation. It
resolves connections through a headless ``ConnectionRecord`` resolver and
uses the shared OpenSSH/plugin launch builders with daemon-owned settings and
credential seams.

The provider never receives a filesystem path from the client; the record's
``source``/``config_root`` fields (daemon-owned persistence metadata) feed the
daemon launch view so OpenSSH resolves the correct root config.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

from ..api.errors import ErrorCode, SshPilotError
from ..api.models.common import validate_ssh_hostname
from ..api.models.connections import ConnectionId
from ..api.models.sessions import (
    PluginSessionFailure,
    SessionFailure,
    SessionFailureCode,
)
from ..core.connections.models import ConnectionRecord
from ..core.connections.transient import is_transient_connection_id

logger = logging.getLogger(__name__)

# Distinct hosts one launch may reach through ProxyJump, nested hops included.
_MAX_JUMP_HOSTS = 16

# Finder/Dock launches often inherit C/ASCII locales. Prefer a native UTF-8
# locale that is present on the host: macOS ships en_US.UTF-8; Linux CI and
# most distros expose C.UTF-8 (issue #1263).
_DEFAULT_UTF8_LOCALE = "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"


def _locale_name_is_utf8(name: str) -> bool:
    """True when a locale name advertises a UTF-8 codeset."""
    normalized = str(name or "").strip().upper().replace("-", "").replace("_", "")
    return "UTF8" in normalized


def _ensure_utf8_locale(
    environment: Dict[str, str],
    *,
    default: str = _DEFAULT_UTF8_LOCALE,
) -> None:
    """Ensure interactive children see a UTF-8 native locale.

    Mosh (and other UTF-8-only clients) call ``nl_langinfo(CODESET)`` after
    ``setlocale(LC_ALL, "")``. POSIX precedence is LC_ALL > LC_CTYPE > LANG, so
    a bare ``LANG=*.UTF-8`` does not help when ``LC_CTYPE=C`` is set — the
    pattern seen when sshPilot is started from Finder/Dock on macOS.
    """
    lc_all = str(environment.get("LC_ALL") or "").strip()
    lc_ctype = str(environment.get("LC_CTYPE") or "").strip()
    lang = str(environment.get("LANG") or "").strip()

    if lc_all:
        if _locale_name_is_utf8(lc_all):
            return
        environment["LC_ALL"] = default
        return

    if lc_ctype:
        if _locale_name_is_utf8(lc_ctype):
            if not lang:
                environment["LANG"] = default
            return
        environment["LC_CTYPE"] = default
        if not lang or not _locale_name_is_utf8(lang):
            environment["LANG"] = default
        return

    if lang and _locale_name_is_utf8(lang):
        return
    environment["LANG"] = default


class _PluginSessionLaunchError(SshPilotError):
    """Carry one plugin launch failure to SessionRuntime.

    A built-in plugin gives a ``PluginSessionFailure``, whose wording the
    frontend owns. A third-party plugin has only its own message, carried as
    the opaque diagnostic of a plain ``SessionFailure``.
    """

    def __init__(
        self,
        failure: Union[PluginSessionFailure, SessionFailure],
        *,
        connection_id: ConnectionId,
    ) -> None:
        if type(failure) not in (PluginSessionFailure, SessionFailure):
            raise TypeError("a session failure is required")
        super().__init__(
            failure.error_code,
            failure.diagnostic or failure.code.value,
            connection_id=connection_id,
        )
        self.session_failure = failure


def _string(value: Any) -> str:
    return str(value or "").strip()


def _proxy_jump_host(hop: str) -> str:
    """The host of one ``[ssh://][user@]host[:port][/]`` ProxyJump hop."""
    host = hop.strip().removeprefix("ssh://").rstrip("/").rpartition("@")[2]
    if host.startswith("["):
        return host[1:].partition("]")[0]
    return host.partition(":")[0]


_UNSAFE_WRAPPED_PATH_CHARS = frozenset('*?[]%"\\\n\r')


def isolated_jump_launch_config(declaring: str) -> Optional[str]:
    """A generated ``-F`` file for an Isolated Mode launch through a jump host.

    It includes *declaring* and then, last, sets the isolated
    ``UserKnownHostsFile`` for every host -- the hop's ``ssh`` reads it too.
    Being last, a ``UserKnownHostsFile`` the configuration sets itself still
    wins. ``None`` (launch with *declaring* as before) when the file cannot
    be written or OpenSSH would refuse to include *declaring*: it checks the
    owner and mode of included files, never of the ``-F`` file itself.
    """
    try:
        import hashlib
        import stat as stat_module
        import tempfile
        from pathlib import Path

        from ..platform.paths import known_hosts_path_for
        from .lifecycle import ensure_private_runtime_directory
        from .runtime_cleanup import resolve_runtime_directory

        declaring = os.path.abspath(declaring)
        known_hosts = str(known_hosts_path_for(True))
        if any(
            ch in _UNSAFE_WRAPPED_PATH_CHARS for ch in declaring + known_hosts
        ):
            return None
        info = os.stat(declaring)
        if hasattr(os, "getuid") and info.st_uid not in (os.getuid(), 0):
            return None
        if stat_module.S_IMODE(info.st_mode) & 0o022:
            return None
        def ssh_config_token(value: str) -> str:
            # Quotes and backslashes were refused above, so double quotes
            # alone keep a path with spaces one argument for OpenSSH.
            if value[:1] in "#=" or any(c.isspace() or c == "'" for c in value):
                return f'"{value}"'
            return value

        content = (
            "# Generated by sshpilotd for Isolated Mode launches through a\n"
            "# jump host. Do not edit.\n"
            f"Include {ssh_config_token(declaring)}\n"
            "\n"
            "Host *\n"
            f"    UserKnownHostsFile {ssh_config_token(known_hosts)}\n"
        )
        base = resolve_runtime_directory()
        ensure_private_runtime_directory(base)
        folder = base / "isolated-launch"
        ensure_private_runtime_directory(folder)
        name = hashlib.sha256(declaring.encode("utf-8")).hexdigest()[:16]
        target = folder / f"{name}.conf"
        try:
            if target.read_text(encoding="utf-8") == content:
                return str(target)
        except OSError:
            pass
        fd, temp = tempfile.mkstemp(dir=str(folder), prefix=".launch-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            os.replace(temp, target)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise
        return str(target)
    except Exception:
        logger.warning(
            "Could not write the Isolated Mode jump-host configuration; "
            "the jump host uses the default known_hosts",
            exc_info=True,
        )
        return None


class HeadlessConnectionView:
    """Headless compatibility view over a ``ConnectionRecord``.

    Exposes only the attributes and pure helpers the legacy launch machinery
    reads (``ssh_connection_builder`` + plugin registry). It never persists
    state and never touches the filesystem beyond existing config lookups.
    """

    def __init__(
        self,
        record: ConnectionRecord,
        *,
        manager: Optional[Any] = None,
        config_root: Optional[Any] = None,
    ) -> None:
        self._record = record
        self._manager = manager
        #: The SSH configuration root the daemon loaded this record from.
        #: Decides which file (if any) a launch names with ``-F``.
        self.config_root: str = _string(config_root)
        self._effective_config: Optional[Dict[str, Any]] = None
        # The -F file a launch uses, and what ``ssh -G`` resolved through the
        # declaring file (Isolated Mode only), worked out once per view.
        self._jump_wrapper: Optional[Tuple[str, str]] = None
        self._declaring_effective: Optional[Dict[str, Any]] = None
        self._configured_directives: Optional[Dict[str, Any]] = None
        #: The composed Settings ▸ SSH Options fragment, set by the launch
        #: provider. Effective-config queries pass it on so they resolve what
        #: the launch will use (an overridden User decides which stored
        #: password matches).
        self.global_ssh_options: Tuple[str, ...] = ()
        self.data = dict(record.data or {})
        self._status = None
        self.is_connected = False
        self.resolved_identity_files: List[str] = []
        # IdentityAgent policy is daemon-loaded SSH configuration, not frontend
        # mutation: ``none`` disables agent usage; any other non-empty value is
        # a custom agent socket/directive.
        identity_agent = _string(self.data.get("identity_agent"))
        if identity_agent.lower() == "none":
            self.identity_agent_disabled = True
            self.identity_agent_directive = ""
        else:
            self.identity_agent_disabled = False
            self.identity_agent_directive = identity_agent
        self._password: Optional[str] = None
        self._effective_username: Optional[str] = None

    # -- plain attribute passthrough ----------------------------------------

    @property
    def id(self) -> str:
        return self._record.id

    @property
    def nickname(self) -> str:
        return self._record.nickname

    @property
    def host(self) -> str:
        return _string(self._record.host) or self._record.nickname

    @property
    def hostname(self) -> str:
        return _string(self._record.hostname)

    @property
    def username(self) -> str:
        return _string(self._record.username)

    @property
    def effective_username(self) -> str:
        """The account OpenSSH resolves for this host.

        Equals :attr:`username` whenever the Host block authored ``User`` and
        Settings ▸ SSH Options do not force another one. Otherwise the account
        is inherited — from a global block or from OpenSSH's own local-user
        default — or overridden, and only ``ssh -G`` knows it. Secret
        lookup and user-facing labels must use this, never the authored value,
        which is empty in exactly that case.

        Resolved once per view; failures fall back to the authored value rather
        than guessing a local username.
        """
        if self._effective_username is not None:
            return self._effective_username
        from ..core.settings.ssh_overrides import forced_option

        resolved = self.username
        forced = forced_option(self.global_ssh_options, "user")
        # A host declared in the configuration is resolved by OpenSSH even
        # when its block sets User: an earlier ``Host *`` may set it first.
        if forced or not resolved or self._declared_in_config():
            effective = self.effective_ssh_config()
            if effective:
                resolved = _string(effective.get("user")) or (
                    self.username if forced else ""
                )
            elif forced or not resolved:
                resolved = self.username if forced else ""
        self._effective_username = resolved
        return resolved

    def _declared_in_config(self) -> bool:
        """Whether this record was loaded from an SSH configuration file.

        Only then does ``ssh -G <alias>`` describe it. A record from anywhere
        else (a test, another store) has just its saved values, and resolving
        its name would report OpenSSH's defaults for an unknown host.
        """
        source = self.source
        return bool(source) and os.path.isfile(
            os.path.abspath(os.path.expanduser(os.path.expandvars(source)))
        )

    def effective_ssh_config(self) -> Dict[str, Any]:
        """What OpenSSH resolves for this host in a launch (``ssh -G``).

        Uses the configuration file a launch uses and Settings ▸ SSH Options,
        so every value is the one the session gets, wherever it comes from:
        the Host block, a ``Host *`` or ``Match`` block, an included file, the
        system configuration, or OpenSSH's own default. Resolved once per
        view; empty when ``ssh -G`` cannot run.
        """
        if self._effective_config is None:
            resolved: Dict[str, Any] = {}
            host_label = self.resolve_host_identifier() or self.get_effective_host()
            if host_label:
                try:
                    from ..core.ssh_config_effective import get_effective_ssh_config

                    config_file = self._resolve_config_override_path()
                    if (
                        self._declaring_effective is not None
                        and config_file == self._declaring_config_path()
                    ):
                        # Same file the Isolated Mode jump check just read.
                        resolved = dict(self._declaring_effective)
                    else:
                        resolved = dict(
                            get_effective_ssh_config(
                                host_label,
                                config_file=config_file,
                                overrides=self.global_ssh_options,
                            )
                        )
                except Exception:
                    logger.debug("Could not resolve effective config", exc_info=True)
            self._effective_config = resolved
        return self._effective_config

    def configured_ssh_directives(self) -> Dict[str, Any]:
        """The first configuration line that sets each option for this host.

        Read from the files a launch makes OpenSSH read: the ``-F`` file, or
        ``~/.ssh/config`` and then the system-wide file when there is no
        ``-F``. Needed where ``ssh -G`` is ambiguous: it prints an explicit
        ``ServerAliveInterval 0`` exactly like an unset one. Resolved once per
        view; empty when nothing can be read.
        """
        if self._configured_directives is None:
            found: Dict[str, Any] = {}
            host_label = self.resolve_host_identifier() or self.get_effective_host()
            if host_label:
                try:
                    from ..core.ssh_config_effective import (
                        launch_configured_directives,
                    )

                    found = launch_configured_directives(
                        host_label,
                        self._resolve_config_override_path(),
                        self.effective_ssh_config(),
                    )
                except Exception:
                    logger.debug("Could not read configured directives", exc_info=True)
            self._configured_directives = found
        return self._configured_directives

    def effective_destination(self) -> Tuple[str, str, int]:
        """``(hostname, username, port)`` the launch will really use.

        All three come from OpenSSH's own resolution, so a ``HostName`` or
        ``Port`` inherited from a ``Host *`` block is reported as used. The
        saved values stand in only when ``ssh -G`` cannot run.
        """
        from ..core.settings.ssh_overrides import forced_destination

        hostname = _string(
            self.hostname or self.get_effective_host() or self.host
        )
        hostname, _user, port = forced_destination(
            self.global_ssh_options,
            hostname=hostname,
            username="",
            port=self.port,
            alias=_string(self.resolve_host_identifier()) or None,
        )
        effective = self.effective_ssh_config() if self._declared_in_config() else {}
        if effective:
            hostname = _string(effective.get("hostname")) or hostname
            try:
                resolved_port = int(_string(effective.get("port")))
                if 1 <= resolved_port <= 65535:
                    port = resolved_port
            except (TypeError, ValueError):
                pass
        return hostname, _string(self.effective_username), port

    @property
    def port(self) -> int:
        try:
            return int(self._record.port)
        except (TypeError, ValueError):
            return 22

    @property
    def protocol(self) -> str:
        return _string(self._record.protocol) or "ssh"

    @property
    def source(self) -> str:
        return _string(self._record.source) or _string(self.data.get("source"))

    @property
    def generation(self) -> int:
        return int(getattr(self._record, "generation", 0) or 0)

    @property
    def auth_method(self) -> int:
        try:
            return int(self.data.get("auth_method", 0) or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def authentication_method(self) -> Any:
        raw = self.auth_method
        return 1 if raw == 1 else 0

    @property
    def keyfile(self) -> str:
        return _string(self.data.get("keyfile"))

    @property
    def key_select_mode(self) -> int:
        try:
            return int(self.data.get("key_select_mode", 0) or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def identity_files(self) -> List[str]:
        raw = self.data.get("identity_files") or ()
        if isinstance(raw, str):
            return [f.strip() for f in raw.splitlines() if f.strip()]
        return [str(f) for f in raw if f]

    @property
    def local_command(self) -> str:
        return _string(self.data.get("local_command"))

    @property
    def password(self) -> Optional[str]:
        return self._password

    @password.setter
    def password(self, value: Optional[str]) -> None:
        self._password = value

    # -- pure helpers used by the launch machinery --------------------------

    def get_effective_host(self) -> str:
        if self.hostname:
            return self.hostname
        if self.host:
            return self.host
        return self.nickname

    def resolve_host_identifier(self) -> str:
        candidates: List[str] = []
        tokens = self.data.get("__host_tokens")
        if isinstance(tokens, (list, tuple)):
            for token in tokens:
                token_str = _string(token)
                if not token_str or token_str.startswith("!"):
                    continue
                if any(ch in token_str for ch in ("*", "?")):
                    continue
                candidates.append(token_str)
        for key in ("host", "nickname", "hostname"):
            value = _string(self.data.get(key))
            if value:
                candidates.append(value)
        for attr in ("host", "nickname", "hostname"):
            value = _string(getattr(self, attr, ""))
            if value:
                candidates.append(value)
        for candidate in candidates:
            if candidate:
                return candidate
        return ""

    def _resolve_config_override_path(self) -> Optional[str]:
        """The file a launch names with ``-F``, or ``None`` for no ``-F``.

        The declaring configuration (see :meth:`_declaring_config_path`),
        except for an Isolated Mode host reached through a jump host: OpenSSH
        starts the hop's ``ssh`` with the ``-F`` file only, none of the
        parent's ``-o`` options, so the hop checked and saved its key in the
        user's real ``~/.ssh/known_hosts``. That launch uses a generated file
        that includes the declaring one and then sets the isolated
        ``UserKnownHostsFile`` (see :func:`isolated_jump_launch_config`).
        Every other launch is unchanged.
        """
        path = self._declaring_config_path()
        if not path:
            return path
        if self._jump_wrapper is None or self._jump_wrapper[0] != path:
            wrapper = ""
            if self._isolated_with_jump_host(path):
                wrapper = isolated_jump_launch_config(path) or ""
            self._jump_wrapper = (path, wrapper)
        return self._jump_wrapper[1] or path

    def _isolated_with_jump_host(self, declaring: str) -> bool:
        """Whether this is an Isolated Mode host OpenSSH reaches via ProxyJump."""
        from ..ssh_connection_builder import _connection_is_isolated

        if not _connection_is_isolated(self):
            return False
        host_label = self.resolve_host_identifier() or self.get_effective_host()
        if not host_label:
            return False
        try:
            from ..core.ssh_config_effective import get_effective_ssh_config

            self._declaring_effective = dict(
                get_effective_ssh_config(
                    host_label,
                    config_file=declaring,
                    overrides=self.global_ssh_options,
                )
            )
        except Exception:
            logger.debug("Could not resolve effective config", exc_info=True)
            return False
        jump = self._declaring_effective.get("proxyjump")
        if isinstance(jump, list):
            jump = jump[0] if jump else ""
        return bool(jump) and str(jump).strip().lower() != "none"

    def _declaring_config_path(self) -> Optional[str]:
        """The configuration the host resolves through, or ``None`` for no ``-F``.

        A saved host resolves through the configuration root it was loaded
        from, so the root's ``Host *`` and ``Match`` blocks apply even when
        the host is declared in an included file -- and through no ``-F`` at
        all when that root is ``~/.ssh/config``, exactly like ``ssh host`` in
        a terminal (see ``launch_config_file``). A typed, unsaved target has
        a private file of its own and always uses it.
        """
        def _existing(path: str) -> Optional[str]:
            if not path:
                return None
            expanded = os.path.abspath(os.path.expanduser(os.path.expandvars(path)))
            return expanded if os.path.exists(expanded) else None

        source = _existing(self.source)
        root = self.config_root or _string(self.data.get("config_root"))
        if root and not is_transient_connection_id(self.id):
            from ..core.ssh_config_effective import launch_config_file

            return launch_config_file(root, source)
        return source

    def collect_identity_file_candidates(
        self,
        effective_cfg: Optional[Dict[str, Union[str, List[str]]]] = None,
    ) -> List[str]:
        candidates: List[str] = []
        seen = set()

        def _add(path: str) -> None:
            if not path:
                return
            expanded = os.path.expanduser(path)
            if os.path.isfile(expanded) and expanded not in seen:
                candidates.append(expanded)
                seen.add(expanded)

        key_mode = self.key_select_mode
        keyfile_value = self.keyfile
        if keyfile_value.lower().startswith("select key file"):
            keyfile_value = ""
        if key_mode in (1, 2):
            _add(keyfile_value)
            return candidates

        if effective_cfg is None:
            host_label = self.resolve_host_identifier() or self.get_effective_host()
            if host_label:
                try:
                    from ..core.ssh_config_effective import get_effective_ssh_config

                    config_override = self._resolve_config_override_path()
                    effective_cfg = get_effective_ssh_config(
                        host_label,
                        config_file=config_override or None,
                        overrides=self.global_ssh_options,
                    )
                except Exception:
                    effective_cfg = {}
            else:
                effective_cfg = {}

        cfg = effective_cfg or {}
        cfg_ids = cfg.get("identityfile")
        if isinstance(cfg_ids, list):
            for value in cfg_ids:
                _add(str(value))
        elif isinstance(cfg_ids, str):
            _add(cfg_ids)
        _add(keyfile_value)
        return candidates

    # -- best-effort preload (mirrors classic VTE; never raises) ------------

    def _preload_keys_into_agent(
        self,
        app_config=None,
        credential_lookup=None,
    ) -> None:
        """Best-effort keyring-gated agent preload; never aborts launch.

        Restored daemon-owned policy: only keys whose passphrase is already
        stored are force-added to ssh-agent, and only when the app setting
        enables preloading and the host's IdentityAgent policy allows it.
        Mirrors the retired frontend ``ConnectionManager`` gates.
        """
        try:
            # Which methods ssh tries is the Host block's business; like
            # resolve_native_auth, nothing here depends on the login order.
            if self.identity_agent_disabled:
                return
            if _string(self.identity_agent_directive):
                return

            preload_enabled = True
            lifetime = 0
            if app_config is not None:
                try:
                    getter = getattr(app_config, "get_setting", None)
                    if callable(getter):
                        preload_enabled = bool(
                            getter("ssh.agent_preload_keys", True)
                        )
                        lifetime = getter("ssh.agent_preload_lifetime", 0)
                except Exception:
                    pass
            if not preload_enabled:
                return
            try:
                lifetime = int(lifetime)
            except (TypeError, ValueError):
                lifetime = 0
            if lifetime < 0:
                lifetime = 0

            candidates = list(self.resolved_identity_files or [])
            if not candidates:
                candidates = list(self.collect_identity_file_candidates() or [])
                # Share the candidate set with the auth resolver / preload path.
                self.resolved_identity_files = candidates
            if not candidates:
                return

            from ..askpass_utils import ensure_key_in_agent

            for key_path in candidates:
                try:
                    passphrase = None
                    if credential_lookup is not None:
                        getter = getattr(
                            credential_lookup, "get_key_passphrase", None
                        )
                        if callable(getter):
                            passphrase = getter(key_path)
                        if not passphrase:
                            alt = getattr(
                                credential_lookup, "lookup_key_passphrase", None
                            )
                            if callable(alt):
                                passphrase = alt(key_path)
                    if not passphrase:
                        # No stored passphrase -> never silently add the key.
                        continue
                    preparer = (
                        getattr(
                            credential_lookup, "prepare_key_for_connection", None
                        )
                        if credential_lookup is not None
                        else None
                    )
                    if callable(preparer):
                        preparer(key_path, force=True, lifetime=lifetime)
                    else:
                        ensure_key_in_agent(key_path, force=True, lifetime=lifetime)
                except Exception:
                    continue
        except Exception:
            return


#: Seconds a login check waits for a server that sends nothing.
LOGIN_CHECK_CONNECT_TIMEOUT = 15


def _login_check_timeout(effective: Mapping[str, Any]) -> List[str]:
    """``ConnectTimeout`` for a login check whose configuration sets none.

    OpenSSH counts it up to the server's first words, so before any question.
    Not through a jump host or a proxy command: there the time also covers
    the jump host's own login, and with it a password being typed.
    """
    if str(effective.get("connecttimeout") or "") not in {"none", "0"}:
        return []
    if any(
        str(effective.get(key) or "none").lower() != "none"
        for key in ("proxyjump", "proxycommand")
    ):
        return []
    return ["-o", f"ConnectTimeout={LOGIN_CHECK_CONNECT_TIMEOUT}"]


def _without_security_keys(effective: Mapping[str, Any]) -> List[str]:
    """The ``-o`` fragment that keeps ``sk-`` keys out of one launch.

    A command-line value replaces the configured one, so it is the host's own
    resolved list minus those types; ``-sk-*`` (OpenSSH's defaults minus them)
    only when that list is unknown. A host that allows nothing but security
    keys gets no public-key login at all: an empty list cannot be written, and
    the defaults would let in keys the host excludes. A live master still
    serves such a launch. The option's older name is used because every
    OpenSSH accepts it; ``PubkeyAcceptedAlgorithms`` needs 8.5.
    """
    configured = effective.get("pubkeyacceptedalgorithms") or effective.get(
        "pubkeyacceptedkeytypes"
    )
    names = [name for name in str(configured or "").split(",") if name]
    if not names:
        return ["-o", "PubkeyAcceptedKeyTypes=-sk-*"]
    kept = [name for name in names if not name.startswith("sk-")]
    if not kept:
        return ["-o", "PubkeyAuthentication=no"]
    return ["-o", "PubkeyAcceptedKeyTypes=" + ",".join(kept)]


class DaemonConnectionLaunchProvider:
    """Launch contract implementation for the daemon process owner."""

    def __init__(
        self,
        resolver: Callable[[ConnectionId], Optional[ConnectionRecord]],
        *,
        secret_provider: Any = None,
        app_config: Any = None,
        headless_settings: Any = None,
        identity_env: Optional[Callable[[Dict[str, str]], Dict[str, str]]] = None,
        config_root: Optional[Callable[[], Any]] = None,
    ) -> None:
        if resolver is None:
            raise ValueError("a connection resolver is required")
        self._resolver = resolver
        # The SSH root the daemon repository loads; None for compositions
        # (tests) without one, which resolve each host from its own file.
        self._config_root = config_root
        self._secret_provider = secret_provider
        self._app_config_view = app_config
        self._headless_settings = headless_settings
        # Daemon-owned identity seam: applies the selected provider's agent
        # environment (effective ``SSH_AUTH_SOCK``) to every spawned OpenSSH
        # command.  Optional so legacy tests/compositions keep working.
        self._identity_env = identity_env

    def _apply_identity_env(self, environment: Dict[str, str]) -> Dict[str, str]:
        if self._identity_env is None:
            return environment
        try:
            return self._identity_env(environment)
        except Exception:
            logger.debug("identity agent environment unavailable", exc_info=True)
            return environment

    def _resolve(self, connection_id: ConnectionId) -> ConnectionRecord:
        record = self._resolver(connection_id)
        if record is None:
            raise SshPilotError(
                ErrorCode.CONNECTION_NOT_FOUND,
                "The requested connection does not exist",
                connection_id=connection_id,
            )
        return record

    def _manager_shim(
        self, connection: HeadlessConnectionView, *, lookup_secrets: bool = True
    ) -> Any:
        """Daemon credential seam consumed by the shared launch builder.

        Only the secret-lookup and passphrase methods are required by the
        native auth resolution; everything else is optional via ``getattr``.
        It is created inside the daemon and never exposes a frontend manager.
        """
        secret_provider = self._secret_provider if lookup_secrets else None

        class _ManagerShim:
            secret_lookup_authoritative = True

            def get_connection_password(self, _conn):
                if secret_provider is None:
                    return None
                getter = getattr(secret_provider, "lookup_connection_password", None)
                if callable(getter):
                    try:
                        return getter(connection.id)
                    except Exception:
                        return None
                return None

            def get_key_passphrase(self, key_path):
                if secret_provider is None:
                    return None
                getter = getattr(secret_provider, "lookup_key_passphrase", None)
                if callable(getter):
                    try:
                        return getter(key_path)
                    except Exception:
                        return None
                return None

            def prepare_key_for_connection(self, key_path, *, force=True, lifetime=0):
                try:
                    from ..askpass_utils import ensure_key_in_agent

                    return bool(
                        ensure_key_in_agent(key_path, force=force, lifetime=lifetime)
                    )
                except Exception:
                    return False

        return _ManagerShim()

    def _current_config_root(self) -> Optional[str]:
        if self._config_root is None:
            return None
        try:
            root = self._config_root()
        except Exception:
            logger.debug("Could not read the SSH configuration root", exc_info=True)
            return None
        return str(root) if root else None

    def _view(self, record: ConnectionRecord) -> "HeadlessConnectionView":
        """A connection view that knows the current Settings overrides."""
        view = HeadlessConnectionView(record, config_root=self._current_config_root())
        try:
            app_config = self._get_app_config()
            ssh_config = app_config.get_ssh_config() if app_config else {}
            composed = (ssh_config or {}).get("ssh_overrides") or ()
            view.global_ssh_options = tuple(str(entry) for entry in composed if entry)
        except Exception:
            logger.debug("Could not read global SSH options", exc_info=True)
        return view

    def _get_app_config(self):
        if self._app_config_view is not None:
            return self._app_config_view
        if self._headless_settings is not None:
            return self._headless_settings
        return None

    @staticmethod
    def _connection_is_forwarding_only(connection: HeadlessConnectionView) -> bool:
        """True when OpenSSH resolves ``SessionType none`` for this launch.

        The value may come from a ``Host *.tunnel`` or ``Match`` block, an
        included file or Settings ▸ SSH Options rather than the Host block, so
        ``ssh -G`` decides for a host declared in a configuration file. Only
        when that cannot answer (no such file, ``ssh -G`` failed, an OpenSSH
        without SessionType) does the authored block decide.
        """
        from ..forwarding_only_ui import connection_forwarding_only

        if connection._declared_in_config():
            session_type = _string(connection.effective_ssh_config().get("sessiontype"))
            if session_type:
                return session_type.casefold() == "none"
        return connection_forwarding_only(connection) is True

    @staticmethod
    def _refuse_shell_text_in_host_names(connection: HeadlessConnectionView) -> None:
        """Fail a launch whose resolved HostName or ProxyJump holds shell text.

        The builder checks the values the Host block itself authored. OpenSSH
        may take them from elsewhere instead -- a wildcard block, a file below
        an ``Include`` -- and then only ``ssh -G`` shows what it will hand to
        the shell (see ``validate_ssh_hostname``). Each ProxyJump hop is
        dialled by an ``ssh`` of its own that resolves the hop's alias from
        the same file, so the chain is followed.
        """
        from ..core.ssh_config_effective import get_effective_ssh_config

        config_file = connection._resolve_config_override_path()
        pending = [connection.resolve_host_identifier() or connection.get_effective_host()]
        seen: List[str] = []
        try:
            while pending:
                host = pending.pop(0)
                if not host or host in seen:
                    continue
                if len(seen) >= _MAX_JUMP_HOSTS:
                    raise ValueError("ProxyJump names too many hosts")
                first = not seen
                seen.append(host)
                # The destination itself was already resolved for this view;
                # each jump host needs a resolution of its own.
                effective = connection.effective_ssh_config() if first else (
                    get_effective_ssh_config(
                        host,
                        config_file=config_file,
                        overrides=connection.global_ssh_options,
                    )
                )
                validate_ssh_hostname(effective.get("hostname"), "HostName")
                for hop in _string(effective.get("proxyjump")).split(","):
                    if hop:
                        validate_ssh_hostname(hop, "ProxyJump")
                        pending.append(_proxy_jump_host(hop))
        except ValueError as error:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                str(error),
                connection_id=connection.id,
            ) from error

    def _prepare_ssh_launch(
        self,
        connection: HeadlessConnectionView,
        *,
        interaction_policy: str,
        command_type: str,
        extra_args: Optional[List[str]] = None,
        remote_command: Optional[str] = None,
        target_override: Optional[str] = None,
        force_tty: bool = False,
        require_master: bool = False,
        lookup_secrets: bool = True,
    ) -> Tuple[Tuple[str, ...], Dict[str, str]]:
        from ..ssh_connection_builder import ConnectionContext, build_ssh_connection

        app_config = self._get_app_config()
        self._refuse_shell_text_in_host_names(connection)
        connection.resolved_identity_files = (
            connection.collect_identity_file_candidates()
        )
        # One shared credential surface feeds both the builder's auth resolution
        # and the post-build preload so they see the same passphrases/preparer.
        manager = self._manager_shim(connection, lookup_secrets=lookup_secrets)
        if require_master:
            # Forced multiplex joins extra_args, which the builder emits as
            # options before the destination -- the only position OpenSSH
            # reads as options. (Appending to the finished argv would land
            # after the remote command, where the remote shell executes it.)
            # OpenSSH is first-value-wins: extra_args are emitted before the
            # Settings ssh_overrides and before authored Host options, so
            # Host Info holds a master even when ssh.controlmaster is off or
            # the Host block authored ControlMaster no. When the preference
            # already provided the identical fragment it may appear twice;
            # OpenSSH takes the first and both come from the same source, so
            # the duplicate is inert.
            from ..ssh_multiplex import controlmaster_args

            extra_args = list(extra_args or [])
            if not any("controlmaster" in str(a).lower() for a in extra_args):
                extra_args.extend(str(a) for a in controlmaster_args())
        ctx = ConnectionContext(
            connection=connection,
            connection_manager=manager,
            config=app_config,
            command_type=command_type,
            extra_args=extra_args,
            remote_command=remote_command,
            native_mode=True,
            interaction_policy=interaction_policy,
            target_override=target_override,
            force_tty=force_tty,
        )
        try:
            prepared = build_ssh_connection(ctx)
        except ValueError as error:
            # The builder refuses authored HostName/ProxyJump values that
            # would reach a shell (see ``validate_ssh_hostname``).
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                str(error),
                connection_id=connection.id,
            ) from error
        connection._preload_keys_into_agent(app_config, credential_lookup=manager)
        argv = tuple(prepared.command or ())
        environment = dict(prepared.env or {})
        if not argv:
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                "The SSH session could not be prepared",
                connection_id=connection.id,
            )
        askpass_active = bool(
            getattr(prepared, "use_askpass", False)
            or environment.get("SSH_ASKPASS")
        )
        for key in tuple(environment):
            if key.startswith("SSHPILOT_ASKPASS") or key.startswith("SSHPILOT_SESSION_"):
                environment.pop(key, None)
        environment.pop("SSH_ASKPASS", None)
        environment.pop("SSH_ASKPASS_REQUIRE", None)
        if askpass_active:
            environment["SSHPILOT_DAEMON_ASKPASS_ACTIVE"] = "1"
        environment = self._apply_identity_env(environment)
        # The Host block's LocalCommand is in the configuration file, next to
        # the PermitLocalCommand the editor writes with it, and OpenSSH runs
        # it from there. Nothing is repeated here: options appended after the
        # build landed behind the destination, inside a remote command.
        executable = shutil.which(argv[0], path=environment.get("PATH"))
        if executable is None:
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                "The OpenSSH executable is unavailable",
                connection_id=connection.id,
            )
        return (executable, *argv[1:]), environment

    def prepare_terminal_launch(
        self,
        connection_id: ConnectionId,
        *,
        interaction_policy: str = "none",
        remote_command: Optional[str] = None,
        force_tty: bool = False,
    ) -> Tuple[Tuple[str, ...], Dict[str, str]]:
        record = self._resolve(connection_id)
        connection = self._view(record)
        protocol = connection.protocol
        if protocol != "ssh":
            argv, environment = self._prepare_protocol_launch(
                connection, protocol, interaction_policy=interaction_policy
            )
        else:
            # SessionType none (ssh -N / forwarding-only) must not ride the app
            # ControlMaster=auto + ControlPersist preference. OpenSSH then
            # backgrounds the mux master and the watched foreground process exits
            # 0, which the UI treats as a clean shell exit and destroys the tab.
            # Force ControlMaster=no first (OpenSSH first-value-wins; extra_args
            # are emitted before the Settings overrides) so the -N process stays in the
            # foreground. Normal shell tabs keep multiplexing unchanged.
            extra_args: Optional[List[str]] = None
            if self._connection_is_forwarding_only(connection):
                extra_args = ["-o", "ControlMaster=no"]
            argv, environment = self._prepare_ssh_launch(
                connection,
                interaction_policy=interaction_policy,
                command_type="ssh",
                remote_command=remote_command,
                force_tty=force_tty,
                extra_args=extra_args,
            )
        # The daemon PTY is the semantic boundary for interactive terminals
        # (SSH and protocol plugins such as mosh). The terminal is sshPilot's
        # own view, so TERM is always xterm-256color, as for local shells
        # (terminal.sanitize_local_shell_env). Protocol plugins copy the
        # daemon's environment, whose TERM describes whatever the app was
        # started from: missing or ``dumb`` from Finder/Dock, where mosh
        # aborts (issue #1263), or a host-only type such as xterm-ghostty
        # that the Flatpak's terminfo lacks, where mosh also aborts (#1432).
        # The same launches often inherit C/ASCII locales; mosh-client
        # requires a UTF-8 native locale.
        environment["TERM"] = "xterm-256color"
        _ensure_utf8_locale(environment)
        return argv, environment

    def prepare_scp_launch(
        self,
        connection_id: ConnectionId,
        *,
        extra_args: Optional[List[str]] = None,
        interaction_policy: str = "broker",
        target_override: Optional[str] = None,
    ) -> Tuple[Tuple[str, ...], Dict[str, str]]:
        record = self._resolve(connection_id)
        connection = self._view(record)
        if connection.protocol != "ssh":
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_SESSION_PROTOCOL,
                "SCP transfers require an SSH connection",
                connection_id=connection_id,
            )
        return self._prepare_ssh_launch(
            connection,
            interaction_policy=interaction_policy,
            command_type="scp",
            extra_args=extra_args,
            target_override=target_override,
        )

    def scp_target(self, connection_id: ConnectionId) -> str:
        record = self._resolve(connection_id)
        connection = self._view(record)
        host = connection.resolve_host_identifier() if hasattr(
            connection, "resolve_host_identifier"
        ) else connection.host
        host = str(host or connection.hostname or "").strip()
        if not host:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                "The connection has no SSH host identifier",
                connection_id=connection_id,
            )
        if ":" in host and not (host.startswith("[") and host.endswith("]")):
            host = f"[{host}]"
        # The alias alone: a ``user@`` here would beat the configuration, and
        # OpenSSH resolves the account from it as `scp file alias:` does.
        return host

    def inherited_username(self, record: ConnectionRecord) -> Optional[str]:
        """The account a launch uses for a host that authors no ``User``, or
        ``None`` for a connection that is not a host of an SSH configuration
        file: OpenSSH's local-user default says nothing about those."""
        connection = self._view(record)
        if not connection._declared_in_config():
            return None
        return _string(connection.effective_username)

    def remote_identity(self, connection_id: ConnectionId) -> Tuple[str, str, int]:
        """``(hostname, username, port)`` for prompts and secret lookup.

        Headless operations run ``ssh <alias> <command>``, whose argv ends with
        the command rather than the target, so the interaction broker cannot
        derive the identity from argv the way a session launch does. Without
        it a prompt reads ``unknown@host`` and — worse — the stored-secret
        lookup misses, so the user is asked for a password the keyring already
        holds.

        ``effective_username`` is deliberate: when the Host block authored no
        ``User`` the account is inherited from the SSH configuration, and only
        the effective value matches what the session path stored under.
        """

        record = self._resolve(connection_id)
        connection = self._view(record)
        return connection.effective_destination()

    def prepare_sftp_launch(
        self,
        connection_id: ConnectionId,
        *,
        interaction_policy: str = "broker",
    ) -> Tuple[Tuple[str, ...], Dict[str, str]]:
        record = self._resolve(connection_id)
        connection = self._view(record)
        if connection.protocol != "ssh":
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_SESSION_PROTOCOL,
                "SFTP requires an SSH connection",
                connection_id=connection_id,
            )
        return self._prepare_ssh_launch(
            connection,
            interaction_policy=interaction_policy,
            command_type="sftp",
            extra_args=["-s"],
        )

    def prepare_forward_launch(
        self,
        connection_id: ConnectionId,
        *,
        forward_type: str = "local",
        bind_host: str = "localhost",
        bind_port: int = 0,
        destination_host: Optional[str] = None,
        destination_port: Optional[int] = None,
        interaction_policy: str = "broker",
    ) -> Tuple[Tuple[str, ...], Dict[str, str]]:
        """Build argv/env for a daemon-owned ``ssh -N`` forward process.

        Preference ``ControlMaster=auto`` + ``ControlPersist`` must not ride
        along: OpenSSH then backgrounds the mux master and the watched
        ``ssh -N`` foreground exits 0 — Host Info / plugin local forwards fail
        with ``forward_not_active`` while an orphaned master may still hold the
        bind. Force ``ControlMaster=no`` first (OpenSSH first-value-wins;
        ``extra_args`` are emitted before the Settings overrides) so the dedicated forward child
        stays in the foreground for the daemon's lifetime tracking.
        """

        record = self._resolve(connection_id)
        connection = self._view(record)
        if connection.protocol != "ssh":
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_SESSION_PROTOCOL,
                "Port forwarding requires an SSH connection",
                connection_id=connection_id,
            )
        if forward_type == "local":
            forward_flag, rule = "-L", f"{bind_host}:{bind_port}:{destination_host}:{destination_port}"
        elif forward_type == "remote":
            forward_flag, rule = "-R", f"{bind_host}:{bind_port}:{destination_host}:{destination_port}"
        elif forward_type == "dynamic":
            forward_flag, rule = "-D", f"{bind_host}:{bind_port}" if bind_host else str(bind_port)
        else:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "The requested forward type is not supported",
                connection_id=connection_id,
            )
        argv, environment = self._prepare_ssh_launch(
            connection,
            interaction_policy=interaction_policy,
            command_type="ssh",
            extra_args=[
                "-o",
                "ControlMaster=no",
                # A ClearAllForwardings=yes from anywhere would drop the very
                # forward this process exists for.
                "-o",
                "ClearAllForwardings=no",
                "-N",
                "-T",
                forward_flag,
                rule,
                "-o",
                "ExitOnForwardFailure=yes",
            ],
        )
        # Host-level LocalForward/RemoteForward/DynamicForward must not ride
        # along: they collide with terminal-bound forwards (ExitOnForwardFailure
        # → exit 255). ClearAllForwardings cannot be used — it clears -L/-R/-D
        # too — so materialize a stripped -F tree for this launch only.
        from ..core.ssh_config_forward_strip import (
            FORWARD_SSH_CONFIG_ROOT_ENV,
            argv_config_file,
            argv_with_config_file,
            materialize_ssh_config_without_port_forwards,
        )

        source = argv_config_file(argv)
        stripped = materialize_ssh_config_without_port_forwards(source)
        environment = dict(environment)
        environment[FORWARD_SSH_CONFIG_ROOT_ENV] = os.path.dirname(stripped)
        return argv_with_config_file(argv, stripped), environment

    def prepare_remote_command_launch(
        self,
        connection_id: ConnectionId,
        remote_command: str,
        *,
        interaction_policy: str = "broker",
        require_master: bool = False,
        background: bool = False,
        login_check: str = "",
        login_log: str = "",
    ) -> Tuple[Tuple[str, ...], Dict[str, str]]:
        """Canonical ``ssh <alias> <remote_command>`` for daemon remote reads/writes.

        Authorized-key management runs ordinary remote shell commands through
        the same native launch path as every other OpenSSH child: the saved
        Host alias stays the target so the user's SSH configuration (ProxyJump,
        identities, ports) applies unchanged.

        ``SessionType none`` (the forwarding-only / ``ssh -N`` Host setting)
        must not ride along: OpenSSH then ignores the remote command and exits
        successfully with empty stdout, so Host Info "succeeds" with a blank
        snapshot. ``-o SessionType=default`` is forced into ``extra_args``,
        which the builder emits before authored Host options, so it beats both
        the config file and an Advanced-tab ``SessionType none``.

        The host's port forwards are the terminal's. A command that opened
        them too would hold their ports for as long as its login stays open
        (a Host Info login outlives the tab), so the user's next terminal
        could not: hence ``ClearAllForwardings=yes``.

        ``require_master`` holds the multiplex master for the connection even
        when multiplexing is otherwise off (Host Info probes): preference
        ``ssh.controlmaster`` and an authored per-host ``ControlMaster`` both
        lose to the forced fragment. It joins the launch's option args, which
        the builder emits before the destination -- appending options to the
        finished argv would land after the remote command, where OpenSSH
        reads them as remote shell text.

        ``background`` is for a command nobody asked for. It removes the FIDO
        (``sk-``) types from the key algorithms this host would use, whether
        the key is a file or in the agent, so no key waits for a touch. And it
        looks up no saved secret while preparing: these commands repeat every
        few seconds, mostly over an open master that needs none, and a lookup
        can raise the password manager's own PIN window. The broker still
        answers from the store if OpenSSH does ask.

        ``login_check`` tries the login itself, so an open master must not
        answer for it, and OpenSSH
        has to say which method worked or which ones the server accepts
        (``LogLevel``), in a log of its own (``login_log``): a jump host's
        ``ssh`` does not get ``-E``, and a server's banner is never logged,
        while both write to stderr. A server that sends nothing is given up on early
        (:func:`_login_check_timeout`). ``"methods"`` offers no credentials at all, so it
        needs no secret either.
        """
        if not isinstance(remote_command, str) or not remote_command.strip():
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "The remote command is invalid",
                connection_id=connection_id,
            )
        record = self._resolve(connection_id)
        connection = self._view(record)
        if connection.protocol != "ssh":
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_SESSION_PROTOCOL,
                "Remote commands require an SSH connection",
                connection_id=connection_id,
            )
        extra_args = [
            "-T", "-o", "SessionType=default", "-o", "ClearAllForwardings=yes",
        ]
        if background:
            extra_args.extend(_without_security_keys(connection.effective_ssh_config()))
            # With nobody to answer, OpenSSH sends an empty password for every
            # prompt but the last, and the server counts each one as a failed
            # login. One prompt still lets a saved password through.
            extra_args.extend(["-o", "NumberOfPasswordPrompts=1"])
            # A one-time code cannot be answered here: OpenSSH would send an
            # empty one, a failed login on the server, and a push-based second
            # factor would ring the user's phone.
            extra_args.extend(["-o", "KbdInteractiveAuthentication=no"])
        if login_check:
            for option in (
                "ControlMaster=no", "ControlPath=none", "LogLevel=VERBOSE",
            ):
                extra_args.extend(["-o", option])
            if login_log:
                extra_args.extend(["-E", login_log])
            extra_args.extend(_login_check_timeout(connection.effective_ssh_config()))
        if login_check == "methods":
            extra_args.extend(["-o", "PreferredAuthentications=none"])
        return self._prepare_ssh_launch(
            connection,
            interaction_policy=interaction_policy,
            command_type="ssh",
            extra_args=extra_args,
            remote_command=remote_command,
            require_master=require_master,
            lookup_secrets=not background and login_check != "methods",
        )

    def stored_secrets_may_prompt(self) -> bool:
        """Whether reading a saved secret could itself ask the user something."""

        ask = getattr(self._secret_provider, "lookup_may_prompt", None)
        return bool(ask()) if callable(ask) else False

    def prepare_copy_id_launch(
        self,
        connection_id: ConnectionId,
        public_key_path: str,
        *,
        force: bool = False,
    ) -> Tuple[Tuple[str, ...], Dict[str, str]]:
        """Native ``ssh-copy-id`` argv/env for daemon key deployment.

        Mirrors the retired frontend runner exactly: the shared base-command
        builder composes app overrides, port and ``ClearAllForwardings`` (and
        deliberately skips flags ``ssh-copy-id`` cannot take), then the public
        key and known-hosts path are added; the login methods are the Host
        block's own.
        OpenSSH — not SSH Pilot — performs the remote installation.
        """
        if (
            not isinstance(public_key_path, str)
            or not public_key_path
            or "\x00" in public_key_path
            # ssh-copy-id is a sh script that evals 'cat "<path>"': a key in
            # a folder named $(cmd) (a restored backup can make one) ran it.
            # Windows has no such script (the key text is sent instead), and
            # every path there has backslashes.
            or (
                sys.platform != "win32"
                and any(ch in public_key_path for ch in '$`"\\\n\r')
            )
        ):
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST,
                "The public key path is invalid",
                connection_id=connection_id,
            )
        record = self._resolve(connection_id)
        connection = self._view(record)
        if connection.protocol != "ssh":
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_SESSION_PROTOCOL,
                "Public-key deployment requires an SSH connection",
                connection_id=connection_id,
            )

        # The Host alias, as every other launch: OpenSSH then applies the
        # Host block and the blocks around it, as `ssh-copy-id <alias>` does.
        host_value = (
            connection.resolve_host_identifier()
            or connection.host
            or connection.hostname
        )
        if not host_value:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                "The connection has no host or SSH alias",
                connection_id=connection_id,
            )
        config_file = connection._resolve_config_override_path()
        app_cfg = self._get_app_config()
        from ..ssh_connection_builder import (
            _build_base_ssh_command,
            _isolated_known_hosts_override,
            resolve_native_auth,
        )

        self._refuse_shell_text_in_host_names(connection)
        effective_config = connection.effective_ssh_config()
        try:
            argv = _build_base_ssh_command(
                connection,
                effective_config,
                app_cfg,
                "ssh-copy-id",
                config_file=config_file,
            )
        except ValueError as error:
            raise SshPilotError(
                ErrorCode.VALIDATION_FAILED,
                str(error),
                connection_id=connection_id,
            ) from error
        if force:
            argv.append("-f")
        argv.extend(["-i", public_key_path])

        # Isolated Mode keeps its own known_hosts; Default Mode leaves the
        # file to OpenSSH and the user's configuration, as a session does.
        argv += _isolated_known_hosts_override(connection, effective_config)

        # The login order and per-method switches come from the Host block,
        # exactly as for `ssh-copy-id <alias>`; nothing is added here.
        manager = self._manager_shim(connection)
        argv.append(host_value)

        # Sanitized daemon base environment (same allowlist the session path
        # uses), then the daemon-owned identity agent environment.
        auth = resolve_native_auth(
            connection, manager, app_cfg, interaction_policy="broker"
        )
        environment = dict(auth.env or {})
        _ensure_writable_ssh_home(environment)
        if os.path.exists("/app/bin"):
            current_path = environment.get("PATH", "")
            if "/app/bin" not in current_path:
                environment["PATH"] = f"/app/bin:{current_path}"
        environment = self._apply_identity_env(environment)

        executable = _resolve_ssh_copy_id(environment.get("PATH"))
        if executable is None:
            # Windows OpenSSH has no ssh-copy-id: run its install script
            # over plain ssh instead.
            from ..platform.windows import copy_id as windows_copy_id

            ssh_executable = windows_copy_id.resolve_ssh(environment.get("PATH"))
            if ssh_executable is not None:
                try:
                    public_key = windows_copy_id.read_public_key(public_key_path)
                except (OSError, ValueError) as exc:
                    raise SshPilotError(
                        ErrorCode.INVALID_REQUEST,
                        f"The public key could not be read: {exc}",
                        connection_id=connection_id,
                    ) from exc
                argv = windows_copy_id.ssh_argv_from_copy_id(
                    argv, ssh_executable, public_key, force=force
                )
                _log_copy_id_program(ssh_executable, host_value, fallback=True)
                return tuple(argv), environment
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "ssh-copy-id is not installed",
                connection_id=connection_id,
            )
        argv[0] = executable
        _log_copy_id_program(executable, host_value, fallback=False)
        return tuple(argv), environment

    def describe_target(self, protocol: str, data: Any) -> str:
        """A non-SSH record's one-line target for the connection list.

        Built-in backends only, and without activating them: listing
        connections must never run third-party code (the daemon loads it
        just to launch) nor read settings (see builtin_protocol_backends).
        """
        from ..plugins.loader import builtin_protocol_backends

        backend = builtin_protocol_backends().get(protocol)
        return backend.summary(dict(data or {})) if backend is not None else ""

    def _prepare_protocol_launch(
        self,
        connection: HeadlessConnectionView,
        protocol: str,
        *,
        interaction_policy: str,
    ) -> Tuple[Tuple[str, ...], Dict[str, str]]:
        from ..plugins.api import PluginContext, ProtocolError
        from ..plugins.builtin._session_failure import BuiltinProtocolError
        from ..plugins.loader import ensure_builtin_protocols, ensure_user_protocols
        from ..plugins.registry import protocol_registry

        # Built-ins are loaded by the GTK process at startup; the daemon is a
        # separate process and must register them before non-SSH launches.
        app_config = self._get_app_config()
        ensure_builtin_protocols(app_config=app_config)
        registry = protocol_registry()
        backend = registry.get_or_none(protocol)
        if backend is None:
            # Not a built-in, so an enabled user plugin may own it. Loading
            # them is deferred to here so the common SSH path never imports
            # third-party code.
            ensure_user_protocols(app_config=app_config, protocol=protocol)
            backend = registry.get_or_none(protocol)
        if backend is None:
            raise SshPilotError(
                ErrorCode.UNSUPPORTED_SESSION_PROTOCOL,
                f"No terminal launch provider is registered for {protocol!r}",
                connection_id=connection.id,
            )
        plugin_id = registry.plugin_id_for(protocol) or protocol
        ctx = PluginContext.for_spawn(
            plugin_id=plugin_id,
            app_config=self._get_app_config(),
            connection_manager=self._manager_shim(connection),
            protocol_registry=registry,
        )
        try:
            spawn = backend.build_spawn(connection, ctx)
        except BuiltinProtocolError as exc:
            raise _PluginSessionLaunchError(
                exc.failure,
                connection_id=connection.id,
            ) from exc
        except ProtocolError as exc:
            raise _PluginSessionLaunchError(
                SessionFailure(
                    code=SessionFailureCode.START_FAILED,
                    error_code=ErrorCode.SESSION_STARTUP_FAILED,
                    diagnostic=str(exc).replace("\x00", "").strip(),
                ),
                connection_id=connection.id,
            ) from exc
        argv = tuple(spawn.argv or ())
        environment = dict(spawn.env or {})
        if not argv:
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                f"The {protocol} launch provider returned an empty command",
                connection_id=connection.id,
            )
        executable = shutil.which(argv[0], path=environment.get("PATH"))
        if executable is None:
            raise SshPilotError(
                ErrorCode.SESSION_STARTUP_FAILED,
                f"The executable required by the {protocol} provider is unavailable",
                connection_id=connection.id,
            )
        return (executable, *argv[1:]), environment


def _log_copy_id_program(program: str, target: str, *, fallback: bool) -> None:
    """Which program will deploy the key. The argv is not logged: the Windows
    fallback carries the public key inside the remote command."""

    logger.info(
        "public-key deployment program=%s target=%s via=%s",
        os.path.basename(program) or program,
        target,
        "ssh" if fallback else "ssh-copy-id",
    )


def _resolve_ssh_copy_id(path: Optional[str]) -> Optional[str]:
    """Resolve the native ``ssh-copy-id`` executable (Flatpak-aware)."""
    flatpak_path = "/app/bin/ssh-copy-id"
    if os.path.exists(flatpak_path) and os.access(flatpak_path, os.X_OK):
        return flatpak_path
    return shutil.which("ssh-copy-id", path=path)


def _ensure_writable_ssh_home(env: Dict[str, str]) -> None:
    """Give ssh-copy-id a writable HOME inside the Flatpak sandbox.

    Mirrors ``ssh_utils.ensure_writable_ssh_home`` without importing the
    GI-coupled platform adapter (forbidden in the daemon).
    """
    if not os.path.exists("/.flatpak-info"):
        return
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
    alt_home = os.path.join(runtime_dir, "sshcopyid-home")
    try:
        os.makedirs(os.path.join(alt_home, ".ssh"), exist_ok=True)
    except OSError:
        return
    env["HOME"] = alt_home
