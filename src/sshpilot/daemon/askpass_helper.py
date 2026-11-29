"""Minimal non-GTK askpass client for the daemon interaction broker."""

from __future__ import annotations

import json
import os
import socket
import struct
import sys

_MAX_RESPONSE = 16 * 1024
_MAX_REQUEST = 8 * 1024
_HELPER_TIMEOUT_SECONDS = 605
_LENGTH = struct.Struct(">I")


def _receive_exact(transport: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        chunk = transport.recv(size - len(chunks))
        if not chunk:
            raise EOFError
        chunks.extend(chunk)
    return bytes(chunks)


def prompt_from_command_line(command_line: str, prompt: str) -> str:
    """The full multi-line prompt from *command_line*, or ``""``.

    Win32-OpenSSH starts ``askpass.cmd`` as ``cmd.exe /c ""askpass.cmd"
    "<prompt>""``, and cmd.exe stops reading a batch command line at the first
    line feed: ``%*`` hands the helper only the prompt's first line. For an
    unknown host key that is "The authenticity of host ... can't be
    established." without the fingerprint or the yes/no question. The
    cmd.exe command line still holds the whole prompt; this recovers it when
    *prompt* is followed there by a line break, and only then.
    """

    if not prompt:
        return ""
    start = command_line.find(prompt)
    if start < 0:
        return ""
    if not command_line.startswith(("\n", "\r\n"), start + len(prompt)):
        return ""
    recovered = command_line[start:]
    # The argument's closing quote, then the /c string's closing quote.
    for _ in range(2):
        if recovered.endswith('"'):
            recovered = recovered[:-1]
    return recovered


def _windows_ancestor_command_lines(levels: int = 4):
    """Command lines of this process's ancestors, nearest first (Windows)."""

    import ctypes

    ntdll = ctypes.WinDLL("ntdll")
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)

    class _UnicodeString(ctypes.Structure):
        _fields_ = [
            ("length", ctypes.c_ushort),
            ("maximum_length", ctypes.c_ushort),
            ("buffer", ctypes.c_void_p),
        ]

    class _BasicInformation(ctypes.Structure):
        _fields_ = [
            ("exit_status", ctypes.c_void_p),
            ("peb", ctypes.c_void_p),
            ("affinity", ctypes.c_void_p),
            ("priority", ctypes.c_void_p),
            ("pid", ctypes.c_void_p),
            ("parent_pid", ctypes.c_void_p),
        ]

    query_limited_information = 0x1000
    basic_information = 0
    command_line_information = 60
    pid = os.getppid()
    for _ in range(levels):
        handle = kernel32.OpenProcess(query_limited_information, False, pid)
        if not handle:
            return
        try:
            buffer = ctypes.create_string_buffer(_MAX_REQUEST * 4)
            status = ntdll.NtQueryInformationProcess(
                ctypes.c_void_p(handle),
                command_line_information,
                buffer,
                len(buffer),
                None,
            )
            if status == 0:
                text = _UnicodeString.from_buffer(buffer)
                yield ctypes.wstring_at(text.buffer, text.length // 2)
            info = _BasicInformation()
            status = ntdll.NtQueryInformationProcess(
                ctypes.c_void_p(handle),
                basic_information,
                ctypes.byref(info),
                ctypes.sizeof(info),
                None,
            )
            if status != 0 or not info.parent_pid:
                return
            pid = int(info.parent_pid)
        finally:
            kernel32.CloseHandle(handle)


def _full_prompt(prompt: str) -> str:
    """Undo cmd.exe's cut of a multi-line prompt at its first line feed."""

    if sys.platform != "win32" or not prompt:
        return prompt
    try:
        for command_line in _windows_ancestor_command_lines():
            recovered = prompt_from_command_line(command_line, prompt)
            if recovered:
                return recovered
    except (OSError, ValueError, AttributeError):
        pass
    return prompt


def main() -> int:
    """Return only a brokered secret on stdout, never diagnostics."""

    socket_path = os.environ.get("SSHPILOT_DAEMON_ASKPASS_SOCKET", "")
    token = os.environ.get("SSHPILOT_DAEMON_ASKPASS_TOKEN", "")
    prompt = _full_prompt(sys.argv[1] if len(sys.argv) > 1 else "")
    if (
        not socket_path
        or not token
        or len(socket_path) > 4096
        or len(token) > 256
        or len(prompt) > 4096
    ):
        return 1
    request = json.dumps(
        {
            "token": token,
            "prompt": prompt,
            "hint": os.environ.get("SSH_ASKPASS_PROMPT", ""),
            # Lets the broker find the ssh that asked, so a cancelled prompt
            # ends that connection instead of leaving it to retry.
            "pid": os.getpid(),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    if len(request) > _MAX_REQUEST:
        return 1
    if socket_path.startswith("tcp:"):
        # Windows: the broker listens on loopback TCP ("tcp:127.0.0.1:PORT").
        host, _, port = socket_path[4:].rpartition(":")
        family, address = socket.AF_INET, (host, int(port))
    else:
        family, address = socket.AF_UNIX, socket_path
    try:
        with socket.socket(family, socket.SOCK_STREAM) as transport:
            # Presence notifications may legitimately remain open while a user
            # locates and touches a hardware key.
            transport.settimeout(_HELPER_TIMEOUT_SECONDS)
            transport.connect(address)
            transport.sendall(_LENGTH.pack(len(request)) + request)
            size = _LENGTH.unpack(_receive_exact(transport, _LENGTH.size))[0]
            if size > _MAX_RESPONSE:
                return 1
            secret = bytearray(_receive_exact(transport, size))
        sys.stdout.buffer.write(secret)
        sys.stdout.buffer.write(b"\n")
        sys.stdout.buffer.flush()
        secret[:] = b"\0" * len(secret)
        secret.clear()
        return 0
    except (EOFError, OSError, ValueError, json.JSONDecodeError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
