"""Shared GTK helpers for the Docker Console plugin UI."""

from __future__ import annotations

import re
from gettext import gettext as _, ngettext
from typing import Callable, Iterable, Optional, Tuple

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk, Adw, Gdk, Pango  # noqa: E402

from .client import DockerClient, DockerError  # noqa: E402

# Prefer Adw.AlertDialog (libadwaita ≥ 1.5, May 2024) — Adw.MessageDialog is
# deprecated since 1.6. The app's minimum is 1.4, so fall back to MessageDialog
# where AlertDialog isn't available (matches sshpilot/file_manager/progress_dialog.py).
_HAS_ALERT_DIALOG = hasattr(Adw, "AlertDialog")

# Opaque fill for list/grid placeholders. Without this, failure text is drawn on
# a transparent Gtk.Overlay child and looks like a log dumped over the window.
_PLACEHOLDER_CSS = """
.docker-console-placeholder {
  background-color: @window_bg_color;
}
/* No bold anywhere in the placeholder — the StatusPage title is bold by
   default. */
statuspage.docker-console-placeholder label.title {
  font-weight: normal;
}
/* Failure state: colour only the summary (title), not the whole page —
   the generic Adwaita .error class would tint the detail log too. */
statuspage.docker-console-placeholder.docker-error label.title {
  color: @error_color;
}

/* --- redesigned console ------------------------------------------------ */
.docker-topbar {
  padding: 8px 0;
  border-bottom: 1px solid alpha(currentColor, 0.1);
}
.docker-host-sub { font-size: 0.8em; }
/* The host switcher is the one tinted control in the bar. */
button.docker-host-button {
  padding: 3px 10px 3px 4px;
  border-radius: 10px;
  background-color: alpha(@accent_bg_color, 0.10);
  box-shadow: inset 0 0 0 1px alpha(@accent_bg_color, 0.18);
}
button.docker-host-button:hover { background-color: alpha(@accent_bg_color, 0.16); }
button.docker-host-button:active { background-color: alpha(@accent_bg_color, 0.22); }
.docker-host-icon {
  min-width: 30px; min-height: 30px; border-radius: 8px;
  background-color: @accent_bg_color; color: @accent_fg_color;
}
.docker-dot.on-tile {
  min-width: 10px; min-height: 10px; margin: 0 -3px -3px 0;
  box-shadow: 0 0 0 2px @window_bg_color;
}
.docker-topbar-divider { margin: 6px 2px; }
/* Container side panel */
.docker-panel {
  margin-left: 12px;
  border-radius: 12px;
  background-color: @view_bg_color;
  box-shadow: 0 0 0 1px alpha(currentColor, 0.08);
}
.docker-panel-stats { padding: 10px 12px; }
.docker-spark.cpu { color: @accent_color; }
.docker-spark.mem { color: @success_color; }
.docker-dot { min-width: 8px; min-height: 8px; border-radius: 999px;
  background-color: alpha(currentColor, 0.35); }
.docker-dot.ok { background-color: @success_color; }
.docker-dot.bad { background-color: @error_color; }
.docker-disk-seg { min-height: 6px; }
.docker-disk-seg.images { background-color: @blue_3; }
.docker-disk-seg.volumes { background-color: @green_4; }
.docker-disk-seg.containers { background-color: @purple_3; }
.docker-disk-seg.cache { background-color: @orange_3; }
.docker-disk-bar { border-radius: 3px; background-color: alpha(currentColor, 0.1); }
.docker-pill {
  font-size: 0.85em; font-weight: bold;
  padding: 2px 9px; border-radius: 999px;
  background-color: alpha(currentColor, 0.1);
}
.docker-pill.running { color: @success_color; background-color: alpha(@success_color, 0.14); }
.docker-pill.warning { color: @warning_color; background-color: alpha(@warning_color, 0.16); }
.docker-pill.error { color: @error_color; background-color: alpha(@error_color, 0.13); }
.docker-pill.stopped { color: alpha(currentColor, 0.65); }
.docker-colhdr {
  font-size: 0.8em; font-weight: bold;
  color: alpha(currentColor, 0.6);
}
.docker-port {
  font-size: 0.85em; font-weight: bold;
  min-height: 22px; padding: 0 7px; border-radius: 6px;
}
.docker-port.static { background-color: alpha(currentColor, 0.08); }
menubutton.docker-port { padding: 0; margin: 0; }
menubutton.docker-port > button {
  min-height: 22px; min-width: 0; padding: 0 7px; border-radius: 6px;
  color: @accent_color; background-color: alpha(@accent_bg_color, 0.12);
}
menubutton.docker-port > button:hover { background-color: alpha(@accent_bg_color, 0.2); }
list.docker-containers > row, list.docker-table > row { padding: 0; }
list.docker-containers > row:not(:last-child),
list.docker-table > row:not(:last-child) { border-bottom: 1px solid alpha(currentColor, 0.07); }
.docker-cell { font-size: 0.95em; font-feature-settings: "tnum"; }
.docker-usage { font-size: 0.9em; }
.docker-usage.inuse { color: @success_color; }
.docker-usage.stopped { color: alpha(currentColor, 0.75); }
.docker-usage.unused { color: alpha(currentColor, 0.55); }
.docker-usage.dangling { color: @warning_color; font-weight: bold; }
list.docker-containers.with-panel > row:selected {
  background-color: alpha(@accent_bg_color, 0.10);
}
banner.docker-warning > revealer > widget {
  background-color: alpha(@warning_color, 0.18);
  color: inherit;
}
progressbar.docker-meter > trough { min-height: 4px; min-width: 40px; }
progressbar.docker-meter > trough > progress { min-height: 4px; }
progressbar.docker-meter.hot > trough > progress { background-color: @warning_color; }
.docker-meter-value { font-size: 0.9em; font-feature-settings: "tnum"; }
list.docker-containers > row.docker-folded { min-height: 0; border-bottom: none; }
.docker-group-expander { min-width: 24px; min-height: 24px; padding: 0; }
.docker-group-expander > image { transition: -gtk-icon-transform 200ms ease; }
.docker-group-expander:checked { background: none; }
.docker-group-expander:checked > image { -gtk-icon-transform: rotate(90deg); }
.docker-group-expander:checked:dir(rtl) > image { -gtk-icon-transform: rotate(-90deg); }
.docker-group-header {
  padding: 6px 8px 6px 12px;
  background-color: alpha(currentColor, 0.04);
  border-bottom: 1px solid alpha(currentColor, 0.07);
}
.docker-filter-pills > togglebutton { padding: 2px 10px; }
.docker-filter-pills > togglebutton:checked { font-weight: bold; }
.docker-filter-badge {
  font-size: 0.8em; font-weight: bold; padding: 0 6px; border-radius: 999px;
  color: @error_color; background-color: alpha(@error_color, 0.13);
}
"""
_PLACEHOLDER_CSS_LOADED = False

# Keep in-content failure text readable; full stderr goes to a details dialog.
_PLACEHOLDER_MAX_CHARS = 480
_TOAST_MAX_CHARS = 160


def ensure_placeholder_css() -> None:
    """Install placeholder CSS once (safe to call repeatedly)."""
    global _PLACEHOLDER_CSS_LOADED
    if _PLACEHOLDER_CSS_LOADED:
        return
    try:
        provider = Gtk.CssProvider()
        provider.load_from_data(_PLACEHOLDER_CSS.encode("utf-8"))
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        _PLACEHOLDER_CSS_LOADED = True
    except Exception:
        # Styling is best-effort; placeholders still work without it.
        pass


def build_alert(heading: str, body: str) -> Adw.Window:
    """A response-based dialog (AlertDialog when available, else MessageDialog).
    Both share the response API used here: ``add_response``,
    ``set_response_appearance``, ``set_default_response``, ``set_close_response``,
    ``set_response_enabled``, ``set_extra_child`` and the ``response`` signal."""
    if _HAS_ALERT_DIALOG:
        return Adw.AlertDialog(heading=heading, body=body)
    return Adw.MessageDialog(modal=True, heading=heading, body=body)


def present_alert(dialog: Adw.Window, parent: Optional[Gtk.Widget]) -> None:
    """Present a :func:`build_alert` dialog. AlertDialog takes the parent at
    present-time; MessageDialog needs it set as transient-for first."""
    if _HAS_ALERT_DIALOG and isinstance(dialog, Adw.AlertDialog):
        dialog.present(parent)
    else:
        if parent is not None:
            dialog.set_transient_for(parent)
        dialog.present()


def field(d: dict, *keys: str, default: str = "") -> str:
    """First present non-empty value among ``keys`` (Docker/Podman differ)."""
    for k in keys:
        v = d.get(k)
        if isinstance(v, (list, tuple)):
            v = ", ".join(str(x) for x in v)
        if v not in (None, ""):
            return str(v)
    return default


def compose_ports(service: dict) -> str:
    """Published ports of a ``compose ps`` service as ``18080→80/tcp``.

    Compose reports them as ``Publishers``, a list of objects; services with
    nothing published list the bare target port with ``PublishedPort`` 0,
    which is left out. Older Compose sends a plain ``Ports`` string instead."""
    publishers = service.get("Publishers")
    if isinstance(publishers, list):
        seen = []
        for p in publishers:
            if not isinstance(p, dict) or not p.get("PublishedPort"):
                continue
            text = f"{p['PublishedPort']}→{p.get('TargetPort', '')}"
            if p.get("Protocol"):
                text += f"/{p['Protocol']}"
            if text not in seen:  # IPv4 and IPv6 bindings repeat the pair
                seen.append(text)
        return ", ".join(seen)
    return field(service, "Ports")


# "Exited (3) 2 minutes ago" / "Restarting (1) 4 seconds ago" — the code in
# brackets is the container's last exit code (Docker and Podman alike).
_EXIT_STATUS_RE = re.compile(r"^\s*(exited|restarting)\s*\((-?\d+)\)", re.IGNORECASE)

# Exit codes of an ordinary stop: 0, Ctrl+C (130), SIGKILL after the stop
# timeout (137) and SIGTERM (143). Anything else means the process failed.
_CLEAN_EXIT_CODES = frozenset({0, 130, 137, 143})


def exit_status(status: str) -> Tuple[Optional[str], Optional[int]]:
    """``("exited" | "restarting", code)`` from a ``ps`` Status, else ``(None, None)``."""
    m = _EXIT_STATUS_RE.match(status or "")
    if not m:
        return None, None
    return m.group(1).lower(), int(m.group(2))


# Podman reports containers that never ran (or whose time was never recorded)
# against the zero timestamp, year 1: "Exited (0) 292 years ago".
_IMPOSSIBLE_AGE_RE = re.compile(r"\s+(?:about\s+)?(\d{3,})\s+years\s+ago\b", re.IGNORECASE)


def readable_status(status: str) -> str:
    """*status* without an impossible age (a century or more)."""
    return _IMPOSSIBLE_AGE_RE.sub("", status or "")


def container_category(condition: str, status: str) -> str:
    """``running`` | ``problem`` | ``stopped`` for the filter pills.

    A problem is anything that needs a look: a crash loop, a failed exit or a
    failing health check."""
    if condition in ("restarting", "failed") or health_of(status) == "unhealthy":
        return "problem"
    if condition in ("running", "paused"):
        return "running"
    return "stopped"


def status_pill(condition: str, status: str) -> Tuple[str, str]:
    """``(text, css)`` for a container's status pill."""
    _kind, code = exit_status(status)
    if condition == "running" and health_of(status) == "unhealthy":
        return _("Unhealthy"), "error"
    return {
        "running": (_("Running"), "running"),
        "paused": (_("Paused"), "warning"),
        "restarting": (_("Restarting"), "warning"),
        "failed": (_("Exited {code}").format(code=code), "error"),
    }.get(condition, (
        _("Exited {code}").format(code=code) if code is not None else _("Stopped"),
        "stopped"))


_UP_RE = re.compile(r"^\s*up\s+", re.IGNORECASE)
_PAREN_RE = re.compile(r"\s*\([^)]*\)")


def uptime_text(status: str) -> str:
    """The age part of a ``ps`` Status: "Up 3 days (healthy)" → "3 days",
    "Exited (0) 2 hours ago" → "2 hours ago", "Restarting (1) 5 seconds ago"
    → "exit 1, 5 seconds ago"."""
    text = readable_status(status).strip()
    kind, code = exit_status(text)
    if _UP_RE.match(text):
        return _PAREN_RE.sub("", _UP_RE.sub("", text)).strip()
    rest = _PAREN_RE.sub("", text, count=1)
    rest = re.sub(r"^\s*(exited|restarting|created)\s*", "", rest,
                  flags=re.IGNORECASE).strip()
    if kind == "restarting" and code is not None:
        return _("exit {code}, {age}").format(code=code, age=rest) if rest \
            else _("exit {code}").format(code=code)
    return rest or text


def parse_percent(text: str) -> Optional[float]:
    """``"12.80%"`` → ``12.8``; ``None`` when there is no number."""
    m = re.search(r"-?\d+(?:\.\d+)?", str(text or ""))
    return float(m.group(0)) if m else None


def mem_used(text: str) -> str:
    """``"210MiB / 7.6GiB"`` → ``"210 MiB"``."""
    used = str(text or "").split("/")[0].strip()
    return re.sub(r"^([\d.]+)\s*([A-Za-z]+)$", r"\1 \2", used)


def exposed_ports(ports: str) -> "list[str]":
    """Container-side ports that are not published (``"5432/tcp"`` → ``"5432"``)."""
    found: "list[str]" = []
    for entry in str(ports or "").split(","):
        entry = entry.strip()
        if not entry or "->" in entry:
            continue
        num = entry.split("/")[0]
        if num and num not in found:
            found.append(num)
    return found


def other_ports(ports: str) -> "list[tuple[str, bool]]":
    """Ports that get no web shortcut, as ``(label, published)``: unpublished
    container ports (``"5432/tcp"`` → ``"5432"``) and published mappings that
    aren't a single TCP port, such as UDP or ranges
    (``"0.0.0.0:5353->53/udp"`` → ``"5353 → 53/udp"``). IPv4/IPv6
    duplicates are collapsed."""
    from .client import _PUBLISHED_PORT_RE  # noqa: PLC0415
    found: "list[tuple[str, bool]]" = []
    for entry in str(ports or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        if "->" not in entry:
            item = (entry.split("/")[0], False)
        elif _PUBLISHED_PORT_RE.match(entry):
            continue
        else:
            host, _arrow, target = entry.partition("->")
            item = (f"{host.rsplit(':', 1)[-1]} → {target}", True)
        if item[0] and item not in found:
            found.append(item)
    return found


_SIZE_RE = re.compile(r"^\s*([\d.]+)\s*([kKMGTP]?i?)B?\s*$")
_SIZE_UNITS = {"": 1, "k": 1e3, "m": 1e6, "g": 1e9, "t": 1e12, "p": 1e15}


def parse_size(text: str) -> float:
    """``"6.4GB"`` / ``"210MiB"`` / ``"0B"`` → bytes (0 when unparseable)."""
    m = _SIZE_RE.match(str(text or "").split("(")[0])
    if not m:
        return 0.0
    unit = m.group(2)
    base = _SIZE_UNITS.get(unit[:1].lower(), 1)
    if unit.endswith("i"):
        base = 1024 ** ("kmgtp".index(unit[0].lower()) + 1)
    return float(m.group(1)) * base


def format_size(num: float) -> str:
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(num) < 1000 or unit == "TB":
            return f"{num:.0f} {unit}" if unit in ("B", "kB") or num >= 100 \
                else f"{num:.1f} {unit}"
        num /= 1000.0
    return f"{num:.1f} TB"


def disk_kind(type_name: str) -> str:
    """``system df`` Type → ``images|containers|volumes|cache``."""
    t = str(type_name or "").lower()
    if "image" in t:
        return "images"
    if "container" in t:
        return "containers"
    if "volume" in t:
        return "volumes"
    return "cache"


def is_failed_exit(code: Optional[int]) -> bool:
    return code is not None and code not in _CLEAN_EXIT_CODES


def health_of(status: str) -> Optional[str]:
    s = (status or "").lower()
    if "unhealthy" in s:
        return "unhealthy"
    if "health: starting" in s or "(starting)" in s:
        return "starting"
    if "healthy" in s:
        return "healthy"
    return None


def truncate_message(text: str, max_chars: int) -> Tuple[str, bool]:
    """Return ``(display_text, was_truncated)`` for placeholder/toast copy."""
    text = (text or "").strip()
    if len(text) <= max_chars:
        return text, False
    cut = text[:max_chars].rsplit("\n", 1)[0].rstrip()
    if not cut or len(cut) < max_chars // 3:
        cut = text[:max_chars].rstrip()
    return cut + "\n\n…", True


# SSH chatter that must never surface as an "error summary" (verbose mode
# prints debugN:/mux lines on stderr ahead of the real failure).
_SSH_NOISE_PREFIXES = (
    "debug1:", "debug2:", "debug3:",
    "warning: permanently added",
    "authenticated to ",
    "transferred:",
    "shared connection to",
)


# Podman prints this banner on stderr ahead of every ``podman compose`` run
# (wrapped in ANSI underline codes). It is never the failure.
_PODMAN_COMPOSE_BANNER = "executing external compose provider"
# ...and closes a failed run with this line, which only repeats that the
# provider it wrapped exited non-zero; the real error is above it.
_PODMAN_PROVIDER_EXIT_RE = re.compile(
    r"^Error: executing \S*compose\S* .*: exit status \d+$", re.IGNORECASE)


def strip_ssh_noise(text: str) -> str:
    """Drop SSH debug/mux chatter and Podman's compose banner, keeping the
    real output."""
    lines = [ln for ln in strip_ansi(text or "").splitlines()
             if ln.strip()
             and not ln.strip().lower().startswith(_SSH_NOISE_PREFIXES)
             and _PODMAN_COMPOSE_BANNER not in ln.lower()
             and not _PODMAN_PROVIDER_EXIT_RE.match(ln.strip())]
    return "\n".join(lines)


def is_podman_compose_banner(line: str) -> bool:
    return _PODMAN_COMPOSE_BANNER in strip_ansi(line or "").lower()


# Output of a host that has no Compose at all: Docker without the plugin
# (old and new CLI wording) and Podman without any compose provider.
_COMPOSE_MISSING_MARKERS = (
    "'compose' is not a docker command",
    "unknown command: docker compose",
    "unknown command \"compose\"",
    "looking up compose provider failed",
)


def is_compose_missing(text: str) -> bool:
    low = strip_ansi(text or "").lower()
    return any(m in low for m in _COMPOSE_MISSING_MARKERS)


# ECMA-48 / VT100 control sequences that container apps often emit (colors,
# bold, OSC titles). Gtk.TextView cannot interpret them, so the Logs tab
# strips them before display / filter / copy / save.
_ANSI_ESCAPE_RE = re.compile(
    r"\x1B(?:"
    r"\[[0-?]*[ -/]*[@-~]"           # CSI  (e.g. ESC[36m, ESC[0m)
    r"|\][^\x07\x1B]*(?:\x07|\x1B\\)"  # OSC (ESC]…BEL or ESC]…ESC\)
    r"|[@-Z\\-_]"                    # 2-byte Fe (ESC c, ESC M, …)
    r")"
)


def strip_ansi(text: str) -> str:
    """Remove ANSI/VT escape sequences from *text* (plain readable remainder)."""
    if not text:
        return ""
    return _ANSI_ESCAPE_RE.sub("", text)


def describe_docker_failure(text: str) -> str:
    """One human-readable line for a failed docker/SSH command, parsed from
    the real stderr/stdout (falls back to the output's first meaningful line)."""
    text = strip_ssh_noise(text)
    low = text.lower()
    if ("cannot connect to the docker daemon" in low
            or "is the docker daemon running" in low):
        # podman compose drives Docker Compose through Podman's API socket,
        # which most distributions ship disabled.
        if "podman.sock" in low:
            return _("Podman's API service isn't running. Compose needs it: "
                     "run “systemctl --user enable --now podman.socket”")
        return _("Docker daemon isn't running on this host")
    # sh: "docker: not found"; Windows cmd: "'docker' is not recognized as an
    # internal or external command".
    runtime_missing = re.search(
        r"\b(docker|podman)\b[^\n]*(?:not found|is not recognized)", low)
    if (runtime_missing or "command not found" in low
            or "executable file not found" in low
            or "is not recognized as an internal or external command" in low):
        name = runtime_missing.group(1).capitalize() if runtime_missing else "Docker"
        return _("{runtime} isn't installed on this host").format(runtime=name)
    if DockerClient.is_missing_socket_error(text):
        return _("Docker's socket wasn't found — set it in Docker Console settings")
    if "permission denied" in low and ("docker.sock" in low or "dial unix" in low):
        return _(
            "Permission denied talking to Docker — needs sudo or the docker group"
        )
    if "could not resolve hostname" in low:
        return _("Could not resolve the host name")
    if "connection refused" in low:
        return _("Connection refused by the host")
    if "timed out" in low:
        return _("Connection timed out")
    if "permission denied" in low:
        return _("Permission denied")
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    error_line = next((ln for ln in lines if _ERROR_LINE.match(ln)), None)
    # "Trying to pull …" then "Error: …": the pull failed. Podman prints the
    # progress line first, which alone reads as "still loading".
    if error_line and any(_PULL_PROGRESS.match(ln) for ln in lines):
        return _("Could not download the image: {detail}").format(
            detail=_ERROR_LINE.sub("", error_line, count=1).strip() or error_line)
    if error_line:
        return error_line
    meaningful = [ln for ln in lines if not _PULL_PROGRESS.match(ln)]
    return (meaningful or lines or [_("Command failed")])[0]


# Progress lines Docker and Podman print while pulling; never the failure.
_PULL_PROGRESS = re.compile(
    r"(trying to pull |unable to find image .* locally|[^:\s]+: pulling from |"
    r"pulling fs layer|getting image source signatures|copying (blob|config) |"
    r"writing manifest)", re.IGNORECASE)
# The line carrying the actual error ("Error: …", "Error response from daemon: …").
_ERROR_LINE = re.compile(r"(error(\s+response\s+from\s+daemon)?|docker:\s*error[^:]*)\s*:\s*",
                         re.IGNORECASE)


def truncate_toast(message: str, max_chars: int = _TOAST_MAX_CHARS) -> str:
    display, truncated = truncate_message(message, max_chars)
    if truncated:
        # Toasts are single-line-ish; collapse newlines for the summary.
        return " ".join(display.split())
    return message


def wrap_with_overlay(content: Gtk.Widget, placeholder: Gtk.Widget) -> Gtk.Overlay:
    """Overlay *placeholder* on *content* (ListBox placeholder workaround).

    The placeholder fills the overlay so its opaque background covers the list
    area; ``can_target`` starts False (clicks fall through) and is raised by
    the loading/error states, whose text is mouse-selectable. It sits inside a
    crossfade Gtk.Revealer so hiding it fades the freshly loaded list in
    instead of swapping abruptly."""
    ensure_placeholder_css()
    overlay = Gtk.Overlay()
    overlay.set_vexpand(True)
    overlay.set_child(content)
    placeholder.set_halign(Gtk.Align.FILL)
    placeholder.set_valign(Gtk.Align.FILL)
    placeholder.set_hexpand(True)
    placeholder.set_vexpand(True)
    placeholder.set_can_target(False)
    revealer = Gtk.Revealer()
    revealer.set_transition_type(Gtk.RevealerTransitionType.CROSSFADE)
    revealer.set_transition_duration(250)
    revealer.set_reveal_child(True)
    # The revealer spans the whole overlay even when unrevealed — it must not
    # swallow clicks/scrolling meant for the list underneath.
    revealer.set_can_target(False)
    revealer.set_child(placeholder)
    placeholder._revealer = revealer  # type: ignore[attr-defined]
    overlay.add_overlay(revealer)
    return overlay


def listbox_rows(listbox: Gtk.ListBox) -> "list[Gtk.ListBoxRow]":
    """The rows of *listbox*, in order. Walking its children instead would
    also meet the row headers, which GTK keeps as siblings of the rows."""
    rows = []
    index = 0
    row = listbox.get_row_at_index(0)
    while row is not None:
        rows.append(row)
        index += 1
        row = listbox.get_row_at_index(index)
    return rows


def clear_listbox(listbox: Gtk.ListBox) -> None:
    # A row's header goes with the row.
    for row in listbox_rows(listbox):
        listbox.remove(row)


def clear_grid(grid: Gtk.Grid) -> None:
    child = grid.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        grid.remove(child)
        child = nxt


def listbox_wrap(widget: Gtk.Widget, *filter_parts: str) -> Gtk.Widget:
    """Wrap *widget* in a row; *filter_parts* are what a filter entry matches."""
    row = Gtk.ListBoxRow()
    row.set_activatable(False)
    row.set_child(widget)
    row._docker_filter_text = " ".join(p for p in filter_parts if p).lower()
    return row


def filter_entry(placeholder: str, on_changed: Callable[[], None]) -> Gtk.SearchEntry:
    entry = Gtk.SearchEntry()
    entry.set_placeholder_text(placeholder)
    entry.set_hexpand(True)
    entry.connect("search-changed", lambda _e: on_changed())
    return entry


def filter_listbox(listbox: Gtk.ListBox, query: str,
                   keep: Optional[Callable[[Gtk.ListBoxRow], bool]] = None) -> int:
    """Show only rows whose filter text contains *query* (and that *keep*
    accepts, when given); return how many show."""
    query = query.strip().lower()
    visible = 0
    for child in listbox_rows(listbox):
        show = not query or query in getattr(child, "_docker_filter_text", "")
        if show and keep is not None:
            show = keep(child)
        child.set_visible(show)
        visible += show
    return visible


def grid_message(text: str, *, error: bool = False) -> Gtk.Widget:
    # Errors show the parsed human-readable summary (a plain selectable label,
    # no framed log box); the raw output is what the caller toasts/logs.
    if error:
        text = describe_docker_failure(text)
    display, _ = truncate_message(text, _PLACEHOLDER_MAX_CHARS)
    lbl = Gtk.Label(label=display, wrap=True, xalign=0)
    lbl.set_max_width_chars(72)
    lbl.set_selectable(True)
    lbl.add_css_class("error" if error else "dim-label")
    lbl.set_margin_top(12)
    lbl.set_margin_bottom(12)
    return lbl


def error_text(err: Exception) -> str:
    msg = (
        str(err)
        if isinstance(err, DockerError)
        else _("Error: {detail}").format(detail=err)
    )
    if DockerClient.is_permission_error(str(err)):
        msg += _(
            "\n\nDocker needs elevated access. Enable the “sudo” toggle "
            "above (you may be prompted for your sudo password), or add your "
            "user to the “docker” group on the host."
        )
    elif DockerClient.is_missing_socket_error(str(err)):
        msg += _(
            "\n\nNo Docker daemon socket at that address. If Docker runs "
            "rootless or listens elsewhere, set its socket for this host in "
            "Docker Console settings (the gear button above)."
        )
    return msg


def table_header(columns: "list[tuple[str, Optional[str], int]]"
                 ) -> "tuple[Gtk.Box, dict]":
    """A column header for a table card: ``(title, key, width)`` per column;
    a ``None`` key is the column that takes the spare width. Returns the
    header and one SizeGroup per keyed column, for the rows' cells."""
    groups = {key: Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
              for _t, key, _w in columns if key}
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12,
                  margin_top=8, margin_bottom=6, margin_start=12, margin_end=8)
    for title, key, width in columns:
        lbl = Gtk.Label(label=title.upper(), xalign=0)
        lbl.add_css_class("docker-colhdr")
        if key is None:
            lbl.set_hexpand(True)
        else:
            lbl.set_size_request(width, -1)
            groups[key].add_widget(lbl)
        row.append(lbl)
    return row, groups


def table_card(header: Gtk.Widget, listbox: Gtk.ListBox,
               placeholder: Gtk.Widget) -> Gtk.Widget:
    """The bordered card holding a column header and its rows."""
    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, vexpand=True)
    card.add_css_class("card")
    card.set_overflow(Gtk.Overflow.HIDDEN)
    card.append(header)
    card.append(Gtk.Separator())
    scroller = Gtk.ScrolledWindow(vexpand=True)
    scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    listbox.add_css_class("docker-table")
    listbox.set_selection_mode(Gtk.SelectionMode.NONE)
    scroller.set_child(listbox)
    card.append(wrap_with_overlay(scroller, placeholder))
    return card


def table_row() -> Gtk.Box:
    """A row box laid out like the table header."""
    return Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12,
                   margin_top=7, margin_bottom=7, margin_start=12,
                   margin_end=8)


def table_cell(groups: dict, key: str, width: int, widget: Gtk.Widget) -> Gtk.Widget:
    widget.set_size_request(width, -1)
    widget.set_valign(Gtk.Align.CENTER)
    groups[key].add_widget(widget)
    return widget


def title_cell(title: str, subtitle: str = "", *, mono_sub: bool = False,
               extra: Optional[Gtk.Widget] = None) -> Gtk.Box:
    """Name on top, a dim caption below; *extra* (a badge) sits after the name."""
    info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True,
                   valign=Gtk.Align.CENTER)
    top = Gtk.Box(spacing=6)
    t = Gtk.Label(label=title or "?", xalign=0)
    t.add_css_class("heading")
    t.set_ellipsize(Pango.EllipsizeMode.END)
    top.append(t)
    if extra is not None:
        top.append(extra)
    info.append(top)
    if subtitle:
        s = Gtk.Label(label=subtitle, xalign=0)
        s.add_css_class("dim-label")
        s.add_css_class("caption")
        if mono_sub:
            s.add_css_class("monospace")
        s.set_ellipsize(Pango.EllipsizeMode.END)
        info.append(s)
    return info


def filter_pills(options: "list[tuple[str, str]]", active: str,
                 on_change: Callable[[str], None]) -> "tuple[Gtk.Widget, dict]":
    """A list's filter (``(key, label)`` options) as a :func:`filter_dropdown`;
    label each option with :func:`set_pill_count`."""
    buttons: dict = {}
    group = None
    for key, label in options:
        btn = Gtk.ToggleButton(label=label)
        btn._docker_label = label
        if group is None:
            group = btn
        else:
            btn.set_group(group)
        btn.set_active(key == active)
        btn.connect("toggled", lambda b, k=key: b.get_active() and on_change(k))
        buttons[key] = btn
    return filter_dropdown(buttons), buttons


def filter_dropdown(buttons: dict, alert_key: Optional[str] = None) -> Gtk.MenuButton:
    """Put a list's filter toggle buttons in a dropdown, so the section
    switcher in the top bar is the only segmented control on the page. The
    button shows the active filter and its count. With ``alert_key``, a
    red count of that filter shows beside it while another one is active."""
    menu = Gtk.MenuButton()
    menu.add_css_class("docker-filter-menu")
    content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    current = Gtk.Label()
    content.append(current)
    badge = Gtk.Label(visible=False, valign=Gtk.Align.CENTER)
    badge.add_css_class("docker-filter-badge")
    content.append(badge)
    content.append(Gtk.Image(icon_name="pan-down-symbolic"))
    menu.set_child(content)
    menu._docker_current = current
    menu._docker_badge = badge

    pop = Gtk.Popover()
    pop.add_css_class("menu")
    col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    col.add_css_class("docker-filter-pills")
    col.set_margin_top(4)
    col.set_margin_bottom(4)
    col.set_margin_start(4)
    col.set_margin_end(4)
    for btn in buttons.values():
        parent = btn.get_parent()
        if parent is not None:
            parent.remove(btn)
        btn.add_css_class("flat")
        btn.set_halign(Gtk.Align.FILL)
        if isinstance(btn.get_child(), Gtk.Label):
            btn.get_child().set_xalign(0)
        col.append(btn)
    pop.set_child(col)
    menu.set_popover(pop)

    def sync(*_a) -> None:
        active = next((b for b in buttons.values() if b.get_active()), None)
        if active is not None:
            current.set_label(active.get_label() or "")
        alert = buttons.get(alert_key) if alert_key else None
        n = getattr(alert, "_docker_count", None) if alert is not None else None
        show = bool(n) and alert is not active
        badge.set_visible(show)
        if show:
            badge.set_label(str(n))
            badge.set_tooltip_text(alert._docker_label)
        else:
            badge.set_tooltip_text(None)

    def on_toggled(b: Gtk.ToggleButton) -> None:
        sync()
        if b.get_active():
            pop.popdown()

    for btn in buttons.values():
        btn.connect("toggled", on_toggled)
        btn.connect("notify::label", sync)
    sync()
    return menu


def set_pill_count(btn: Gtk.ToggleButton, count: Optional[int]) -> None:
    btn._docker_count = count
    btn.set_label(f"{btn._docker_label}  {count}" if count is not None
                  else btn._docker_label)


def names_of(value) -> "list[str]":
    """``"a,b"`` or ``["a", "b"]`` (Docker vs Podman ``ps`` fields) → names."""
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in str(value or "").split(",") if p.strip()]


def usage_label(text: str, kind: str) -> Gtk.Label:
    """"2 containers" / "1 stopped" / "Unused" / "Dangling" in a quiet tint."""
    lbl = Gtk.Label(label=text, xalign=0)
    lbl.add_css_class("docker-usage")
    lbl.add_css_class(kind)
    return lbl


def quiet_text(text: str) -> Gtk.Label:
    lbl = Gtk.Label(label=text or "—", xalign=0)
    lbl.add_css_class("docker-cell")
    lbl.set_ellipsize(Pango.EllipsizeMode.END)
    return lbl


def named_row(title: str, subtitle: str) -> Gtk.Box:
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    row.set_margin_top(6)
    row.set_margin_bottom(6)
    row.set_margin_start(8)
    row.set_margin_end(8)
    info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
    t = Gtk.Label(label=title or "?", xalign=0)
    t.add_css_class("heading")
    info.append(t)
    if subtitle:
        s = Gtk.Label(label=subtitle, xalign=0)
        s.add_css_class("dim-label")
        s.add_css_class("caption")
        info.append(s)
    row.append(info)
    return row


def add_row_action(row: Gtk.Box, icon: str, tip: str, cb: Callable[[], None], *,
                   refreshes: bool = True) -> None:
    """Append a flat icon button with double-click guard."""
    btn = Gtk.Button(icon_name=icon)
    btn.set_tooltip_text(tip)
    btn.add_css_class("flat")

    def _clicked(_b: Gtk.Button) -> None:
        btn.set_sensitive(False)
        if not refreshes:
            GLib.timeout_add(
                800,
                lambda: (btn.get_parent() is not None and btn.set_sensitive(True)) or False,
            )
        cb()

    btn.connect("clicked", _clicked)
    row.append(btn)
    # A list that updates rows in place (instead of rebuilding them) re-enables
    # these once the action is over — see enable_row_actions.
    if refreshes:
        buttons = getattr(row, "_refreshing_actions", None)
        if buttons is None:
            buttons = row._refreshing_actions = []
        buttons.append(btn)


def update_badge() -> Gtk.Label:
    """The "Update available" pill shown on image and container rows."""
    badge = Gtk.Label(label=_("Update available"), valign=Gtk.Align.CENTER)
    badge.add_css_class("caption")
    badge.add_css_class("accent")
    badge.set_tooltip_text(_("The registry has a newer image for this tag"))
    return badge


def environment_badge(tool: str) -> Gtk.Label:
    """The pill naming the tool (Toolbox, Distrobox) that made a container.

    *tool* is a product name, shown as it is."""
    badge = Gtk.Label(label=tool, valign=Gtk.Align.CENTER)
    badge.add_css_class("caption")
    badge.add_css_class("dim-label")
    return badge


def add_row_menu_to(btn: Gtk.MenuButton,
                    items: "list[tuple[str, Optional[Callable[[], None]]]]") -> None:
    """Give *btn* a popover listing *items* as named entries.

    An item whose callback is ``None`` is shown as plain, dimmed text."""
    pop = Gtk.Popover()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    for label, cb in items:
        if cb is None:
            info = Gtk.Label(label=label, xalign=0, margin_start=10,
                             margin_end=10, margin_top=4, margin_bottom=4)
            info.add_css_class("dim-label")
            box.append(info)
            continue
        item = Gtk.Button()
        item.set_child(Gtk.Label(label=label, xalign=0))
        item.add_css_class("flat")
        item.connect("clicked", lambda _b, fn=cb: (pop.popdown(), fn()))
        box.append(item)
    pop.set_child(box)
    btn.set_popover(pop)


def add_row_menu(row: Gtk.Box, tip: str,
                 items: "list[tuple[str, Callable[[], None]]]") -> Gtk.MenuButton:
    """Append a "more actions" menu button listing *items* as named entries."""
    btn = Gtk.MenuButton()
    btn.set_icon_name("view-more-symbolic")
    btn.set_tooltip_text(tip)
    btn.add_css_class("flat")
    btn.set_valign(Gtk.Align.CENTER)
    add_row_menu_to(btn, items)
    row.append(btn)
    row._more_menu = btn
    return btn


class BulkSelection:
    """Multi-select for a list: a "Select" toggle for the toolbar, a check
    box per row while it is on, and an action bar naming how many items are
    selected with the bulk actions. Keys (container or image IDs) survive
    list refreshes; keys that disappear are dropped.

    ``actions`` is ``[(label, callback(keys), destructive)]``."""

    def __init__(self, actions: "list[tuple[str, Callable[[list], None], bool]]") -> None:
        self.keys: "list[str]" = []
        self._checks: "dict[str, Gtk.CheckButton]" = {}
        self.toggle = Gtk.ToggleButton(label=_("Select"))
        self.toggle.set_tooltip_text(_("Select several items"))
        self.toggle.connect("toggled", lambda _b: self._sync())
        self.bar = Gtk.ActionBar()
        self.bar.set_revealed(False)
        self._count = Gtk.Label()
        self.bar.pack_start(self._count)
        self._buttons: "list[Gtk.Button]" = []
        for label, callback, destructive in reversed(actions):
            btn = Gtk.Button(label=label)
            if destructive:
                btn.add_css_class("destructive-action")
            btn.connect("clicked", lambda _b, cb=callback: cb(list(self.keys)))
            self.bar.pack_end(btn)
            self._buttons.append(btn)

    @property
    def active(self) -> bool:
        return self.toggle.get_active()

    def check_for(self, key: str) -> Gtk.CheckButton:
        """A check box for the row of *key*, to prepend to the row."""
        check = Gtk.CheckButton(active=key in self.keys, valign=Gtk.Align.CENTER)
        check.set_visible(self.active)
        check.connect("toggled", self._on_check, key)
        self._checks[key] = check
        return check

    def _on_check(self, check: Gtk.CheckButton, key: str) -> None:
        if check.get_active() and key not in self.keys:
            self.keys.append(key)
        elif not check.get_active() and key in self.keys:
            self.keys.remove(key)
        self._update_bar()

    def retain(self, present: "Iterable[str]") -> None:
        """Forget keys whose rows are gone after a refresh."""
        present = set(present)
        self.keys = [k for k in self.keys if k in present]
        self._checks = {k: c for k, c in self._checks.items() if k in present}
        self._update_bar()

    def clear(self) -> None:
        self.keys = []
        for check in self._checks.values():
            check.set_active(False)
        self._update_bar()

    def _sync(self) -> None:
        if not self.active:
            self.clear()
        for check in self._checks.values():
            check.set_visible(self.active)
        self._update_bar()

    def _update_bar(self) -> None:
        count = len(self.keys)
        self._count.set_label(ngettext("{count} selected", "{count} selected",
                                       count).format(count=count))
        for btn in self._buttons:
            btn.set_sensitive(count > 0)
        self.bar.set_revealed(self.active)


def enable_row_actions(row: Gtk.Box, enabled: bool = True) -> None:
    """Set the sensitivity of the row's ``refreshes=True`` action buttons."""
    for btn in getattr(row, "_refreshing_actions", ()):
        btn.set_sensitive(enabled)
