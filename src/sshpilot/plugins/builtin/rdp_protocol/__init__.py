"""RDP protocol plugin: Windows (and xrdp) desktops through FreeRDP 3.

The remote desktop opens in FreeRDP's own window; the session tab runs the
client under the daemon's PTY like every other protocol, so it carries
FreeRDP's log. Where the login and certificate questions appear depends on
the client: ``xfreerdp3`` asks in the tab ("Password:", "Do you trust the
above certificate? (Y/T/N)"), ``sdl-freerdp3`` in dialogs of its own window.

``/from-stdin`` is deliberately never passed: with it, FreeRDP rejects an
unknown certificate outright instead of asking.

A stored password never goes on the command line (``/p:`` is visible to
every local user in the process list). With one, the whole command line is
handed over through ``/args-from:file:`` on a one-shot FIFO in a private
directory: a daemon thread writes it once when FreeRDP opens the FIFO, then
removes it, so nothing is left on disk.

FreeRDP 3 only. Debian/Ubuntu/Arch install ``xfreerdp3``/``sdl-freerdp3``;
Fedora and Homebrew install the unsuffixed names, where ``xfreerdp`` may
still be a FreeRDP 2 build whose options differ, so it must prove its
version first. The SDL client is new in FreeRDP 3, so ``sdl-freerdp`` needs
no check.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import sys
import tempfile
import threading
import time
from gettext import gettext as _
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .._session_failure import BuiltinProtocolError
from .._shell import command_split_diagnostic, split_command
from .._summary import host_port, with_user
from ....api.models.sessions import PluginSessionFailureCode
from ...api import (
    FieldSpec,
    PluginContext,
    ProtocolBackend,
    SpawnSpec,
    SshPilotPlugin,
)

# (program, needs a version check) per client family, preferred name first.
_SDL_CLIENTS: Tuple[Tuple[str, bool], ...] = (
    ("sdl-freerdp3", False),
    ("sdl-freerdp", False),
)
_X11_CLIENTS: Tuple[Tuple[str, bool], ...] = (
    ("xfreerdp3", False),
    ("xfreerdp", True),
)

_SIZE_RE = re.compile(r"^[1-9][0-9]{2,4}x[1-9][0-9]{2,4}$")
# host[:port] — the value lands inside FreeRDP's comma-separated /gateway
# option, so it may not carry separators of its own.
_GATEWAY_RE = re.compile(r"^[^\s,:]+(:[0-9]{1,5})?$")

_SECURITY = ("auto", "nla", "tls", "rdp")
# One display choice (as GNOME Connections offers) instead of switches that
# interact; each maps to the FreeRDP option that produces it.
_DISPLAY_MODES = {"resize": "/dynamic-resolution", "fit": "/smart-sizing",
                  "original": None, "fullscreen": "/f"}
_SCALES = ("125", "150", "175", "200", "250", "300")
_CERT_POLICIES = ("prompt", "tofu", "ignore")

_version_cache: Dict[Tuple[str, ...], bool] = {}

# How long FreeRDP has to open the arguments FIFO before it is withdrawn.
_ARGS_FIFO_DEADLINE = 60.0
_ARGS_FIFO_POLL = 0.05

logger = logging.getLogger(__name__)


def _is_freerdp3(argv: Sequence[str]) -> bool:
    """Whether ``argv --version`` reports FreeRDP 3 (cached per command).

    A local exec, not network I/O; it only runs for an unsuffixed
    ``xfreerdp`` and once per process for each resolved command.
    """
    from .._flatpak import host_binary_version  # noqa: PLC0415

    key = tuple(argv)
    if key not in _version_cache:
        output = host_binary_version(list(argv))
        _version_cache[key] = bool(re.search(r"FreeRDP version 3\.", output))
    return _version_cache[key]


def _prefer_sdl(environment: Dict[str, str]) -> bool:
    """SDL is native on Wayland and on macOS; xfreerdp needs X11/XQuartz."""
    return sys.platform == "darwin" or bool(environment.get("WAYLAND_DISPLAY"))


def _resolve_client(choice: str, environment: Dict[str, str]) -> Optional[List[str]]:
    from .._flatpak import resolve_host_binary  # noqa: PLC0415

    if choice == "sdl":
        families = (_SDL_CLIENTS,)
    elif choice == "x11":
        families = (_X11_CLIENTS,)
    elif _prefer_sdl(environment):
        families = (_SDL_CLIENTS, _X11_CLIENTS)
    else:
        families = (_X11_CLIENTS, _SDL_CLIENTS)
    for family in families:
        for program, check_version in family:
            argv = resolve_host_binary(program)
            if argv and (not check_version or _is_freerdp3(argv)):
                return list(argv)
    return None


def _windows() -> bool:
    """Windows falls back to mstsc (tests patch this, not ``sys``)."""
    return sys.platform == "win32"


def _windows_mstsc() -> str:
    """Windows' built-in Remote Desktop client, used when FreeRDP 3 is absent."""
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    path = os.path.join(root, "System32", "mstsc.exe")
    return path if os.path.isfile(path) else ""


def _one_line(value: str) -> str:
    """*value* without line breaks: each line of an ``.rdp`` file is a setting,
    so one in a saved value would add settings of its own."""
    return "".join(value.splitlines())


def mstsc_settings(data: Dict[str, Any], host: str, port: int) -> List[str]:
    """``.rdp`` file lines for ``mstsc`` from the connection's options.

    mstsc takes no user name or password on its command line; the file
    carries the user, and mstsc asks for (or reuses) the password through
    Windows' own credential prompt. Nothing secret is written.
    """
    address = _one_line(_server_address(host, port))
    lines = [f"full address:s:{address}"]
    username = _one_line(_text(data, "username"))
    domain = _one_line(_text(data, "domain"))
    if username:
        lines.append(f"username:s:{domain + chr(92) + username if domain else username}")
    mode = _display_mode(data)
    lines.append(f"screen mode id:i:{2 if mode == 'fullscreen' else 1}")
    if mode == "fit":
        lines.append("smart sizing:i:1")
    if mode == "resize":
        lines.append("dynamic resolution:i:1")
    size = _text(data, "size")
    if size and _SIZE_RE.match(size):
        width, height = size.split("x")
        lines += [f"desktopwidth:i:{width}", f"desktopheight:i:{height}"]
    if data.get("multimon"):
        lines.append("use multimon:i:1")
    lines.append(f"redirectclipboard:i:{1 if data.get('clipboard', True) else 0}")
    # audiomode 0: play on this computer; 2: do not play.
    lines.append(f"audiomode:i:{0 if data.get('sound', True) else 2}")
    if data.get("microphone"):
        lines.append("audiocapturemode:i:1")
    lines.append(f"redirectprinters:i:{1 if data.get('printer') else 0}")
    return lines


def _mstsc_spawn(connection: Any, data: Dict[str, Any], host: str, port: int,
                 mstsc: str, env: Dict[str, str]) -> SpawnSpec:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(getattr(connection, "nickname", "") or host))
    directory = os.path.join(tempfile.gettempdir(), "sshpilot-rdp")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"{name or 'connection'}.rdp")
    # .rdp files are UTF-16 with a byte-order mark, as mstsc writes them.
    with open(path, "w", encoding="utf-16", newline="\r\n") as handle:
        handle.write("\n".join(mstsc_settings(data, host, port)) + "\n")
    return SpawnSpec(argv=[mstsc, path], env=env)


def _stored_password(connection: Any, ctx: Any) -> str:
    """The connection's saved login password, or ``""``.

    ``ctx.connection_manager`` is the daemon's credential seam at spawn
    time; anything else (no seam, a lookup error) means "none saved", and
    FreeRDP then asks for it.
    """
    manager = getattr(ctx, "connection_manager", None)
    getter = getattr(manager, "get_connection_password", None)
    if not callable(getter):
        return ""
    try:
        return str(getter(connection) or "")
    except Exception:
        logger.debug("RDP password lookup failed", exc_info=True)
        return ""


def _args_fifo_directory() -> Optional[str]:
    """Where the arguments FIFO lives: somewhere FreeRDP can open it.

    A Flatpak's own ``$XDG_RUNTIME_DIR`` is private to the sandbox, while a
    host FreeRDP runs outside it; ``$XDG_RUNTIME_DIR/app/<app-id>`` is the
    part both sides share.
    """
    from .._flatpak import is_flatpak  # noqa: PLC0415

    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        return None
    app_id = os.environ.get("FLATPAK_ID")
    if is_flatpak() and app_id:
        shared = os.path.join(runtime, "app", app_id)
        if os.path.isdir(shared):
            return shared
    return runtime


def _serve_args_once(path: str, payload: bytearray) -> None:
    """Write ``payload`` to the FIFO once, then remove it and its directory.

    Opening for write without a reader fails with ENXIO, so the thread polls
    until FreeRDP opens its end or the deadline passes; either way the FIFO
    is unlinked as soon as the outcome is known.
    """
    fd = -1
    try:
        deadline = time.monotonic() + _ARGS_FIFO_DEADLINE
        while True:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError as exc:
                if exc.errno != errno.ENXIO or time.monotonic() > deadline:
                    logger.warning("FreeRDP did not read its arguments; withdrawn")
                    return
                time.sleep(_ARGS_FIFO_POLL)
        # The reader holds it open now; nobody else needs the name.
        os.unlink(path)
        os.set_blocking(fd, True)
        view = memoryview(payload)
        while view:
            view = view[os.write(fd, view):]
    except OSError:
        logger.warning("Could not hand FreeRDP its arguments", exc_info=True)
    finally:
        if fd >= 0:
            os.close(fd)
        payload[:] = b"\0" * len(payload)
        for remove, target in ((os.unlink, path), (os.rmdir, os.path.dirname(path))):
            try:
                remove(target)
            except OSError:
                pass


def _args_file(arguments: Sequence[str]) -> Optional[str]:
    """Publish ``arguments`` (one per line) on a one-shot FIFO; its path.

    Returns None when an argument cannot be carried: FreeRDP ends the list
    at an empty line and has no escape for a newline inside one.
    """
    if any(not arg or "\n" in arg or "\r" in arg for arg in arguments):
        return None
    if not hasattr(os, "mkfifo"):  # Windows: no named FIFOs
        return None
    directory = tempfile.mkdtemp(prefix="sshpilot-rdp-", dir=_args_fifo_directory())
    path = os.path.join(directory, "args")
    try:
        os.mkfifo(path, 0o600)
    except OSError:
        os.rmdir(directory)
        raise
    payload = bytearray("".join(f"{arg}\n" for arg in arguments).encode("utf-8"))
    threading.Thread(
        target=_serve_args_once, args=(path, payload),
        name="rdp-args", daemon=True,
    ).start()
    return path


def _server_address(host: str, port: int) -> str:
    # A bare IPv6 literal needs brackets before FreeRDP can split the port.
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{host}:{port}"


def _text(data: Dict[str, Any], key: str) -> str:
    return str(data.get(key) or "").strip()


def _display_mode(data: Dict[str, Any]) -> str:
    """The display choice; connections saved before it existed kept two
    switches (full screen, resize with the window), read the same way."""
    mode = _text(data, "display_mode")
    if mode in _DISPLAY_MODES:
        return mode
    if data.get("fullscreen"):
        return "fullscreen"
    return "resize" if data.get("dynamic_resolution", True) else "original"


class RdpProtocolBackend(ProtocolBackend):
    protocol_id = "rdp"
    display_name = "RDP"
    default_port = 3389

    def capabilities(self) -> frozenset:
        return frozenset()

    def connection_fields(self) -> List[FieldSpec]:
        return [
            FieldSpec(key="host", label=_("Host"), kind="text", required=True,
                      placeholder=_("hostname or IP address")),
            FieldSpec(key="port", label=_("Port"), kind="int",
                      default=self.default_port),
            FieldSpec(key="username", label=_("Username"), kind="text",
                      placeholder=_("(asked when connecting)")),
            FieldSpec(key="domain", label=_("Domain"), kind="text"),
            # Stored in secure storage, never in the connection data.
            FieldSpec(key="password", label=_("Password"), kind="password"),
            # The tab needs gtk4-frdp and supports the core options only;
            # "auto" falls back to FreeRDP's window otherwise (rdp_view_policy).
            FieldSpec(key="viewer", label=_("Open in"), kind="choice",
                      default="auto", group="display",
                      choices=[("auto", _("Tab when possible")),
                               ("tab", _("Tab")),
                               ("window", _("FreeRDP window"))]),
            # GNOME Connections' wording: short enough to fit the row.
            FieldSpec(key="display_mode", label=_("Scale mode"), kind="choice",
                      default="resize", group="display",
                      choices=[("resize", _("Resize desktop")),
                               ("fit", _("Fit window")),
                               ("original", _("Original size")),
                               ("fullscreen", _("Full screen"))]),
            FieldSpec(key="size", label=_("Window size"), kind="text",
                      placeholder="1600x900", group="display"),
            # For a HiDPI screen, where a 100% remote desktop is tiny.
            FieldSpec(key="scale", label=_("Remote desktop scaling"), kind="choice",
                      default="", group="display",
                      choices=[("", _("Default (100%)"))]
                      + [(v, f"{v}%") for v in _SCALES]),
            FieldSpec(key="multimon", label=_("Use all monitors"), kind="switch",
                      default=False, group="display"),
            FieldSpec(key="clipboard", label=_("Share clipboard"), kind="switch",
                      default=True, group="devices"),
            FieldSpec(key="sound", label=_("Play remote audio locally"),
                      kind="switch", default=True, group="devices"),
            FieldSpec(key="microphone", label=_("Share microphone"), kind="switch",
                      default=False, group="devices"),
            FieldSpec(key="printer", label=_("Share printers"), kind="switch",
                      default=False, group="devices"),
            FieldSpec(key="shared_folder", label=_("Shared folder"), kind="text",
                      placeholder="~/Public", group="devices"),
            FieldSpec(key="security", label=_("Security"), kind="choice",
                      default="auto", group="advanced",
                      choices=[("auto", _("Negotiate (default)")),
                               ("nla", _("NLA")),
                               ("tls", _("TLS")),
                               ("rdp", _("RDP (legacy)"))]),
            FieldSpec(key="cert_policy", label=_("Server certificate"),
                      kind="choice", default="prompt", group="advanced",
                      choices=[("prompt", _("Ask when unknown or changed")),
                               ("tofu", _("Trust on first use")),
                               ("ignore", _("Ignore (insecure)"))]),
            FieldSpec(key="admin", label=_("Connect to the console session"),
                      kind="switch", default=False, group="advanced"),
            FieldSpec(key="gateway", label=_("RD Gateway"), kind="text",
                      placeholder="gateway.example.com:443", group="advanced"),
            FieldSpec(key="gateway_username", label=_("Gateway username"), kind="text",
                      placeholder=_("(same as the login)"), group="advanced"),
            FieldSpec(key="gateway_domain", label=_("Gateway domain"), kind="text",
                      group="advanced"),
            FieldSpec(key="client", label=_("FreeRDP client"), kind="choice",
                      default="auto", group="advanced",
                      choices=[("auto", _("Automatic")),
                               ("sdl", _("SDL (Wayland, macOS)")),
                               ("x11", _("X11"))]),
            FieldSpec(key="extra_rdp_args", label=_("Extra FreeRDP arguments"),
                      kind="text", placeholder="/network:auto", group="advanced"),
        ]

    def summary(self, data: Dict[str, Any]) -> str:
        return with_user(
            data.get("username"),
            host_port(_text(data, "host") or _text(data, "hostname"),
                      data.get("port"), self.default_port),
        )

    def validate(self, data: Dict[str, Any]) -> List[str]:
        errors: List[str] = []
        if not (_text(data, "host") or _text(data, "hostname")):
            errors.append(_("A host is required."))
        raw_port = data.get("port", self.default_port)
        if raw_port not in (None, ""):
            try:
                if not 0 < int(raw_port) < 65536:
                    errors.append(_("Port must be between 1 and 65535."))
            except (TypeError, ValueError):
                errors.append(_("Port must be a number."))
        size = _text(data, "size")
        if size and not _SIZE_RE.match(size):
            errors.append(_("Window size must look like 1600x900."))
        gateway = _text(data, "gateway")
        if gateway and not _GATEWAY_RE.match(gateway):
            errors.append(_("RD Gateway must be a host name, optionally with :port."))
        # build_spawn only hands FreeRDP a saved password alongside /u:.
        if data.get("password") and not _text(data, "username"):
            errors.append(_("Enter a username to use the saved password."))
        for key, label in (("gateway_username", _("Gateway username")),
                           ("gateway_domain", _("Gateway domain"))):
            if "," in _text(data, key):
                errors.append(_("{field} cannot contain a comma.").format(field=label))
        if "," in _text(data, "shared_folder"):
            errors.append(_("The shared folder path cannot contain a comma."))
        diagnostic = command_split_diagnostic(data.get("extra_rdp_args"))
        if diagnostic:
            errors.append(
                _("{field} could not be parsed: {diagnostic}.").format(
                    field=_("Extra FreeRDP arguments"), diagnostic=diagnostic
                )
            )
        return errors

    def build_spawn(self, connection: Any, ctx: PluginContext) -> SpawnSpec:
        data = getattr(connection, "data", None) or {}
        host = (_text(data, "host") or _text(data, "hostname")
                or str(getattr(connection, "hostname", "") or "").strip()
                or str(getattr(connection, "host", "") or "").strip())
        if not host:
            raise BuiltinProtocolError(
                PluginSessionFailureCode.HOST_REQUIRED,
                "No host configured for this connection.",
            )
        # Port comes from the data dict only: the Connection attribute
        # defaults to the SSH port (22), which is wrong here.
        try:
            port = int(data.get("port") or self.default_port)
        except (TypeError, ValueError):
            port = self.default_port

        # Parse user input before looking for binaries, so a typo is
        # reported as such even where FreeRDP is not installed.
        extra = split_command(data.get("extra_rdp_args"), "extra_rdp_args")

        env = dict(os.environ)
        choice = _text(data, "client") or "auto"
        client = _resolve_client(choice, env)
        if client is None and _windows():
            mstsc = _windows_mstsc()
            if mstsc:
                return _mstsc_spawn(connection, data, host, port, mstsc, env)
        if client is None:
            raise BuiltinProtocolError(
                PluginSessionFailureCode.RDP_CLIENT_UNAVAILABLE,
                "FreeRDP 3 is not installed. Install 'sdl-freerdp3' or "
                "'xfreerdp3' to use RDP connections.",
                parameters={
                    "preferred_program": "sdl-freerdp3",
                    "fallback_program": "xfreerdp3",
                },
            )

        argv = [*client, f"/v:{_server_address(host, port)}"]
        username = _text(data, "username")
        if username:
            argv.append(f"/u:{username}")
        domain = _text(data, "domain")
        if domain:
            argv.append(f"/d:{domain}")
        title = str(getattr(connection, "nickname", "") or "").strip()
        if title:
            argv.append(f"/t:{title}")

        flag = _DISPLAY_MODES.get(_display_mode(data))
        if flag:
            argv.append(flag)
        size = _text(data, "size")
        if size:
            argv.append(f"/size:{size}")
        scale = _text(data, "scale")
        if scale in _SCALES:
            argv.append(f"/scale-desktop:{scale}")
        if data.get("multimon"):
            argv.append("/multimon")

        if not data.get("clipboard", True):
            argv.append("-clipboard")
        if data.get("sound", True):
            argv.append("/sound")
        if data.get("microphone"):
            argv.append("/microphone")
        if data.get("printer"):
            argv.append("/printer")
        shared = _text(data, "shared_folder")
        if shared:
            argv.append(f"/drive:sshpilot,{os.path.expanduser(shared)}")

        security = _text(data, "security")
        if security in _SECURITY and security != "auto":
            argv.append(f"/sec:{security}")
        cert_policy = _text(data, "cert_policy")
        if cert_policy in _CERT_POLICIES and cert_policy != "prompt":
            argv.append(f"/cert:{cert_policy}")
        if data.get("admin"):
            argv.append("+admin")
        gateway = _text(data, "gateway")
        if gateway:
            # g: alone makes FreeRDP reuse the login for the gateway; a u: or
            # d: switches it to separate gateway credentials (FreeRDP 3
            # client/common/cmdline.c, GatewayUseSameCredentials).
            spec = f"g:{gateway}"
            for key, option in (("gateway_username", "u"), ("gateway_domain", "d")):
                if _text(data, key):
                    spec += f",{option}:{_text(data, key)}"
            argv.append(f"/gateway:{spec}")
        # Log on with the credentials NLA already checked, as Remmina does.
        # FreeRDP's own clients never set INFO_AUTOLOGON (there is no switch
        # for it before /tune), so Windows stops at its logon screen, which
        # some hosts draw as a black desktop until the logon times out.
        argv.append("/tune:FreeRDP_AutoLogonEnabled:true")

        argv += extra

        password = _stored_password(connection, ctx) if username else ""
        if password:
            arguments = [*argv[len(client):], f"/p:{password}"]
            try:
                args_path = _args_file(arguments)
            except OSError:
                logger.warning("No private FIFO for FreeRDP; it will ask instead",
                               exc_info=True)
                args_path = None
            if args_path is not None:
                # /args-from must be FreeRDP's only argument.
                return SpawnSpec(argv=[*client, f"/args-from:file:{args_path}"], env=env)
        return SpawnSpec(argv=argv, env=env)


class Plugin(SshPilotPlugin):
    def activate(self, ctx: PluginContext) -> None:
        ctx.register_protocol(RdpProtocolBackend())
