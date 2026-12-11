"""Shared helper for built-in protocol backends: shell-word fields.

Several backends let the user type a shell fragment (docker/k8s ``command``,
mosh ``extra_ssh_opts``) and split it with :func:`shlex.split`.  A stray quote
makes that raise :class:`ValueError`, which is a *user input* problem but
would surface as an unexpected internal failure: ``validate`` would pass it,
so the dialog saves happily, and the daemon's protocol launch only converts
:class:`ProtocolError` into a reportable error.

These two helpers keep such a typo on the validation path in both directions —
reported in the editor before saving, and reported as a ``ProtocolError`` if a
connection reaches a spawn some other way (the plugin API, an imported
backup).
"""

from __future__ import annotations

import re
import shlex
from typing import List, Optional

from ...api.models.sessions import PluginSessionFailureCode
from ._session_failure import BuiltinProtocolError

__all__ = ["command_split_diagnostic", "split_command"]

_LEGACY_FIELD_LABELS = {
    "command": "Command",
    "extra_ssh_opts": "Extra SSH options",
    "extra_rdp_args": "Extra FreeRDP arguments",
    "pod": "Pod or workload",
    "container": "Container",
    "namespace": "Namespace",
    "kube_context": "Context",
    "device": "Device",
    "baud": "Baud rate",
}


def require_argument_word(value: str, field: str, *, pattern: str = "") -> str:
    """*value* as one command-line word that cannot be read as an option.

    Pod, container and device names go on kubectl, docker or picocom/screen
    command lines as bare words; one starting with "-" (an import can carry
    it) added options of its own, e.g. a pod "-c" turning the command into
    kubectl options such as --server=.
    """
    text = str(value or "").strip()
    bad = (
        not text
        or text.startswith("-")
        or any(ch.isspace() or ord(ch) < 0x20 for ch in text)
        or (pattern and re.fullmatch(pattern, text) is None)
    )
    if bad:
        raise BuiltinProtocolError(
            PluginSessionFailureCode.ARGUMENTS_INVALID,
            f"{_LEGACY_FIELD_LABELS[field]} could not be parsed.",
            parameters={"field": field},
        )
    return text


# shlex grows a word one character at a time, quadratic in the word's
# length: a few megabytes (a restored backup can carry them) pinned the
# daemon command worker building the spawn for minutes, uninterruptibly.
_MAX_COMMAND_LENGTH = 65_536


def _split(value: str) -> List[str]:
    text = str(value or "")
    if len(text) > _MAX_COMMAND_LENGTH:
        raise ValueError(f"longer than {_MAX_COMMAND_LENGTH} characters")
    return shlex.split(text)


def command_split_diagnostic(value: object) -> Optional[str]:
    """Return an opaque parser diagnostic for frontend validation.

    The frontend caller owns the localizable template. Keeping only the raw
    diagnostic here prevents the daemon-facing ``split_command`` path from
    acquiring gettext behaviour.
    """
    if not value:
        return None
    try:
        _split(value)
    except ValueError as exc:
        return str(exc)
    return None


def split_command(value: object, field: str) -> List[str]:
    """Split a stored command and keep its parser diagnostic out of the code."""

    if field not in _LEGACY_FIELD_LABELS:
        raise ValueError("unknown built-in plugin command field")
    try:
        return _split(value)
    except ValueError as exc:
        diagnostic = str(exc)
        raise BuiltinProtocolError(
            PluginSessionFailureCode.ARGUMENTS_INVALID,
            f"{_LEGACY_FIELD_LABELS[field]} could not be parsed: {diagnostic}.",
            parameters={"field": field},
            diagnostic=diagnostic,
        ) from exc
