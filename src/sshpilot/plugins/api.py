"""sshPilot plugin API.

This module is the ONLY supported import surface for plugins:

    from sshpilot.plugins.api import (
        SshPilotPlugin, PluginContext, ProtocolBackend,
        SpawnSpec, FieldSpec, Capability, API_VERSION,
    )

Everything else under ``sshpilot.*`` is private and may change without
notice. Plugins declare the API major version they target in their
``plugin.json``; the loader refuses to activate plugins whose major
version does not match ``API_VERSION[0]``.
"""

from __future__ import annotations

import abc
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# A streamed line longer than this is delivered in pieces.
_STREAM_MAX_LINE = 64 * 1024

# (major, minor). Bump minor for additive changes, major for breaking ones.
# 1.1: PluginContext.delete_secret; get_secret/set_secret wired to the keyring.
# 1.2: Event system (ctx.events), UI extension (ctx.ui), terminal control
#      (ctx.open_connection), key generation (ctx.generate_key), per-plugin
#      scoped ctx.secrets/ctx.settings, ctx.run_on_ui_thread, ctx.plugin_id.
# 1.3: Connection groups — ctx.create_group / add_connection_to_group /
#      add_connection_group (for multi-node provisioning); ctx.update_connection
#      (refresh an existing connection in place).
# 1.4: ctx.list_connections() — read-only snapshot of all saved connections.
# 1.5: power APIs — ctx.run_command (one-shot remote command via the native
#      SSH/auth path), ctx.list_keys/ctx.delete_key, terminal/session access
#      (ctx.list_sessions/ctx.read_terminal/ctx.send_terminal), and
#      self-contained ctx.data_dir/ctx.files/ctx.http helpers.
# 1.6: ctx.open_command_terminal(nickname, remote_command, title=) — open a new
#      terminal tab running a one-off command on a connection's host, over the
#      single native SSH/auth path (no new transport). For streamed output such
#      as `docker logs -f`, interactive `docker exec -it`, or `top`.
# 1.7: ctx.ui.register_connection_action(action_id, label, icon_name, callback)
#      — contribute an item to the connection-list right-click menu; callback
#      receives the connection nickname.
# 1.8: ctx.ui.register_page(..., add_menu_item=False, on_activate=cb) — register
#      a page with no Tools-menu entry (opened directly, e.g. one tab per host),
#      and/or have the menu entry run a callback instead of opening the page.
# 1.9: ctx.acquire_multiplex(nickname) / ctx.release_multiplex(nickname) —
#      deprecated transport-compatibility no-ops; reuse is daemon-owned.
# 1.10: ctx.identities — read-only view of SSH identities from the configured
#      identity providers (ctx.identities.list() / .is_agent_available()),
#      paralleling ctx.secrets. See sshpilot.identity / docs/IDENTITY_PROVIDERS.md.
# 1.11: ctx.run_local_command / ctx.open_local_command_terminal — captured and
#      streamed/interactive commands on the local machine (Flatpak-host aware).
# 1.12: ctx.ensure_local_forward(nickname, remote_port) — local port forwarded
#      to the host through the daemon-owned forwarding service.
#      ctx.ui.open_web_tab(url, title=) — show a URL in an embedded WebKit tab
#      (system-browser fallback).
# 1.13: ctx.run_command_stream / ctx.run_local_command_stream — long-lived
#      line-oriented streams (e.g. `docker logs -f`, `docker events`) over the
#      same native SSH/local paths as the one-shot command APIs; returns a
#      StreamHandle the caller stops when done.
# 1.14: daemon-owned remote commands, streams, settings, and session views.
# 1.15: ProtocolBackend.pre_connect — False hides the connection editor's
#      pre-connection page for a protocol that opens no network connection.
# 1.16: ProtocolBackend.summary(data) — the one-line target shown under a
#      connection's name; FieldSpec.suggest — live suggestions for a text
#      field; PluginContext.for_editor.
# 1.17: ctx.ui.register_view(view_id, title, icon_name, factory) /
#      ctx.ui.open_view(view_id) — a view of the window, picked on the rail
#      like Advanced Configuration: the factory returns a RailView whose
#      sidebar part replaces the connection list and whose content part
#      replaces the tabs (a tab, its parts side by side, when the rail is
#      not on screen). ctx.delete_connection(nickname) — remove a saved
#      connection a provider plugin made, through the daemon.
#      ctx.open_unsaved_connection(data) — open a host without saving it
#      (the search box's unsaved-target path).
# 1.18: ctx.open_files(nickname) — sshPilot's file manager on a saved
#      connection; ctx.open_unsaved_connection(data, files=True) — on an
#      unsaved one; ctx.open_split_view(targets, title=) — several hosts in
#      one split view, a pane each.
# 1.19: SetupRequired(title, text, links, action=SetupAction(...)) — a
#      ProtocolError for something the user must install or set up first,
#      shown as an alert; ProtocolBackend.check_setup(data, ctx) — asked after
#      a connection failed to open; ProtocolBackend.status_title /
#      editor_status(data, ctx) — a row in the connection form with the
#      protocol's state (an account) and a button.
# 1.20: ctx.run_command(..., reuse_login=True, slow=...) and
#      ctx.run_command_stream(..., reuse_login=True) — run on a login kept open
#      for the host instead of logging in for every command.
#
# Headless contracts (Capability, SpawnSpec, FieldSpec, Events, …) live in
# ``sshpilot.core.plugins``; this module re-exports them for plugin compatibility.
from sshpilot.core.plugins import (  # noqa: E402,F401
    API_VERSION,
    Capability,
    FieldSpec,
    SpawnSpec,
)

# Stable event names and event payload types live in host.py (backed by core);
# re-exported here so plugins import everything from sshpilot.plugins.api.
from .host import ConnectionInfo, Events, SessionInfo  # noqa: E402,F401

# Re-exported so plugins can type/inspect ctx.identities.list() results without
# reaching into a private module. (identity.py imports nothing from plugins.)
from ..identity import Identity  # noqa: E402,F401


def _windows() -> bool:
    """Whether local commands run under ``cmd.exe``; a seam for tests."""
    from ..platform.detect import is_windows
    return is_windows()


def _local_shell_argv(command: str) -> "List[str] | str":
    """The non-Flatpak argv for a plugin's local shell command.

    POSIX keeps ``sh -lc`` (a login shell, so the user's profile and PATH
    apply). Windows normally has no ``sh``, so the command goes to
    ``%COMSPEC% /d /s /c``. That is a ready-made command line, not a list:
    ``subprocess`` would run ``list2cmdline`` over a list and turn every
    ``"`` in *command* into ``\\"``, which ``cmd`` does not understand.
    ``/s`` strips exactly the outer pair of quotes added here.
    """
    import shutil
    if _windows():
        from ..platform.process import windows_cmd_command_line
        return windows_cmd_command_line(command)
    return [shutil.which("sh") or "/bin/sh", "-lc", command]


def local_command_line(argv: Sequence[str]) -> str:
    """*argv* quoted for the shell :meth:`PluginContext.run_local_command`
    hands it to: ``sh`` quoting on POSIX, the MSVCRT convention on Windows
    (``cmd /c`` passes the line on to the program unchanged)."""
    import shlex
    import subprocess
    if _windows():
        return subprocess.list2cmdline(list(argv))
    return shlex.join(argv)


def _text_kwargs() -> Dict[str, Any]:
    """Decoding for local command output: UTF-8 on Windows, where the
    locale code page would otherwise mangle or reject tool output; POSIX
    keeps the locale default."""
    if _windows():
        return {"encoding": "utf-8", "errors": "replace"}
    return {}


def _spawn_kwargs() -> Dict[str, Any]:
    """Output decoding plus a hidden console: these commands run from the
    GUI process, and in the windowed build each ``cmd`` would otherwise
    flash a console window."""
    from ..platform.process import hidden_console_kwargs
    return {**_text_kwargs(), **hidden_console_kwargs()}


class ProtocolBackend(abc.ABC):
    """A connection protocol (ssh, telnet, serial, mosh, ...).

    One instance per protocol is registered at plugin activation and
    shared across all connections; backends must therefore be stateless
    with respect to individual connections (state belongs to the spawned
    process / the SpawnSpec callbacks).
    """

    #: Stable identifier stored in Connection.data["protocol"].
    protocol_id: str = ""
    #: Human-readable name for the connection dialog's protocol selector.
    display_name: str = ""
    default_port: Optional[int] = None
    #: Whether the pre-connection step (a command such as a VPN dial-up) can
    #: apply. False for a protocol that opens no network connection of its
    #: own, such as a local serial console. The port-knock half of that step
    #: and Wake-on-LAN additionally need a field keyed ``host``: that is the
    #: machine they target.
    pre_connect: bool = True
    #: Title of a row in the connection form that says whether the protocol is
    #: ready for use, such as a cloud account (API >= 1.19). Empty: no row.
    #: :meth:`editor_status` fills it.
    status_title: str = ""
    #: Keys of the text fields :meth:`editor_status` depends on: it is asked
    #: again when one changes.
    status_fields: Tuple[str, ...] = ()

    @abc.abstractmethod
    def capabilities(self) -> frozenset:
        """Return a frozenset of Capability members."""

    @abc.abstractmethod
    def build_spawn(self, connection: Any, ctx: "PluginContext") -> SpawnSpec:
        """Turn a Connection into something the terminal can spawn.

        Must not block on network I/O: anything slow belongs in the child
        process itself. May raise ``ProtocolError`` with a user-presentable
        message.

        Must be **stateless per connection**: derive everything from
        ``connection.data`` and the environment. ``ctx`` here is a host-less
        spawn context (see ``PluginContext.for_spawn``) — ``ctx.ui`` and
        ``ctx.events`` are ``None``, and ``ctx.secrets`` / ``ctx.settings``
        raise because the daemon builds that context without a backend.
        """

    def connection_fields(self) -> List[FieldSpec]:
        """Fields the connection editor should show for this protocol.

        Default: empty (protocol uses only the shared host/nickname
        fields). The built-in SSH backend also returns [] because the
        existing hand-built dialog remains authoritative for SSH.
        """
        return []

    def validate(self, data: Dict[str, Any]) -> List[str]:
        """Return a list of human-readable validation errors (empty = ok)."""
        return []

    def editor_status(self, data: Dict[str, Any],
                      ctx: "PluginContext") -> "Optional[EditorStatus]":
        """The state shown in the ``status_title`` row (API >= 1.19).

        Asked off the UI thread when the form is shown, when a
        ``status_fields`` field changes, and after a setup alert has closed.
        *ctx* is host-less, as for ``FieldSpec.suggest``.
        """
        return None

    def check_setup(self, data: Dict[str, Any],
                    ctx: "PluginContext") -> "Optional[SetupRequired]":
        """What the user must install or set up first, or None (API >= 1.19).

        Asked in the app, off the UI thread, after a connection of this
        protocol failed. Returning (or raising) a :class:`SetupRequired` shows
        it as an alert. *ctx* is host-less, as for ``FieldSpec.suggest``.
        """
        return None

    def summary(self, data: Dict[str, Any]) -> str:
        """What this connection reaches, in one line (API >= 1.16).

        Shown under the connection's name in the list, and the name a
        connection saved without one is given -- ``office-pc:3390``, ``web
        · podman``, ``/dev/ttyUSB0 @ 115200``. *data* is the saved field
        values plus the core ``hostname``/``username``/``port`` columns.
        Must be cheap and pure: the daemon calls it for every listed
        connection. Default: the host.
        """
        return str(data.get("host") or data.get("hostname") or "").strip()


class BackendUnavailable(RuntimeError):
    """A daemon-backed context call was made before the backend was ready.

    The daemon client is selected asynchronously, so it does not exist while
    plugins are being activated. Do daemon-backed work (settings, secrets,
    connections, keys) from the ``app_started`` event instead of
    ``activate()`` — ``app_started`` is held until the backend settles.
    """


class ProtocolError(RuntimeError):
    """Raised by build_spawn(); message is shown to the user."""


@dataclass(frozen=True)
class SetupAction:
    """Something sshPilot runs for the user, such as a tool's sign-in (API >= 1.19).

    ``commands(choice)`` returns the command lines to run in order, each only
    if the one before succeeded; ``choice`` is the picked value, or None
    without ``choices``. Each line starts one program, quoted with
    :func:`local_command_line`: no ``&&`` or ``;``. They run like :meth:`PluginContext.run_local_command`,
    without a terminal to ask questions in, for as long as the dialog is open:
    closing it stops them.
    """

    label: str
    commands: Callable[[Optional[str]], Sequence[str]]
    waiting: str = ""
    choices: Sequence[Tuple[str, str]] = ()  # (value, label)
    choice_label: str = ""
    default: Optional[str] = None
    #: What each command reads from standard input, e.g. the answer to a
    #: question the user's click already settled.
    input: str = ""


class SetupRequired(ProtocolError):
    """Something must be installed or set up first (API >= 1.19).

    Raised by ``FieldSpec.suggest`` or :meth:`ProtocolBackend.check_setup`,
    sshPilot shows an alert with *title*, *text*, a button for each
    ``(label, url)`` in *links* that opens the web page, and *action*'s
    button; once the action has succeeded, what the user was doing goes on.
    Raised by ``build_spawn()`` it is an ordinary ``ProtocolError``: ``str()``
    carries everything but the action as text, addresses included.
    """

    def __init__(self, title: str, text: str = "",
                 links: Sequence[Tuple[str, str]] = (),
                 action: Optional[SetupAction] = None) -> None:
        self.title = str(title)
        self.text = str(text or "")
        self.links = tuple((str(label), str(url)) for label, url in links)
        self.action = action
        for _label, url in self.links:
            if not url.lower().startswith(("https://", "http://")):
                raise ValueError("a setup link must be a web address")
        super().__init__("\n\n".join(
            part for part in (
                self.title, self.text,
                *(f"{label}:\n{url}" for label, url in self.links))
            if part))


@dataclass(frozen=True)
class EditorStatus:
    """What the status row of a connection form says (API >= 1.19).

    *text* is the state in a few words. With *setup*, the row has a button
    labelled *button* that opens it (or starts its action at once, when there
    is nothing to choose); *suggested* gives the button the accent colour, for
    the step to take next. *announce* opens *setup* by itself when the user
    has just chosen this protocol for a new connection.
    """

    text: str
    button: str = ""
    setup: Optional[SetupRequired] = None
    suggested: bool = False
    announce: bool = False


class _EventsFacade:
    """Per-plugin view of the event bus (``ctx.events``). Subscriptions are
    tagged with the plugin id so they can be cleaned up on deactivate."""

    # Event-name constants, mirrored for convenience (ctx.events.APP_STARTED).
    APP_STARTED = Events.APP_STARTED
    APP_SHUTDOWN = Events.APP_SHUTDOWN
    CONNECTION_CREATED = Events.CONNECTION_CREATED
    CONNECTION_UPDATED = Events.CONNECTION_UPDATED
    CONNECTION_DELETED = Events.CONNECTION_DELETED
    SESSION_OPENED = Events.SESSION_OPENED
    SESSION_CLOSED = Events.SESSION_CLOSED

    def __init__(self, bus: Any, plugin_id: str):
        self._bus = bus
        self._plugin_id = plugin_id

    def subscribe(self, event: str, callback: Callable[[Any], None]) -> None:
        self._bus.subscribe(event, callback, plugin_id=self._plugin_id)

    def unsubscribe(self, event: str, callback: Callable[[Any], None]) -> None:
        self._bus.unsubscribe(event, callback, plugin_id=self._plugin_id)


class RailView:
    """What a ``ctx.ui.register_view`` factory returns (API >= 1.17).

    ``sidebar`` is shown in the sidebar in place of the connection list,
    ``content`` in place of the tabs, and ``header``, when given, in the
    window's title row above the content (keep it to a few flat buttons: it
    shares the row with the window controls). All three are ``Gtk.Widget``
    and are made once: the app moves them between the window and a tab.

    ``on_shown`` / ``on_hidden`` are called when the view comes on screen
    in the window and leaves it (e.g. to start and stop a refresh timer;
    widget "map"/"unmap" work too). ``on_search`` is called for Ctrl+F while
    the view is shown; return True when the view took the search.
    """

    def __init__(self, sidebar: Any, content: Any, header: Any = None, *,
                 on_shown: Optional[Callable[[], None]] = None,
                 on_hidden: Optional[Callable[[], None]] = None,
                 on_search: Optional[Callable[[], bool]] = None) -> None:
        self.sidebar = sidebar
        self.content = content
        self.header = header
        self._on_shown = on_shown
        self._on_hidden = on_hidden
        self._on_search = on_search

    def shown(self) -> None:
        if self._on_shown is not None:
            self._on_shown()

    def hidden(self) -> None:
        if self._on_hidden is not None:
            self._on_hidden()

    def focus_search(self) -> bool:
        return bool(self._on_search()) if self._on_search is not None else False


class _UiFacade:
    """Per-plugin UI surface (``ctx.ui``). Page ids are namespaced by plugin
    so two plugins can both register a page called "deploy"."""

    def __init__(self, ui_host: Any, plugin_id: str):
        self._ui = ui_host
        self._plugin_id = plugin_id

    def _full(self, page_id: str) -> str:
        return f"{self._plugin_id}:{page_id}"

    def register_page(self, page_id: str, title: str, icon_name: str,
                      factory: Callable[[], Any], *,
                      add_menu_item: bool = True,
                      on_activate: Optional[Callable[[], None]] = None) -> None:
        """Register a page. ``factory`` is a zero-arg callable returning a
        ``Gtk.Widget`` built on demand when the page is first opened. Safe to
        call from ``activate``; the page appears under the Tools menu once the
        window is ready.

        ``add_menu_item=False`` (API >= 1.8) registers the page without a Tools-menu
        entry — for pages opened directly via ``open_page`` (e.g. one tab per
        host). ``on_activate`` (API >= 1.8), when given, is called when the
        Tools-menu item is chosen instead of opening this page — e.g. to open a
        different (per-host) page."""
        self._ui.register_page(self._full(page_id), title, icon_name, factory,
                               plugin_id=self._plugin_id,
                               add_menu_item=add_menu_item, on_activate=on_activate)

    def register_view(self, view_id: str, title: str, icon_name: str,
                      factory: Callable[[], "RailView"], *,
                      add_menu_item: bool = True) -> None:
        """Add a view of the window (API >= 1.17), picked on the rail like
        Advanced Configuration. ``factory`` is a zero-arg callable returning
        a :class:`RailView`, built the first time the view is shown. Safe to
        call from ``activate``; the rail button appears once the window is
        ready. ``title`` is the button's tooltip and the tab title when the
        view opens as a tab. ``add_menu_item`` also lists the view in the
        Tools menu."""
        register = getattr(self._ui, "register_view", None)
        if callable(register):
            register(self._full(view_id), title, icon_name, factory,
                     plugin_id=self._plugin_id, add_menu_item=add_menu_item)

    def open_view(self, view_id: str) -> None:
        """Show a registered view (API >= 1.17): in the window when the rail
        is on screen, else as a tab. Valid after ``app_started``; calls made
        earlier are queued."""
        opener = getattr(self._ui, "open_view", None)
        if callable(opener):
            opener(self._full(view_id))

    def open_page(self, page_id: str) -> None:
        """Open (or focus) a registered page as a tab. Valid after
        ``app_started``; calls made earlier are queued."""
        self._ui.open_page(self._full(page_id))

    def notify(self, message: str, timeout: int = 3) -> None:
        """Show a transient in-app toast. Valid after ``app_started``;
        earlier calls are queued."""
        self._ui.notify(message, timeout)

    def register_connection_action(self, action_id: str, label: str,
                                   icon_name: str,
                                   callback: Callable[[str], None]) -> None:
        """Add an item to the connection-list right-click menu (API >= 1.7).

        ``callback`` is invoked with the right-clicked connection's nickname.
        Safe to call from ``activate``; the item appears for SSH connections
        once the window is ready. Use it to open a plugin page targeting that
        host (e.g. ``ctx.ui.open_page(...)`` then point the page at the host)."""
        register = getattr(self._ui, "register_connection_action", None)
        if callable(register):
            register(action_id, label, icon_name, callback, plugin_id=self._plugin_id)

    def open_web_tab(self, url: str, *, title: Optional[str] = None) -> bool:
        """Show ``url`` in an embedded WebKit tab (API >= 1.12), falling back
        to the system default browser when WebKit is unavailable. Returns True
        when something opened. Valid after ``app_started``."""
        opener = getattr(self._ui, "open_web_tab", None)
        if callable(opener):
            return bool(opener(url, title or url))
        return False


class _SecretStore:
    """Per-plugin keyring access (``ctx.secrets``), auto-scoped by plugin id."""

    def __init__(self, connection_manager: Any, plugin_id: str):
        self._cm = connection_manager
        self._plugin_id = plugin_id

    @staticmethod
    def _check_key(key: str) -> None:
        if not key:
            raise ValueError("Secret key must be non-empty")

    def get(self, key: str) -> Optional[str]:
        self._check_key(key)
        return self._cm.get_plugin_secret(self._plugin_id, key)

    def set(self, key: str, value: str) -> None:
        self._check_key(key)
        if not self._cm.store_plugin_secret(self._plugin_id, key, value):
            raise RuntimeError("No secure storage backend available")

    def delete(self, key: str) -> bool:
        self._check_key(key)
        return bool(self._cm.delete_plugin_secret(self._plugin_id, key))


class _IdentityView:
    """Read-only view of SSH identities (``ctx.identities``).

    Lists the keys the identity providers currently expose (e.g. keys loaded
    in the system ssh-agent), paralleling the credential side. Everything is
    answered by the daemon through the typed API — the facade never runs
    ``ssh-add`` or reads a frontend ``IdentityManager``. This is observation
    only — choosing/configuring providers is the user's job, not the plugin's.
    """

    # The daemon registry id of the system ssh-agent provider. The legacy
    # ``provider_name`` on returned ``Identity`` objects stays "system-agent".
    SYSTEM_AGENT_PROVIDER = "auto"

    def __init__(self, client_resolver: Optional[Callable[[], Any]] = None):
        self._client_resolver = client_resolver

    def _client(self) -> Any:
        resolver = self._client_resolver
        if not callable(resolver):
            return None
        try:
            return resolver()
        except Exception:
            return None

    def list(self) -> List["Identity"]:
        """All identities the system ssh-agent currently exposes.

        An empty list means the daemon client is unavailable or the agent
        cannot be reached — never a partial frontend fallback.
        """
        client = self._client()
        if client is None:
            return []
        from ..api.models.identity import ListProviderAgentKeysRequest
        from ..identity import Identity

        try:
            key_list = client.list_provider_agent_keys(
                ListProviderAgentKeysRequest(provider_id=self.SYSTEM_AGENT_PROVIDER)
            )
        except Exception:
            return []
        identities: List[Identity] = []
        for key in key_list.keys:
            fingerprint = key.fingerprint
            identities.append(
                Identity(
                    id=fingerprint,
                    display_name=key.comment or key.key_type or key.fingerprint,
                    fingerprint=fingerprint,
                    provider_name="system-agent",
                )
            )
        return identities

    def is_agent_available(self) -> bool:
        """Whether the system ssh-agent is reachable right now.

        Answered from daemon-owned provider state: the availability flag on
        the registry descriptor for the ``'auto'`` (system ssh-agent)
        provider, even when another provider is selected.
        """
        client = self._client()
        if client is None:
            return False
        try:
            registry = client.get_identity_providers()
        except Exception:
            return False
        if registry is None:
            return False
        for provider in registry.providers:
            if provider.provider_id == self.SYSTEM_AGENT_PROVIDER:
                return bool(provider.available)
        return False


class _SettingStore:
    """Per-plugin config access (``ctx.settings``), namespaced under
    ``plugins.<plugin_id>.<key>`` in the app config. For non-secret data;
    use ``ctx.secrets`` for credentials."""

    def __init__(self, app_config: Any, plugin_id: str, client_getter=None):
        self._config = app_config
        self._plugin_id = plugin_id
        self._client_getter = client_getter

    def _full(self, key: str) -> str:
        return f"plugins.{self._plugin_id}.{key}"

    def _client(self, method: str):
        """The daemon client, or raise — never quietly answer without it.

        Returning ``default`` when the daemon is unreachable is indistinguishable
        from "this key is unset", so a plugin that reads a store at startup and
        writes the whole store back would erase it. Fail loudly instead."""
        client = self._client_getter() if self._client_getter else None
        if client is None or not hasattr(client, method):
            raise BackendUnavailable(
                f"plugin settings need the daemon backend, which is not "
                f"connected. It never is during activate(): read settings "
                f"from your {Events.APP_STARTED!r} handler instead."
            )
        return client

    def get(self, key: str, default: Any = None) -> Any:
        client = self._client("get_plugin_setting")
        return client.get_plugin_setting(self._plugin_id, key, default)

    def set(self, key: str, value: Any) -> None:
        client = self._client("set_plugin_setting")
        client.set_plugin_setting(self._plugin_id, key, value)


@dataclass
class CommandResult:
    """Outcome of ``ctx.run_command``: the remote command's exit code and its
    captured output. ``exit_code`` is -1 when the command could not be run at
    all (unknown connection, ssh missing, timeout)."""
    exit_code: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


class StreamHandle:
    """Handle for a long-lived command started by ``run_command_stream`` /
    ``run_local_command_stream``. Call :meth:`stop` to terminate the process
    and join the reader thread. Safe to call ``stop`` more than once."""

    def __init__(self) -> None:
        self._proc: Any = None
        self._thread: Optional[threading.Thread] = None
        self._cleanup: Optional[Callable[[], None]] = None
        self._remote_cancel: Optional[Callable[[], None]] = None
        self._remote_running = False
        self._remote_finished = False
        self._stopped = False
        self._lock = threading.Lock()

    def _attach(self, proc: Any, thread: threading.Thread,
                cleanup: Optional[Callable[[], None]] = None) -> None:
        self._proc = proc
        self._thread = thread
        self._cleanup = cleanup

    def _attach_remote(self, cancel: Callable[[], None]) -> None:
        self._remote_cancel = cancel
        self._remote_running = not self._remote_finished

    def _finish_remote(self) -> None:
        with self._lock:
            self._remote_running = False
            self._remote_finished = True
            self._remote_cancel = None

    @property
    def running(self) -> bool:
        with self._lock:
            if self._stopped:
                return False
            proc = self._proc
            remote_running = self._remote_running
        return remote_running or (proc is not None and proc.poll() is None)

    def stop(self) -> None:
        """Terminate the stream process (if still running) and wait for the
        reader thread. Idempotent."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            proc = self._proc
            thread = self._thread
            cleanup = self._cleanup
            remote_cancel = self._remote_cancel
            self._cleanup = None
            self._remote_cancel = None
            self._remote_running = False
        if remote_cancel is not None:
            try:
                remote_cancel()
            except Exception:  # noqa: BLE001
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            try:
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=3)
        if cleanup is not None:
            try:
                cleanup()
            except Exception:  # noqa: BLE001
                pass


@dataclass
class HttpResponse:
    """Result of an ``ctx.http`` call."""
    status: int
    text: str = ""
    headers: Dict[str, str] = field(default_factory=dict)

    def json(self) -> Any:
        import json as _json
        return _json.loads(self.text)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


class _FilesFacade:
    """Sandboxed file access (``ctx.files``) rooted at the plugin's own data
    directory (``ctx.data_dir``). All paths are resolved relative to that root
    and escapes (``..`` / absolute paths leaving the root) are rejected, so a
    plugin can persist caches/state without hand-rolling XDG paths."""

    def __init__(self, root_getter: Callable[[], str]):
        self._root_getter = root_getter

    def path(self, rel: str) -> str:
        """Absolute path for ``rel`` inside the plugin data dir (creating the
        dir). Raises ValueError if ``rel`` would escape the data dir."""
        import os
        root = self._root_getter()
        full = os.path.realpath(os.path.join(root, rel))
        if full != root and not full.startswith(root + os.sep):
            raise ValueError(f"Path {rel!r} escapes the plugin data directory")
        return full

    def exists(self, rel: str) -> bool:
        import os
        return os.path.exists(self.path(rel))

    def read_text(self, rel: str, encoding: str = "utf-8") -> str:
        with open(self.path(rel), encoding=encoding) as fh:
            return fh.read()

    def read_bytes(self, rel: str) -> bytes:
        with open(self.path(rel), "rb") as fh:
            return fh.read()

    def write_text(self, rel: str, data: str, encoding: str = "utf-8") -> None:
        import os
        full = self.path(rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding=encoding) as fh:
            fh.write(data)

    def write_bytes(self, rel: str, data: bytes) -> None:
        import os
        full = self.path(rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(data)


class _HttpFacade:
    """Minimal blocking HTTP client (``ctx.http``) over urllib so plugins
    don't hand-roll requests. Blocking — call from a worker thread and marshal
    results back with ``ctx.run_on_ui_thread``."""

    def get(self, url: str, *, headers: Optional[Dict[str, str]] = None,
            timeout: float = 30) -> HttpResponse:
        return self._request("GET", url, headers=headers, timeout=timeout)

    def post(self, url: str, *, data: Optional[bytes] = None,
             json: Any = None, headers: Optional[Dict[str, str]] = None,
             timeout: float = 30) -> HttpResponse:
        body = data
        hdrs = dict(headers or {})
        if json is not None:
            import json as _json
            body = _json.dumps(json).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        return self._request("POST", url, data=body, headers=hdrs,
                             timeout=timeout)

    @staticmethod
    def _request(method: str, url: str, *, data: Optional[bytes] = None,
                 headers: Optional[Dict[str, str]] = None,
                 timeout: float = 30) -> HttpResponse:
        import urllib.request
        import urllib.error
        if not str(url).lower().startswith(("http://", "https://")):
            raise ValueError("ctx.http only supports http(s) URLs")
        req = urllib.request.Request(url, data=data, method=method,
                                     headers=dict(headers or {}))
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                status = getattr(resp, "status", None)
                if status is None and hasattr(resp, "getcode"):
                    status = resp.getcode()
                return HttpResponse(
                    status=int(status or 0),
                    text=raw.decode("utf-8", "replace"),
                    headers={k: v for k, v in resp.headers.items()})
        except urllib.error.HTTPError as exc:
            raw = exc.read() if hasattr(exc, "read") else b""
            return HttpResponse(status=exc.code,
                                text=raw.decode("utf-8", "replace"),
                                headers={k: v for k, v in (exc.headers or {}).items()})


# --- plugin-requested local port forwards (ctx.ensure_local_forward) ------
# Keyed by (nickname, remote_port). The daemon owns the forwarding process;
# this cache only keeps the presentation-side port lookup stable.
@dataclass
class _Forward:
    local_port: int


_FORWARDS: Dict[Tuple[str, int], _Forward] = {}
_FORWARDS_LOCK = threading.Lock()


class PluginContext:
    """Capabilities handed to a plugin on activation.

    Deliberately narrow: plugins get *named* abilities, never raw access
    to windows, the keyring, or private modules. Grow this by adding
    methods, not by exposing internals.

    One context is created per plugin, so ``plugin_id`` is known and the
    ``secrets``/``settings`` accessors are auto-scoped.

    Lifecycle: ``activate(ctx)`` is for registration only — register
    protocols/pages, subscribe to events. Live UI, terminal, and
    key-generation calls (``ui.open_page``/``ui.notify``, ``open_connection``,
    ``generate_key``) are valid only after the ``app_started`` event; calls
    made earlier are safely queued where possible.

    Everything the daemon owns — ``settings``, ``secrets``, ``identities``,
    ``add_connection``/``update_connection``, key operations — is likewise
    valid only from ``app_started`` onwards, and raises
    :class:`BackendUnavailable` (or an equivalent ``RuntimeError``) before
    then. The daemon client is selected on a background thread while the
    window is being built, so it does not exist during ``activate()``;
    ``app_started`` is deliberately held until that selection resolves.
    The GTK loader does not abandon a user plugin whose ``activate()`` hits
    that error: it retries the activation once, just before ``app_started``,
    when the client exists. Read settings from ``app_started`` when you can —
    the daemon process that launches a protocol plugin has no client to retry
    against.
    Key operations need one thing more — the daemon-confirmed operation mode,
    which can land shortly after ``app_started`` — so ``list_keys()`` may still
    report an empty list on the event itself.
    """

    def __init__(self, *, plugin_id: str, app_config: Any,
                 connection_manager: Any, protocol_registry: Any,
                 host: Any = None):
        self.plugin_id = plugin_id
        # Kept as live attributes: the built-in SSH backend reads them in
        # build_spawn(). Treat as an advanced escape hatch in plugins.
        self.config = app_config
        self.connection_manager = connection_manager
        self._protocols = protocol_registry
        self._host = host

        self.events = _EventsFacade(host.events, plugin_id) if host is not None else None
        self.ui = _UiFacade(host.ui, plugin_id) if host is not None else None
        self.secrets = _SecretStore(connection_manager, plugin_id)
        client_resolver = getattr(host, "daemon_client", None)
        self.identities = _IdentityView(
            client_resolver if callable(client_resolver) else None
        )
        self.settings = _SettingStore(
            app_config,
            plugin_id,
            lambda: self._host.daemon_client() if self._host is not None else None,
        )
        # Self-contained helpers (no host needed) — available even in for_spawn.
        self.files = _FilesFacade(self._data_dir)
        self.http = _HttpFacade()

    def daemon_client(self) -> Optional[Any]:
        """Return the live typed daemon client, or ``None`` if unavailable.

        Plugin UI code must use this path for authoritative SSH state and
        protected secret operations.  The compatibility connection manager is
        not a backend authority.
        """
        return self._host.daemon_client() if self._host is not None else None

    @classmethod
    def for_spawn(cls, *, plugin_id: str, app_config: Any,
                  connection_manager: Any, protocol_registry: Any) -> "PluginContext":
        """Build a host-less context for ProtocolBackend.build_spawn().

        Created by the daemon at launch time, scoped to the plugin that
        registered the protocol. ``events``/``ui`` are None. ``secrets`` and
        ``settings`` exist but are unusable: there is no host to reach the
        backend through, and the daemon's credential shim has no plugin-secret
        lookup. build_spawn must work from ``connection.data`` alone."""
        return cls(plugin_id=plugin_id, app_config=app_config,
                   connection_manager=connection_manager,
                   protocol_registry=protocol_registry, host=None)

    @classmethod
    def for_editor(cls, *, plugin_id: str, protocol_registry: Any) -> "PluginContext":
        """Build a host-less context for FieldSpec.suggest() in the editor.

        Like :meth:`for_spawn` there is no host behind it; it exists so a
        suggestion provider can run a local tool (``run_local_command``).
        """
        return cls(plugin_id=plugin_id, app_config=None, connection_manager=None,
                   protocol_registry=protocol_registry, host=None)

    # --- registration -------------------------------------------------
    def register_protocol(self, backend: ProtocolBackend) -> None:
        self._protocols.register(backend, plugin_id=self.plugin_id)

    # --- connections --------------------------------------------------
    def add_connection(self, data: Dict[str, Any]) -> "ConnectionInfo":
        """Create and persist a new connection (used by provider plugins,
        e.g. VPS provisioning). Returns a read-only ``ConnectionInfo``; raises
        ValueError if the data is invalid (including a duplicate nickname)."""
        conn = self.connection_manager.add_connection_from_data(data)
        return ConnectionInfo.from_connection(conn)

    def update_connection(self, nickname: str, data: Dict[str, Any]) -> bool:
        """Update an existing connection (by nickname) in place — rewrites its
        stored settings and re-stores its password. Returns False if no
        connection with that nickname exists. Use together with
        ``add_connection`` to refresh a provisioned host whose address or
        credentials changed (e.g. a workspace was stopped and restarted)."""
        conn = self.connection_manager.find_connection_by_nickname(nickname)
        if conn is None:
            return False
        return bool(self.connection_manager.update_connection(conn, dict(data)))

    def delete_connection(self, nickname: str) -> bool:
        """Delete a saved connection by nickname (API >= 1.17), as the
        connection list's Delete does: its saved password goes with it, and
        its open terminals stay as they are. Returns False if no connection
        has that nickname. For provider plugins removing hosts that no longer
        exist (e.g. a workspace that ended); delete only connections your
        plugin made."""
        conn = self.connection_manager.find_connection_by_nickname(nickname)
        if conn is None:
            return False
        delete = getattr(self.connection_manager, "delete_connection", None)
        if not callable(delete):
            return False
        return bool(delete(conn))

    def list_connections(self) -> List["ConnectionInfo"]:
        """Return a read-only snapshot of every saved connection as
        ``ConnectionInfo`` objects. Safe to call any time after load (it reads
        the persisted list, not live UI). Use it to drive a dashboard, an
        export, or a 'apply to existing' action; subscribe to the
        ``connection_*`` events to keep a derived view fresh."""
        conns = getattr(self.connection_manager, "connections", None) or []
        return [ConnectionInfo.from_connection(c) for c in conns]

    def open_connection(self, nickname: str) -> bool:
        """Open a terminal tab for an existing connection (by nickname).
        Returns False if unknown or the UI isn't ready. Valid after
        ``app_started``."""
        return self._host.open_connection(nickname) if self._host is not None else False

    def open_split_view(self, targets: List[Any], *, title: Optional[str] = None) -> bool:
        """Open several hosts in one split view, a pane each (API >= 1.18).

        Each target is a saved connection's nickname, or connection data (as
        ``open_unsaved_connection`` takes it) for a host opened without
        saving it. ``title`` names the tab. Many targets at once ask the user
        first, as opening a group does. Returns False if none could be
        prepared or the UI isn't ready. Valid after ``app_started``."""
        if self._host is None:
            return False
        opener = getattr(self._host, "open_split_view", None)
        return bool(opener(list(targets or ()), title)) if callable(opener) else False

    def open_files(self, nickname: str) -> bool:
        """Open sshPilot's file manager on a saved connection, as its Manage
        Files does (API >= 1.18). Returns False if no connection has that
        nickname or the UI isn't ready. Valid after ``app_started``."""
        if self._host is None:
            return False
        opener = getattr(self._host, "open_files", None)
        return bool(opener(nickname)) if callable(opener) else False

    def open_unsaved_connection(self, data: Dict[str, Any], *, files: bool = False) -> bool:
        """Open a terminal on a host without saving it (API >= 1.17); with
        ``files=True`` (API >= 1.18) the file manager instead.

        ``data`` is what ``add_connection`` takes (``nickname`` becomes the
        tab title). The connection goes through the same unsaved path as
        ``ssh user@host`` typed into the search box: the daemon registers it
        for this run only and writes nothing, so it never appears in the
        connection list or the SSH config, and it still opens over the native
        SSH path (ProxyCommand and the rest of ``extra_ssh_config`` apply, the
        user's ``Host *`` blocks too). For provider plugins whose hosts come
        and go and that the user would rather not see listed. Returns False
        if the UI isn't ready or ``data`` names no host. Valid after
        ``app_started``."""
        if self._host is None:
            return False
        opener = getattr(self._host, "open_unsaved_connection", None)
        if not callable(opener):
            return False
        return bool(opener(data, files=True) if files else opener(data))

    def open_command_terminal(self, nickname: str, remote_command: str,
                              *, title: Optional[str] = None,
                              pty_prompt: Optional[str] = None,
                              pty_response: Optional[str] = None) -> bool:
        """Open a new terminal tab that runs ``remote_command`` on the host of
        the connection ``nickname`` (API >= 1.6).

        The command runs over the app's single native SSH path (the same
        ``~/.ssh/config`` / ProxyJump / stored-credential handling as a normal
        session) — no new transport is introduced. Use this for streamed or
        interactive output that ``run_command`` (one-shot, captured) cannot
        show, e.g. ``docker logs -f``, ``docker exec -it <c> sh``, or live
        ``docker stats``. ``title`` overrides the tab title.

        ``pty_prompt``/``pty_response`` arm a one-shot auto-fill: the first time
        ``pty_prompt`` appears in the terminal output, ``pty_response`` (plus a
        newline) is typed into the PTY — used to answer a remote ``sudo``
        password prompt without the secret ever touching a command line.

        Returns False if the connection is unknown, the command is empty, or the
        UI isn't ready. Valid after ``app_started``."""
        if self._host is None:
            return False
        return self._host.open_command_terminal(
            nickname, remote_command, title=title,
            pty_prompt=pty_prompt, pty_response=pty_response)

    def open_local_command_terminal(self, command: str, *,
                                    title: Optional[str] = None,
                                    pty_prompt: Optional[str] = None,
                                    pty_response: Optional[str] = None) -> bool:
        """Open a local terminal tab and run ``command`` in its shell (API >= 1.11).

        Use this for streamed or interactive local output. In Flatpak the
        existing local-terminal host bridge is reused, so the command runs on
        the host rather than inside the sandbox. ``pty_prompt`` /
        ``pty_response`` have the same one-shot auto-fill semantics as
        :meth:`open_command_terminal`.
        """
        if self._host is None:
            return False
        return self._host.open_local_command_terminal(
            command, title=title,
            pty_prompt=pty_prompt, pty_response=pty_response)

    # --- groups -------------------------------------------------------
    def create_group(self, name: str, color: Optional[str] = None) -> Optional[str]:
        """Find-or-create a sidebar group by display name; return its id
        (None if the UI isn't ready). Idempotent — safe to call on every
        provision. Valid after ``app_started``."""
        return self._host.ensure_group(name, color) if self._host is not None else None

    def add_connection_to_group(self, nickname: str, group_id: str) -> bool:
        """Add an existing connection to a group and refresh the sidebar.
        Returns False if unknown / UI not ready. Valid after ``app_started``."""
        return (self._host.add_connection_to_group(nickname, group_id)
                if self._host is not None else False)

    def add_connection_group(self, group_name: str,
                             connections: List[Dict[str, Any]],
                             color: Optional[str] = None):
        """Convenience for multi-node provisioning: ensure a group, create
        each connection (reusing any that already exist by nickname), assign
        them to the group, and refresh the sidebar ONCE. Returns
        ``(group_id, [ConnectionInfo])`` (group_id is None if the UI isn't
        ready). Valid after ``app_started``."""
        group_id = self.create_group(group_name, color)
        infos: List["ConnectionInfo"] = []
        for data in connections:
            nickname = (data.get("nickname") or data.get("host") or "").strip()
            try:
                infos.append(self.add_connection(data))
            except ValueError:
                existing = self.connection_manager.find_connection_by_nickname(nickname)
                if existing is not None:
                    infos.append(ConnectionInfo.from_connection(existing))
            if group_id and nickname and self._host is not None:
                self._host.add_connection_to_group(nickname, group_id, rebuild=False)
        if group_id and self._host is not None:
            self._host.rebuild_sidebar()
        return group_id, infos

    # --- keys ---------------------------------------------------------
    def generate_key(self, name: str, **kwargs) -> Optional[str]:
        """Generate an SSH key via the app's key manager and return its
        private-key path (None on failure). Accepts the same keyword args as
        the key manager (``key_type``, ``key_size``, ``comment``,
        ``encrypted``). Protected input is collected by the daemon interaction
        flow. Valid after ``app_started``."""
        return self._host.generate_key(name, **kwargs) if self._host is not None else None

    def list_keys(self) -> List[Dict[str, str]]:
        """List SSH keys known to the app's key manager as
        ``[{"private_path", "public_path"}]``. Empty if the UI isn't ready.
        Valid after ``app_started``."""
        return self._host.list_keys() if self._host is not None else []

    def delete_key(self, private_path: str) -> bool:
        """Delete a daemon-managed key using the legacy path signature.

        The path is compatibility input only; the host resolves it against
        daemon-listed key metadata and delegates deletion by opaque key id.
        Valid after ``app_started``.
        """
        return (self._host.delete_key(private_path)
                if self._host is not None else False)

    # --- remote commands & ssh config ---------------------------------
    def run_command(self, nickname: str, command: str, *,
                    timeout: float = 30,
                    input: Optional[str] = None,
                    reuse_login: bool = False,
                    slow: bool = False) -> "CommandResult":
        """Run a one-shot command on a saved connection and capture its output.

        Reuses the daemon's native SSH/auth path, so ProxyJump, ports,
        identities and stored credentials all apply. **Blocking** — call from a
        worker thread and marshal UI work back via ``run_on_ui_thread``.
        Returns a ``CommandResult`` (``exit_code == -1`` means it could not be
        launched).

        ``input`` is written to the remote command's stdin (e.g. a password for
        ``sudo -S``); the SSH transport itself is non-interactive (no PTY).

        ``reuse_login`` (API >= 1.20) is for a host asked again and again: the
        command runs on a login that stays open until nothing has used it for
        a minute, instead of a new one. Set ``slow`` on a command that may
        take long, so that quick ones never wait for it. A login keeps the
        groups the user had when it was made."""
        client = self._host.daemon_client() if self._host is not None else None
        if client is None:
            return CommandResult(-1, "", "The daemon is unavailable")
        try:
            connection = next(
                (item for item in client.list_connections() if item.nickname == nickname),
                None,
            )
        except Exception as exc:  # noqa: BLE001
            return CommandResult(-1, "", str(exc))
        if connection is None:
            logger.debug("run_command(%r): no such connection", nickname)
            return CommandResult(-1, "", f"No connection named {nickname!r}")
        try:
            from ..api.models.broadcast import (
                BroadcastCommandRequest, BroadcastExecutionPolicy,
            )
            summary = client.start_broadcast_command(
                BroadcastCommandRequest(
                    (connection.id,),
                    command,
                    BroadcastExecutionPolicy(
                        concurrency_limit=1,
                        timeout_seconds=timeout,
                        require_master=reuse_login,
                        slow=slow,
                    ),
                ),
                input=input,
            )
            close_prompts = self._present_prompts(summary.operation.operation_id)
            try:
                return self._await_command(client, summary, timeout)
            finally:
                close_prompts()
        except Exception as exc:  # noqa: BLE001 — surface as a failed result
            logger.debug("run_command(%r) failed: %s", nickname, exc,
                         exc_info=True)
            return CommandResult(-1, "", str(exc))

    def _present_prompts(self, operation_id: Any) -> Callable[[], None]:
        """Show this command's daemon prompts (a new host's key, a password
        that is not stored) on screen; returns the function that stops."""
        present = getattr(self._host, "present_operation_prompts", None)
        if present is None:
            return lambda: None
        try:
            return present(operation_id)
        except Exception:  # noqa: BLE001
            logger.debug("Could not present prompts for %s", operation_id, exc_info=True)
            return lambda: None

    @staticmethod
    def _await_command(client: Any, summary: Any, timeout: float) -> "CommandResult":
        """Poll a started one-shot command until it ends or *timeout* passes."""
        import time

        deadline = time.monotonic() + timeout
        while summary.operation.state.value not in {"succeeded", "failed", "cancelled"}:
            if time.monotonic() >= deadline:
                client.cancel_broadcast_command(summary.operation.operation_id)
                return CommandResult(-1, "", "Command timed out")
            time.sleep(0.05)
            summary = client.get_broadcast_command(summary.operation.operation_id)
        target = summary.targets[0]
        return CommandResult(target.exit_code if target.exit_code is not None else -1,
                             target.stdout, target.stderr)

    def run_local_command(self, command: str, *, timeout: float = 30,
                          input: Optional[str] = None) -> "CommandResult":
        """Run a local shell command and capture its output (API >= 1.11).

        **Blocking** — call from a worker thread. In Flatpak the command is run
        on the host via ``flatpak-spawn --host``. This is a local execution API;
        remote commands must continue to use :meth:`run_command`.
        """
        from ._command_failure import LocalCommandFailure, LocalCommandFailureReason

        # Preserve the public plugin contract, including its legacy stderr.
        # Built-in suggestions use the private path so these sentences never
        # become their display diagnostics.
        try:
            return self._run_local_command(command, timeout=timeout, input=input)
        except LocalCommandFailure as failure:
            messages = {
                LocalCommandFailureReason.EMPTY_COMMAND: "Command is empty",
                LocalCommandFailureReason.HOST_EXECUTOR_UNAVAILABLE:
                    "flatpak-spawn is unavailable; cannot run host command",
                LocalCommandFailureReason.TIMED_OUT: "Command timed out",
            }
            return CommandResult(-1, "", messages.get(failure.reason, failure.diagnostic))

    def _run_local_command(self, command: str, *, timeout: float = 30,
                           input: Optional[str] = None) -> "CommandResult":
        """Internal execution path: local failures have structured reasons."""
        import os
        import shutil
        import subprocess
        from ..platform_utils import is_flatpak
        from ._command_failure import LocalCommandFailure, LocalCommandFailureReason

        if not command or not str(command).strip():
            logger.debug("run_local_command: empty command")
            raise LocalCommandFailure(LocalCommandFailureReason.EMPTY_COMMAND)
        argv = _local_shell_argv(str(command))
        if is_flatpak():
            spawn = shutil.which("flatpak-spawn")
            if spawn is None:
                raise LocalCommandFailure(
                    LocalCommandFailureReason.HOST_EXECUTOR_UNAVAILABLE,
                    program="flatpak-spawn",
                )
            argv = [spawn, "--host", "sh", "-lc", str(command)]
        logger.debug(
            "run_local_command timeout=%s stdin=%s: %s",
            timeout, "yes" if input else "no", command,
        )
        try:
            result = subprocess.run(
                argv, env=os.environ.copy(), capture_output=True, text=True,
                timeout=timeout, check=False, input=input, **_spawn_kwargs())
            logger.debug(
                "run_local_command exit=%s stdout=%dB stderr=%dB",
                result.returncode,
                len(result.stdout or ""), len(result.stderr or ""),
            )
            if result.returncode != 0 and (result.stderr or result.stdout):
                logger.debug(
                    "run_local_command failure output: %.800s",
                    (result.stderr or result.stdout or "").strip(),
                )
            return CommandResult(result.returncode, result.stdout, result.stderr)
        except subprocess.TimeoutExpired as exc:
            logger.debug("run_local_command timed out after %ss: %s",
                         timeout, command)
            raise LocalCommandFailure(LocalCommandFailureReason.TIMED_OUT) from exc
        except Exception as exc:  # noqa: BLE001 — surface as a failed result
            logger.debug("run_local_command failed: %s", exc, exc_info=True)
            raise LocalCommandFailure(
                LocalCommandFailureReason.START_FAILED, diagnostic=str(exc),
            ) from exc

    # --- streaming commands (API >= 1.13) --------------------------------
    def run_command_stream(
            self, nickname: str, command: str, *,
            on_line: Callable[[str], None],
            on_done: Optional[Callable[[int], None]] = None,
            input: Optional[str] = None,
            reuse_login: bool = False) -> StreamHandle:
        """Start a long-lived remote command and deliver stdout/stderr lines.

        Reuses the daemon's native SSH/auth path as :meth:`run_command`. There
        is no timeout — the caller must
        :meth:`StreamHandle.stop` when finished (e.g. page unmap, selection
        change). ``on_line`` / ``on_done`` are invoked on the UI thread via
        :meth:`run_on_ui_thread`. ``reuse_login`` (API >= 1.20): as for
        :meth:`run_command`, always as a slow command.

        If the command cannot be started, ``on_done(-1)`` is scheduled and the
        returned handle is already stopped.
        """
        handle = StreamHandle()
        client = self._host.daemon_client() if self._host is not None else None
        if client is None:
            self._finish_local_stream_early(handle, on_done, -1)
            return handle
        try:
            connection = next(
                (item for item in client.list_connections() if item.nickname == nickname),
                None,
            )
        except Exception:
            connection = None
        if connection is None:
            logger.debug("run_command_stream(%r): no such connection", nickname)
            self._finish_local_stream_early(handle, on_done, -1)
            return handle
        try:
            from ..api.models.broadcast import (
                BroadcastCommandRequest, BroadcastExecutionPolicy,
            )
            summary = client.start_broadcast_command(
                BroadcastCommandRequest(
                    (connection.id,),
                    command,
                    BroadcastExecutionPolicy(
                        concurrency_limit=1,
                        timeout_seconds=None,
                        require_master=reuse_login,
                        slow=True,
                    ),
                ),
                input=input,
            )
            operation_id = summary.operation.operation_id
            close_prompts = self._present_prompts(operation_id)
            # Partial lines as fragments (a long line without newlines was
            # re-concatenated on every chunk: quadratic), flushed at a cap.
            line_buffers: Dict[str, List[str]] = {"stdout": [], "stderr": []}
            line_sizes = {"stdout": 0, "stderr": 0}

            def _emit_lines(lines: List[str]) -> None:
                # Broadcast output is chunked, not line-oriented. One UI
                # callback per chunk, not per line: a host printing many short
                # lines queued an idle callback each and froze the window.
                if not lines:
                    return

                def _deliver() -> None:
                    for line in lines:
                        on_line(line.rstrip("\r"))

                self.run_on_ui_thread(_deliver)

            def _on_output(stream: str, text: str) -> None:
                parts = text.split("\n")
                ready: List[str] = []
                for part in parts[:-1]:
                    line_buffers[stream].append(part)
                    ready.append("".join(line_buffers[stream]))
                    line_buffers[stream] = []
                    line_sizes[stream] = 0
                tail = parts[-1]
                if tail:
                    line_buffers[stream].append(tail)
                    line_sizes[stream] += len(tail)
                    if line_sizes[stream] > _STREAM_MAX_LINE:
                        ready.append("".join(line_buffers[stream]))
                        line_buffers[stream] = []
                        line_sizes[stream] = 0
                _emit_lines(ready)

            def _flush_output() -> None:
                ready = []
                for stream in ("stdout", "stderr"):
                    if line_buffers[stream]:
                        ready.append("".join(line_buffers[stream]))
                    line_buffers[stream] = []
                    line_sizes[stream] = 0
                _emit_lines(ready)

            def _on_done(code):
                _flush_output()
                close_prompts()
                handle._finish_remote()
                if on_done is not None:
                    self.run_on_ui_thread(on_done, code)

            subscription = client.subscribe_broadcast_output(
                operation_id,
                _on_output,
                _on_done,
            )
            handle._attach_remote(
                lambda: (client.cancel_broadcast_command(operation_id),
                         subscription.close(), close_prompts())
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("run_command_stream(%r) failed: %s", nickname, exc,
                         exc_info=True)
            self._finish_local_stream_early(handle, on_done, -1)
        return handle

    def run_local_command_stream(
            self, command: str, *,
            on_line: Callable[[str], None],
            on_done: Optional[Callable[[int], None]] = None,
            input: Optional[str] = None) -> StreamHandle:
        """Start a long-lived local shell command and deliver output lines.

        Flatpak-host aware (same as :meth:`run_local_command`). No timeout —
        call :meth:`StreamHandle.stop` when finished. Callbacks run on the UI
        thread.
        """
        handle = StreamHandle()
        import os
        import shutil
        from ..platform_utils import is_flatpak

        if not command or not str(command).strip():
            logger.debug("run_local_command_stream: empty command")
            self._finish_local_stream_early(handle, on_done, -1)
            return handle
        argv = _local_shell_argv(str(command))
        if is_flatpak():
            spawn = shutil.which("flatpak-spawn")
            if spawn is None:
                self._finish_local_stream_early(handle, on_done, -1)
                return handle
            argv = [spawn, "--host", "sh", "-lc", str(command)]
        logger.debug(
            "run_local_command_stream stdin=%s: %s",
            "yes" if input else "no", command,
        )
        try:
            self._spawn_local_stream(
                handle, argv, os.environ.copy(), on_line=on_line,
                on_done=on_done, input_text=input)
        except Exception as exc:  # noqa: BLE001
            logger.debug("run_local_command_stream failed: %s", exc,
                         exc_info=True)
            self._finish_local_stream_early(handle, on_done, -1)
        return handle

    def _finish_local_stream_early(
            self, handle: StreamHandle,
            on_done: Optional[Callable[[int], None]],
            exit_code: int) -> None:
        handle.stop()  # mark stopped before any reader starts
        if on_done is not None:
            self.run_on_ui_thread(on_done, exit_code)

    def _spawn_local_stream(
            self, handle: StreamHandle, argv: "List[str] | str", env: dict, *,
            on_line: Callable[[str], None],
            on_done: Optional[Callable[[int], None]],
            input_text: Optional[str] = None,
            cleanup: Optional[Callable[[], None]] = None) -> None:
        import subprocess
        proc = subprocess.Popen(
            argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            text=True, bufsize=1, **_spawn_kwargs(),
        )
        if input_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(input_text)
                proc.stdin.close()
            except Exception:  # noqa: BLE001
                pass

        def reader() -> None:
            exit_code = -1
            try:
                assert proc.stdout is not None
                for raw in proc.stdout:
                    if handle._stopped:  # noqa: SLF001 — same-module flag
                        break
                    line = raw.rstrip("\n\r")
                    self.run_on_ui_thread(on_line, line)
            except Exception as exc:  # noqa: BLE001
                logger.debug("stream reader error: %s", exc, exc_info=True)
            finally:
                try:
                    if proc.stdout is not None:
                        proc.stdout.close()
                except Exception:  # noqa: BLE001
                    pass
                code = proc.poll()
                if code is None:
                    try:
                        proc.wait(timeout=1)
                    except Exception:  # noqa: BLE001
                        pass
                    code = proc.poll()
                exit_code = code if code is not None else -1
                if cleanup is not None:
                    try:
                        cleanup()
                    except Exception:  # noqa: BLE001
                        pass
                if on_done is not None:
                    self.run_on_ui_thread(on_done, exit_code)

        thread = threading.Thread(target=reader, daemon=True)
        handle._attach(proc, thread, cleanup=None)  # cleanup runs in reader
        thread.start()

    def acquire_multiplex(self, nickname: str) -> None:
        """Deprecated compatibility no-op; transport reuse is daemon-owned."""
        del nickname

    def release_multiplex(self, nickname: str) -> None:
        """Deprecated compatibility no-op; transport reuse is daemon-owned."""
        del nickname

    def _daemon_client_for_forwards(self):
        """Return the live API client from the plugin host / main window."""

        host = self._host
        if host is None:
            return None
        resolver = getattr(host, "daemon_client", None)
        if callable(resolver):
            return resolver()
        client = getattr(host, "client", None)
        if client is not None:
            return client
        window = getattr(host, "window", None)
        return getattr(window, "client", None) if window is not None else None

    def _open_daemon_local_forward(
        self,
        connection: Any,
        remote_port: int,
        timeout: float,
    ) -> int:
        """Open a daemon-owned local forward. Raises ``RuntimeError`` on failure.

        Never returns ``None`` and never falls back to a frontend SSH process.
        """

        import time

        from ..api.capabilities import Capability as ApiCapability
        from ..api.daemon_client import DaemonClient
        from ..api.models.operations import ForwardState, ForwardType, OpenForwardRequest
        from ..extended_service_policy import (
            daemon_forward_unavailable_message,
            format_forward_failure_detail,
        )
        from ..port_utils import allocate_ephemeral_local_port, find_available_port

        client = self._daemon_client_for_forwards()
        if not isinstance(client, DaemonClient):
            raise RuntimeError(
                daemon_forward_unavailable_message(
                    detail="no DaemonClient is available"
                )
            )
        try:
            supported = client.get_capabilities().supported
        except Exception as exc:
            raise RuntimeError(
                daemon_forward_unavailable_message(
                    detail=f"capabilities unavailable ({type(exc).__name__})"
                )
            ) from exc
        required = {
            ApiCapability.FORWARDS_READ,
            ApiCapability.FORWARDS_WRITE,
            ApiCapability.FORWARDS_LOCAL,
        }
        missing = required - supported
        if missing:
            names = ", ".join(sorted(c.value for c in missing))
            raise RuntimeError(
                daemon_forward_unavailable_message(
                    detail=f"missing capabilities: {names}"
                )
            )
        connection_id = str(
            getattr(connection, "id", None)
            or getattr(connection, "nickname", None)
            or ""
        )
        if not connection_id:
            raise RuntimeError(
                daemon_forward_unavailable_message(
                    detail="connection has no ID"
                )
            )
        local_port = allocate_ephemeral_local_port("127.0.0.1")
        if not local_port:
            local_port = find_available_port(49152)
        if not local_port:
            raise RuntimeError(
                daemon_forward_unavailable_message(detail="no free local port")
            )

        try:
            summary = client.open_forward(
                OpenForwardRequest(
                    connection_id=connection_id,
                    type=ForwardType.LOCAL,
                    bind_host="127.0.0.1",
                    bind_port=int(local_port),
                    destination_host="127.0.0.1",
                    destination_port=int(remote_port),
                )
            )
        except Exception as exc:
            raise RuntimeError(f"open_forward failed: {exc}") from exc
        deadline = time.monotonic() + max(1.0, float(timeout))
        forward_id = summary.id
        while time.monotonic() < deadline:
            try:
                current = client.get_forward(forward_id)
            except Exception as exc:
                raise RuntimeError(f"get_forward failed: {exc}") from exc
            if current.state is ForwardState.ACTIVE:
                with _FORWARDS_LOCK:
                    _FORWARDS[(getattr(connection, "nickname", ""), int(remote_port))] = _Forward(
                        int(current.bind_port or local_port)
                    )
                return int(current.bind_port or local_port)
            if current.state in {ForwardState.FAILED, ForwardState.CLOSED}:
                raise RuntimeError(format_forward_failure_detail(current))
            time.sleep(0.1)
        raise RuntimeError(
            f"timed out waiting for forward {forward_id} to become ACTIVE "
            f"(local {local_port} -> 127.0.0.1:{remote_port})"
        )

    def ensure_local_forward(self, nickname: str, remote_port: int, *,
                             timeout: float = 15) -> int:
        """Return a local TCP port forwarded to ``localhost:remote_port`` on the
        connection's host (API >= 1.12), establishing it through the daemon's
        forwarding service. **Blocking** — call from a worker thread. Raises
        ``RuntimeError`` on failure.
        """

        from ..api.daemon_client import DaemonClient
        client = self._daemon_client_for_forwards()
        if not isinstance(client, DaemonClient):
            from ..extended_service_policy import daemon_forward_unavailable_message
            raise RuntimeError(
                daemon_forward_unavailable_message(
                    detail="no DaemonClient is available"
                )
            )
        connections = client.list_connections()
        connection = next(
            (item for item in connections if item.nickname == nickname), None
        )
        if connection is None:
            raise RuntimeError(f"No connection named {nickname!r}")
        return self._open_daemon_local_forward(
            connection, int(remote_port), timeout
        )

    # --- terminals / sessions -----------------------------------------
    def list_sessions(self) -> List["SessionInfo"]:
        """Return the currently open terminal sessions (empty if UI not ready).
        Each ``SessionInfo`` carries the connection and a ``session_id`` usable
        with ``read_terminal``/``send_terminal``. Valid after ``app_started``."""
        return self._host.list_sessions() if self._host is not None else []

    def read_terminal(self, session_id: str,
                      max_chars: Optional[int] = None) -> Optional[str]:
        """Read the visible/scrollback text of a session's terminal (up to
        ``max_chars`` from the end). None if the session is unknown or the UI
        isn't ready. Valid after ``app_started``."""
        return (self._host.read_terminal(session_id, max_chars)
                if self._host is not None else None)

    def send_terminal(self, session_id: str, text: str) -> bool:
        """Send ``text`` (as keyboard input) to a session's terminal. Returns
        False if the session is unknown or the UI isn't ready. Valid after
        ``app_started``."""
        return (self._host.send_terminal(session_id, text)
                if self._host is not None else False)

    # --- per-plugin data dir ------------------------------------------
    @property
    def data_dir(self) -> str:
        """Absolute path to a private, persistent directory for this plugin
        (created on first access). Backed by the XDG data dir."""
        return self._data_dir()

    def _data_dir(self) -> str:
        import os

        from ..platform.paths import get_data_dir

        # The headless data dir (like the plugin loader's _user_plugin_dir),
        # so it sits beside the installed plugins and needs no GTK/GLib at
        # import time.
        path = os.path.join(get_data_dir(), "plugin-data", self.plugin_id)
        os.makedirs(path, exist_ok=True)
        return path

    # --- threading ----------------------------------------------------
    def run_on_ui_thread(self, fn: Callable, *args) -> None:
        """Schedule ``fn(*args)`` to run on the GTK main thread. Use this to
        return to the UI from a background worker (do network/provisioning
        work off-thread, then marshal UI/connection calls back here)."""
        if self._host is not None:
            self._host.run_on_ui_thread(fn, *args)
        else:
            fn(*args)

    # --- secrets (legacy explicit-id API; prefer ctx.secrets) ----------
    def _check_secret_args(self, plugin_id: str, key: str) -> None:
        if not plugin_id or '/' in plugin_id:
            raise ValueError(f"Invalid plugin id {plugin_id!r}")
        # A plugin may only touch its own namespace — the explicit id can't be
        # used to read/write another plugin's secrets. Use the scoped
        # ``ctx.secrets`` (auto-scoped) instead.
        if plugin_id != self.plugin_id:
            raise ValueError(
                "A plugin may only access its own secrets; use ctx.secrets")
        if not key:
            raise ValueError("Secret key must be non-empty")

    def get_secret(self, plugin_id: str, key: str) -> Optional[str]:
        """Namespaced keyring read. Prefer the scoped ``ctx.secrets.get``."""
        self._check_secret_args(plugin_id, key)
        return self.connection_manager.get_plugin_secret(plugin_id, key)

    def set_secret(self, plugin_id: str, key: str, value: str) -> None:
        """Prefer the scoped ``ctx.secrets.set``."""
        self._check_secret_args(plugin_id, key)
        if not self.connection_manager.store_plugin_secret(plugin_id, key, value):
            raise RuntimeError("No secure storage backend available")

    def delete_secret(self, plugin_id: str, key: str) -> bool:
        """Prefer the scoped ``ctx.secrets.delete``."""
        self._check_secret_args(plugin_id, key)
        return bool(self.connection_manager.delete_plugin_secret(plugin_id, key))


class SshPilotPlugin(abc.ABC):
    """Base class every plugin's entry point must subclass.

    The loader instantiates it with no arguments, then calls
    ``activate(ctx)`` once. ``deactivate()`` is best-effort (app quit or
    plugin disabled in preferences).
    """

    @abc.abstractmethod
    def activate(self, ctx: PluginContext) -> None: ...

    def deactivate(self) -> None:  # noqa: B027 (intentional no-op default)
        pass
