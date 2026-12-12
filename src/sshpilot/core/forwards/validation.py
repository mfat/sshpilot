"""Forwarding rule validation (GTK-free)."""
from __future__ import annotations

from typing import Any, Dict, List, Mapping

from ..errors import FieldError


_FORWARD_ADDRESS_FIELDS = ("listen_address", "listen_addr", "remote_host", "local_host")
_FORWARD_PORT_FIELDS = ("listen_port", "remote_port", "local_port")
# OpenSSH expands ${VAR} and %-tokens anywhere in a forward spec, so an address
# such as ${SSHPILOT_KDBX_KEY} sends that variable's value to the server in the
# forwarding request. Whitespace, quotes and # would also change what the
# written ssh_config line means. A host or address never needs any of them.
_FORWARD_ADDRESS_FORBIDDEN = frozenset('$%"\'#\\`') | frozenset(" \t")


def _is_forward_address(value: str) -> bool:
    return not any(
        ch in _FORWARD_ADDRESS_FORBIDDEN or ord(ch) < 32 or ord(ch) == 127
        for ch in value.strip()
    )


def check_forwarding_rule_values(rule: Mapping[str, Any]) -> None:
    """Raise ``ValueError`` for an address or port OpenSSH must never be given."""
    for field_name in _FORWARD_ADDRESS_FIELDS:
        value = rule.get(field_name)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"forwarding rule {field_name} must be a string")
        if not _is_forward_address(value):
            raise ValueError(f"forwarding rule {field_name} is not a valid address")
    for field_name in _FORWARD_PORT_FIELDS:
        value = rule.get(field_name)
        if value is None or value == "":
            continue
        if isinstance(value, bool):
            raise ValueError(f"forwarding rule {field_name} must be a port number")
        if isinstance(value, str):
            if not value.strip().isdigit():
                raise ValueError(f"forwarding rule {field_name} must be a port number")
            value = int(value.strip())
        if not isinstance(value, int) or not 0 <= value <= 65535:
            raise ValueError(f"forwarding rule {field_name} must be between 0 and 65535")


def normalize_forwarding_rule(rule: Mapping[str, Any]) -> Dict[str, Any]:
    """Normalize dialog/SSH-config field aliases into the core rule shape."""
    raw = dict(rule or {})
    rule_type = str(raw.get("type") or "local").strip().lower()
    listen_address = raw.get("listen_address")
    if listen_address is None:
        listen_address = raw.get("listen_addr", "")
    remote_host = raw.get("remote_host")
    remote_port = raw.get("remote_port")
    if rule_type == "remote":
        # Connection dialog historically stores remote destinations as local_*.
        if remote_host is None and "local_host" in raw:
            remote_host = raw.get("local_host")
        if remote_port is None and "local_port" in raw:
            remote_port = raw.get("local_port")
    socks = bool(raw.get("socks"))
    if rule_type == "remote" and not socks:
        # Empty destination means reverse SOCKS (ssh_config single-arg form).
        if not str(remote_host or "").strip():
            try:
                port_val = int(remote_port or 0)
            except (TypeError, ValueError):
                port_val = 0
            if port_val <= 0:
                socks = True
    return {
        "type": rule_type,
        "listen_address": str(listen_address or "").strip(),
        "listen_port": raw.get("listen_port", 0),
        "remote_host": str(remote_host or "").strip(),
        "remote_port": remote_port if remote_port is not None else 0,
        "enabled": bool(raw.get("enabled", True)),
        "socks": socks,
    }


def forwarding_rule_defaults(rule_type: str) -> Dict[str, Any]:
    """Default editor values for a forwarding rule type."""
    t = (rule_type or "local").strip().lower()
    if t == "dynamic":
        return {
            "type": "dynamic",
            "listen_address": "localhost",
            "listen_port": 1080,
            "remote_host": "",
            "remote_port": 0,
            "enabled": True,
            "socks": False,
        }
    if t == "remote":
        return {
            "type": "remote",
            "listen_address": "",
            "listen_port": 8080,
            "remote_host": "localhost",
            "remote_port": 22,
            "enabled": True,
            "socks": False,
        }
    return {
        "type": "local",
        "listen_address": "localhost",
        "listen_port": 8080,
        "remote_host": "localhost",
        "remote_port": 22,
        "enabled": True,
        "socks": False,
    }


def validate_forwarding_rule(rule: Mapping[str, Any]) -> List[FieldError]:
    """Validate a single port-forwarding rule; return field errors (empty = ok)."""
    normalized = normalize_forwarding_rule(rule)
    errors: List[FieldError] = []
    rule_type = normalized["type"]
    if rule_type not in ("local", "remote", "dynamic"):
        errors.append(
            FieldError(
                field="type",
                message=f"Unsupported forwarding type: {rule_type}",
            )
        )
        return errors

    try:
        listen_port = int(normalized.get("listen_port") or 0)
    except (TypeError, ValueError):
        errors.append(FieldError(field="listen_port", message="Listen port must be a number"))
        listen_port = -1
    if not (1 <= listen_port <= 65535):
        errors.append(
            FieldError(field="listen_port", message="Listen port must be between 1 and 65535")
        )

    # What the API refuses on save is said in the rule editor, where it was typed.
    for name in ("listen_address", "remote_host"):
        if not _is_forward_address(str(normalized.get(name) or "")):
            errors.append(
                FieldError(
                    field=name,
                    message="An address cannot contain spaces, quotes, $ or %",
                )
            )

    if rule_type == "dynamic" or (rule_type == "remote" and normalized.get("socks")):
        return errors

    remote_host = str(normalized.get("remote_host") or "").strip()
    if not remote_host:
        errors.append(FieldError(field="remote_host", message="Destination host is required"))
    try:
        remote_port = int(normalized.get("remote_port") or 0)
    except (TypeError, ValueError):
        errors.append(FieldError(field="remote_port", message="Remote port must be a number"))
        remote_port = -1
    if not (1 <= remote_port <= 65535):
        errors.append(
            FieldError(
                field="remote_port",
                message="Remote port must be between 1 and 65535",
            )
        )
    return errors
