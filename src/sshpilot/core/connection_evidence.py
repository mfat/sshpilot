"""GTK-free classification of SSH connection evidence in terminal output."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .interaction import classify_prompt


ConnectionEvidenceVerdict = Literal["connected", "failed", "pending"]


@dataclass(frozen=True)
class ConnectionEvidence:
    """Classification result for the recent output of a connecting session."""

    verdict: ConnectionEvidenceVerdict
    failure_reason: str = ""


# Substrings in terminal output that mean an SSH attempt is failing.
SSH_FAILURE_MARKERS = (
    "permission denied",
    "connection refused",
    "no route to host",
    "network is unreachable",
    "could not resolve",
    "name or service not known",
    "nodename nor servname",
    "host key verification failed",
    "connection timed out",
    "operation timed out",
    "too many authentication failures",
    "connection reset",
    "connection closed",
    "broken pipe",
    # telnet's connect failure ("telnet: Unable to connect to remote host")
    "unable to connect",
    # ExitOnForwardFailure / port-forward setup (often after Authenticated to)
    "port forwarding failed",
    "address already in use",
    "cannot assign requested address",
    "channel_setup_failure",
    "administratively prohibited",
    "could not request local forwarding",
    "could not request remote forwarding",
    "cannot listen to port",
    "remote forward failure",
    # Multiplexing: the master could not listen on its ControlPath (missing
    # directory, path too long). ssh exits only after authenticating.
    "unix_listener:",
    "controlpath too long",
    # A refused ssh_config or -o value ("Bad ControlPersist argument.",
    # "Bad configuration option: x", "terminating, 1 bad configuration
    # options"): ssh exits before connecting.
    "bad controlpersist argument",
    "bad configuration option",
)

# ssh's closing line after the refused options it named above it.
_FAILURE_SUMMARY_MARKER = "terminating, "


# A shared connection could not open a forward for this ssh, usually because
# another program has the port. ssh says both lines and then logs in by itself:
# whether that works, and whether a forward it cannot open there either ends it
# (ExitOnForwardFailure), is what its later lines tell.
_SHARED_FORWARD_REFUSED_PREFIXES = (
    "mux_client_forward: forwarding request failed",
    "muxclient: master forward request failed",
)


def shared_forward_refused(line: str) -> bool:
    """Whether ssh reports a forward its shared connection refused, and goes on."""
    return line.strip().lower().startswith(_SHARED_FORWARD_REFUSED_PREFIXES)


# Lines after which ssh always goes on. Several end with a reason from the
# system ("Permission denied", "Connection refused") that means the end of the
# connection anywhere else: a key file this user may not read is skipped, and
# the next one tried.
_IN_PASSING_RE = re.compile(
    r"^(?:"
    # Forwards: one the server refused ("Error:" instead when
    # ExitOnForwardFailure ends it), or whose other end does not answer.
    r"warning: remote port forwarding failed\b"
    r"|warning: could not request remote forwarding"
    r"|channel \d+: open failed: connect failed\b"
    r"|connect(?:_to)? "
    # Keys and the agent.
    r"|load key \""
    r"|no such identity: "
    r"|sign_and_send_pubkey: "
    r"|(?:identity_sign: )?private key .* contents do not match public"
    r"|cannot forward agent socket path "
    r"|agent forwarding socket: "
    # Writing known_hosts.
    r"|failed to add the "
    r"|could not (?:create directory|stat) "
    r"|(?:update_known_hosts|hostfile_replace_entries|add_host_to_hostfile|write_host_entry): "
    r")"
)
_FORWARD_FAILURE_MARKERS = (
    "bind [",
    "cannot listen to port",
    "could not request local forwarding",
    "channel_setup_fwd_listener_tcpip: getaddrinfo(",
    "unix_listener: ",
    "local listening path too long",
)


def said_in_passing(line: str) -> bool:
    """Whether ssh goes on after *line*, whatever reason it gives."""
    return _IN_PASSING_RE.match(line.strip().lower()) is not None


def forward_could_not_be_opened(line: str) -> bool:
    """Whether ssh could not open a local forward. It ends there with
    ExitOnForwardFailure, and goes on otherwise."""
    lowered = line.lower()
    return any(marker in lowered for marker in _FORWARD_FAILURE_MARKERS)


# ssh's last words on the terminal when a connection is lost and its log gives
# no reason.
_CLOSED_RE = re.compile(
    r"^(?:Connection to \S+ closed by remote host\.|Shared connection to \S+ closed\.)$"
)


def _is_failure_summary(lowered: str) -> bool:
    """Whether a failure line only sums up failures named before it."""
    return _FAILURE_SUMMARY_MARKER in lowered and "bad configuration option" in lowered

# Positive login evidence from SSH diagnostics or a remote login banner.
SSH_SUCCESS_MARKERS = (
    "authenticated to",
    "entering interactive session",
    "last login:",
    "pseudo-terminal will",
)

# Local SSH chatter is not evidence that the remote session is usable.
SSH_NOISE_PREFIXES = (
    "debug",
    "ssh:",
    "warning:",
    "openssh",
    "kex",
    "channel ",
    "authenticated",
    "connecting to",
    "pledge",
    "trying ",
    "the authenticity of",
)

SSH_HOSTKEY_BANNER_MARKERS = (
    "key fingerprint is",
    "key is not known by any other names",
    "known by the following other names",
    "known_hosts:",
)

# Extra post-auth scan when classify_connection_evidence stayed connected
# (e.g. Authenticated to appeared before the fatal forward line was parsed
# as noise). Keep these specific — a bare \"forward\" matches happy-path mux
# chatter.
_POST_AUTH_FAILURE_HINTS = (
    "port forwarding failed",
    "forwarding failed",
    "forward request failed",
    "could not request",
    "cannot listen",
    "address already in use",
    "bind [",
    "bind:",
    "channel_setup",
    "administratively prohibited",
    "error: remote",
    "error: local",
    "fatal:",
)

# The GTK path scrapes already-rendered text, while the daemon sees raw PTY
# bytes. Normalize the common VT sequences so both paths classify the same
# visible text, including coloured shell prompts and OSC window titles.
_VT_ESCAPE_RE = re.compile(
    r"\x1b(?:"
    r"\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\[[0-?]*[ -/]*[@-~]"  # CSI
    r"|[@-_]"  # two-byte escape
    r")"
)


def visible_terminal_text(text: str) -> str:
    """Return terminal output reduced to the visible text used for evidence."""

    if not text:
        return ""
    cleaned = _VT_ESCAPE_RE.sub("", text)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    # Other control characters are not visible text either: a NUL in a
    # failure line made SessionFailure refuse it inside the PTY reaper,
    # killing that thread, and a stray ESC went into the logs raw.
    return _CONTROL_RE.sub("", cleaned)


_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def classify_connection_evidence(text: str) -> ConnectionEvidence:
    """Classify recent terminal output as connected, failed, or pending.

    Authentication prompts and local SSH diagnostics remain pending. Explicit
    success markers, login banners, shell prompts, and other remote output are
    connection evidence. This is shared by legacy GTK terminals and daemon
    sessions so they expose identical connection-status semantics.
    """

    visible = visible_terminal_text(text)
    if not visible:
        return ConnectionEvidence("pending")

    evidence = ConnectionEvidence("pending")
    for line in visible.splitlines():
        original = line.strip()
        stripped = original.lower()
        if not stripped or shared_forward_refused(stripped) or said_in_passing(stripped):
            continue
        if any(marker in stripped for marker in SSH_FAILURE_MARKERS):
            # The line naming the bad option says more than the summary.
            if evidence.verdict == "failed" and _is_failure_summary(stripped):
                continue
            # Keep ssh's own casing: this text is shown to the user verbatim.
            evidence = ConnectionEvidence("failed", original)
            continue
        if any(marker in stripped for marker in SSH_SUCCESS_MARKERS):
            evidence = ConnectionEvidence("connected")
            continue
        # Authentication may legitimately retry. A prompt following a failure
        # means SSH is still trying, while later remote output supersedes both.
        if classify_prompt(stripped) is not None:
            if evidence.verdict != "connected":
                evidence = ConnectionEvidence("pending")
            continue
        if stripped.startswith(SSH_NOISE_PREFIXES):
            continue
        if any(marker in stripped for marker in SSH_HOSTKEY_BANNER_MARKERS):
            continue
        if stripped in {"yes", "no"}:
            continue
        evidence = ConnectionEvidence("connected")

    return evidence


def post_auth_exit_failure_reason(
    text: str,
    *,
    exit_code: int | None,
) -> str | None:
    """Best-effort failure text when a RUNNING session dies with a non-zero exit.

    Prefer a concrete OpenSSH line from the PTY. When the PTY is empty (common
    with LogLevel QUIET or some ControlMaster paths) but ssh still exited 255,
    return a stable generic message so the UI does not fall back to
    \"Connection lost\".
    """

    evidence = classify_connection_evidence(text)
    if evidence.verdict == "failed" and evidence.failure_reason:
        return evidence.failure_reason.strip()

    normalized = visible_terminal_text(text)
    last_hint = ""
    for line in normalized.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        lower = stripped.lower()
        if said_in_passing(lower):
            continue
        if any(marker in lower for marker in SSH_FAILURE_MARKERS):
            if not (last_hint and _is_failure_summary(lower)):
                last_hint = stripped
            continue
        if any(hint in lower for hint in _POST_AUTH_FAILURE_HINTS):
            # Skip pure debug chatter that happens to mention \"forward\".
            if lower.startswith("debug"):
                continue
            last_hint = stripped
            continue
        if not lower.startswith(SSH_NOISE_PREFIXES) and forward_could_not_be_opened(last_hint):
            last_hint = ""      # the session went on without that forward
    if last_hint:
        return last_hint
    # Only at the very end: anything earlier is the session's own text.
    for line in [line.strip() for line in normalized.splitlines() if line.strip()][-2:]:
        if _CLOSED_RE.match(line):
            return line

    # ssh(1) reserves 255 for its own fatals (including ExitOnForwardFailure).
    # Other non-zero codes are usually a remote shell/command exit — leave
    # those as a clean EXITED without inventing a SessionFailure.
    if exit_code == 255:
        return "The SSH session exited with status 255"
    return None
