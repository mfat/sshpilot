"""A server and services that know the truth about the forwards of real ``ssh``.

The checker (``check_terminal_forwards``) looks at sockets and at ssh's log.
Nothing here does: the SSH server runs in this process, so it knows which
connection asked for a remote forward and what it answered, and traffic sent
through a local one says on which connection it came and where it wanted to go.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

import paramiko

from tests.waiting import wait_until

LINUX = sys.platform.startswith("linux")
WINDOWS = sys.platform == "win32"
SHARING = not WINDOWS                    # OpenSSH for Windows has none
SRC = Path(__file__).resolve().parents[2] / "src"


@dataclass(frozen=True)
class Rule:
    """One forward: ``L``, ``D`` or ``R``."""

    kind: str
    host: str
    port: int
    target: str = ""

    def line(self) -> str:
        listen = f"{self.host}:{self.port}" if self.host else str(self.port)
        word = {"L": "LocalForward", "D": "DynamicForward", "R": "RemoteForward"}[self.kind]
        return f"    {word} {listen} {self.target}".rstrip()

    @property
    def row(self):
        return (self.kind, self.host, self.port)


@dataclass(eq=False)
class Login:
    """One authenticated connection, as the server sees it."""

    user: str
    transport: paramiko.Transport
    name: str = field(default_factory=lambda: secrets.token_hex(8))
    shells: list = field(default_factory=list)
    remote: set = field(default_factory=set)      # (address as sent, port) granted
    tunnels: dict = field(default_factory=dict)   # open channels: id -> destination

    @property
    def alive(self) -> bool:
        return self.transport.is_active()


class _Policy(paramiko.ServerInterface):
    def __init__(self, server, transport):
        self.server, self.transport, self.login = server, transport, None

    def get_allowed_auths(self, username):
        return "publickey"

    def check_auth_publickey(self, username, key):
        self.login = Login(username, self.transport)
        return paramiko.AUTH_SUCCESSFUL

    def check_channel_request(self, kind, chanid):
        if self.login not in self.server.logins:
            self.server.logins.append(self.login)
        return paramiko.OPEN_SUCCEEDED if kind == "session" else (
            paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED)

    def check_channel_env_request(self, *_args):
        return True

    def check_channel_pty_request(self, *_args):
        return True

    def check_channel_shell_request(self, channel):
        channel.sendall(b"$ ")
        self.login.shells.append(channel)
        return True

    def check_channel_direct_tcpip_request(self, chanid, _origin, destination):
        self.login.tunnels[chanid] = destination[0]
        return paramiko.OPEN_SUCCEEDED

    def check_port_forward_request(self, address, port):
        """Granted unless the port is refused or a live connection has it."""
        if port in self.server.refused or any(
                (address, port) in login.remote for login in self.server.logins if login.alive):
            return False
        self.login.remote.add((address, port))
        return port

    def cancel_port_forward_request(self, address, port):
        self.login.remote.discard((address, port))


class Server:
    """Lets everybody in; a tunnel answers ``<connection> <destination>``."""

    def __init__(self):
        self.key = paramiko.ECDSAKey.generate()
        self.logins: list[Login] = []
        self.refused: set[int] = set()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        with contextlib.suppress(OSError):
            while True:
                connection, _address = self._listener.accept()
                threading.Thread(target=self._login, args=(connection,), daemon=True).start()

    def _login(self, connection):
        transport = paramiko.Transport(connection)
        transport.add_server_key(self.key)
        policy = _Policy(self, transport)
        with contextlib.suppress(Exception):       # a client that went away
            transport.start_server(server=policy)
            while transport.is_active():
                channel = transport.accept(1)
                if channel is not None and channel.chanid in policy.login.tunnels:
                    threading.Thread(target=self._tunnel, args=(policy.login, channel),
                                     daemon=True).start()

    @staticmethod
    def _tunnel(login, channel):
        with contextlib.suppress(Exception):
            channel.sendall(f"{login.name} {login.tunnels[channel.chanid]}\n".encode())
            while channel.recv(1024):
                pass
        channel.close()
        login.tunnels.pop(channel.chanid, None)

    def alive(self, user):
        return [login for login in self.logins if login.user == user and login.alive]

    def close(self):
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        for login in self.logins:
            login.transport.close()


class Service:
    """A program on this computer that a remote forward leads to, or that has
    a port a forward wants. Its answer is its own secret."""

    def __init__(self, host="127.0.0.1", port=0):
        self.secret = secrets.token_hex(8)
        self._listener = socket.create_server((host, port))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        with contextlib.suppress(OSError):
            while True:
                client, _address = self._listener.accept()
                with client, contextlib.suppress(OSError):
                    client.sendall(f"{self.secret}\n".encode())

    def close(self):
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()


SILENT = "accepted, but nothing answers"


def _line(end) -> str:
    text = b""
    while not text.endswith(b"\n"):
        piece = end.recv(1)
        if not piece:
            break
        text += piece
    return text.decode().strip()


def _socks(end, host: str, port: int) -> None:
    def exactly(count):
        data = b""
        while len(data) < count:
            piece = end.recv(count - len(data))
            assert piece, "the proxy hung up"
            data += piece
        return data

    end.sendall(b"\x05\x01\x00")
    assert exactly(2) == b"\x05\x00"
    name = host.encode()
    end.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + port.to_bytes(2, "big"))
    assert exactly(4)[:2] == b"\x05\x00", "the proxy refused"
    exactly(6)


def connect(rule: Rule, destination: str = "", patience: float = 60):
    """A connection through a local forward: (socket, what answered). The
    socket is None when the port is refused."""

    try:
        end = socket.create_connection((rule.host or "127.0.0.1", rule.port), timeout=60)
    except ConnectionRefusedError:
        return None, ""
    end.settimeout(patience)
    try:
        if rule.kind == "D":
            _socks(end, destination, 80)
        return end, _line(end)
    except TimeoutError:
        return end, SILENT
    except (AssertionError, ConnectionError):
        return end, ""


def sent_address(rule: Rule) -> str:
    """What ssh sends for a remote rule's address (its ``channel_rfwd_bind_host``)."""
    return {"": "localhost", "*": ""}.get(rule.host, rule.host)


def reaches(login: Login, rule: Rule, service: Service) -> bool:
    """Whether the server gets to *service* through a remote forward."""
    try:
        channel = login.transport.open_forwarded_tcpip_channel(
            ("127.0.0.1", 1), (sent_address(rule), rule.port))
    except paramiko.SSHException:
        return False
    with contextlib.closing(channel):
        channel.settimeout(60)
        if not rule.target:                       # a proxy on the server
            _socks(channel, "127.0.0.1", service.port)
        return _line(channel) == service.secret


def free_ports(count: int) -> list[int]:
    with contextlib.ExitStack() as stack:
        return [stack.enter_context(socket.create_server(("127.0.0.1", 0))).getsockname()[1]
                for _ in range(count)]


class App:
    """The app's real daemon in a sandbox, without the app's window."""

    def __init__(self, root: Path, server: Server):
        self.root, self.server = root, server
        self.ssh_dir = root / "ssh"
        env = dict(os.environ)
        for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME",
                     "XDG_RUNTIME_DIR", "APPDATA", "LOCALAPPDATA"):
            (root / name.lower()).mkdir(mode=0o700)
            env[name] = str(root / name.lower())
        self.ssh_dir.mkdir(mode=0o700)
        env.update(
            SSHPILOT_SSH_DIR=str(self.ssh_dir),
            PYTHONPATH=os.pathsep.join(filter(None, [str(SRC), env.get("PYTHONPATH")])),
            # No bus, so no real keyring; nothing here has a secret.
            DBUS_SESSION_BUS_ADDRESS=f"unix:path={root}/no-bus",
        )
        for name in ("SSH_AUTH_SOCK", "SSHPILOT_DAEMON_SERVICE_MODE", "SSHPILOT_DAEMON_SOCKET"):
            env.pop(name, None)
        self.key = self.ssh_dir / "id_test"
        subprocess.run([shutil.which("ssh-keygen"), "-q", "-t", "ed25519", "-N", "", "-f",
                        str(self.key)], check=True, stdin=subprocess.DEVNULL)
        if WINDOWS:
            from sshpilot.platform.windows.acl import chmod_private

            chmod_private(self.key)
        (self.ssh_dir / "known").write_text(
            f"truth {server.key.get_name()} {server.key.get_base64()}\n")
        self._hosts: dict[str, list[str]] = {}
        self._write()

        self.log = root / "daemon.log"
        endpoint = root / "d.sock"
        flags = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
                 if WINDOWS else {})
        with self.log.open("wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "sshpilot.daemon", "--socket", str(endpoint)],
                env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **flags)
        self.client = None
        try:
            wait_until(lambda: endpoint.exists() or self.process.poll() is not None)
            assert self.process.poll() is None, self.log.read_text(errors="replace")[-2000:]
            from sshpilot.api.daemon_client import DaemonClient
            from sshpilot.api.errors import ErrorCode, SshPilotError

            def connected():
                # The socket file appears before the daemon listens on it.
                try:
                    self.client = DaemonClient(socket_path=str(endpoint), timeout=60)
                except SshPilotError as error:
                    if error.code is not ErrorCode.DAEMON_UNAVAILABLE:
                        raise
                    assert self.process.poll() is None, (
                        self.log.read_text(errors="replace")[-2000:])
                    return False
                return True

            wait_until(connected)
        except BaseException:
            self.close()
            raise

    def control(self, host: str) -> Path:
        return self.root / f"cm-{host}"

    def _write(self):
        null = "NUL" if WINDOWS else "/dev/null"
        text = "".join(
            f"Host {host}\n" + "".join(f"{line}\n" for line in lines) + (
                "    HostName 127.0.0.1\n"
                f"    Port {self.server.port}\n"
                f"    User {host}\n"
                "    HostKeyAlias truth\n"
                f"    UserKnownHostsFile \"{(self.ssh_dir / 'known').as_posix()}\"\n"
                f"    GlobalKnownHostsFile {null}\n"
                f"    IdentityFile \"{self.key.as_posix()}\"\n"
                "    IdentitiesOnly yes\n"
                "    IdentityAgent none\n\n")
            for host, lines in self._hosts.items())
        config = self.ssh_dir / "config"
        # In one step: the daemon may be reading it.
        new = self.ssh_dir / "config.new"
        new.write_text(text)
        new.chmod(0o600)

        def replaced():
            try:
                os.replace(new, config)
            except PermissionError:              # Windows, while it is being read
                return False
            return True

        wait_until(replaced)

    def configure(self, host: str, rules, persist: str | None = None) -> None:
        """Give *host* these rules; *persist* shares its connection."""
        lines = [] if persist is None else [
            "    ControlMaster auto", f"    ControlPath {self.control(host)}",
            f"    ControlPersist {persist}"]
        known = host in self._hosts
        self._hosts[host] = lines + [rule.line() for rule in rules]
        self._write()
        if not known:
            wait_until(lambda: host in {item.nickname for item in self.client.list_connections()})

    def open(self, host: str) -> tuple[str, Login, object]:
        """A terminal: its session, and the server's end of it."""
        from sshpilot.api.models.sessions import OpenSessionRequest

        def shells():
            return {id(shell): (login, shell) for login in self.server.logins
                    if login.user == host for shell in list(login.shells)}

        before = shells()
        session = self.client.open_session(OpenSessionRequest(connection_id=host)).id
        new = wait_until(
            lambda: [ends for key, ends in shells().items() if key not in before],
            lambda: f"{self.client.get_session(session)}; {self.log.read_text(errors='replace')[-2000:]}")
        wait_until(
            lambda: self.running(session),
            lambda: f"{self.client.get_session(session)}; server still has it: "
                    f"{new[0][0].transport.is_active()}; "
                    f"{self.log.read_text(errors='replace')[-2000:]}")
        return session, *new[0]

    def running(self, session: str) -> bool:
        from sshpilot.api.errors import SshPilotError
        from sshpilot.api.models.sessions import SessionState

        try:
            return self.client.get_session(session).state is SessionState.RUNNING
        except SshPilotError:
            return False                          # it has been forgotten

    def shut(self, session: str) -> None:
        from sshpilot.api.models.sessions import CloseSessionRequest

        self.client.close_session(CloseSessionRequest(session))
        wait_until(lambda: not self.running(session))

    def control_command(self, host: str, command: str, *options: str) -> int:
        """``ssh -O`` without the host's own rules, which it would cancel too."""
        return subprocess.run(
            [shutil.which("ssh"), "-F", os.devnull, "-S", str(self.control(host)),
             "-O", command, *options, host], capture_output=True, stdin=subprocess.DEVNULL).returncode

    def check(self, host: str, *sessions: str) -> dict:
        """The checker's answer by row; no row may come twice."""
        from sshpilot.api.models.operations import CheckTerminalForwardsRequest

        kinds = {"local": "L", "dynamic": "D", "remote": "R"}
        found = self.client.check_terminal_forwards(CheckTerminalForwardsRequest(host, sessions))
        rows = {(kinds[item.type.value], item.bind_host, item.bind_port): item for item in found}
        assert len(rows) == len(found), f"the same row twice: {found}"
        return rows

    def close(self):
        if self.client is not None:
            with contextlib.suppress(Exception):
                self.client.close()
        self.server.close()                       # every ssh ends with its connection
        self.process.terminate()
        try:
            self.process.wait(30)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


@contextlib.contextmanager
def sandbox():
    """A short place, for the sockets of shared connections."""
    root = Path(tempfile.mkdtemp(prefix="ft-", dir=None if WINDOWS else "/tmp"))
    server = Server()
    app = None
    try:
        app = App(root, server)
        yield app
    finally:
        if app is not None:
            app.close()
        server.close()
        shutil.rmtree(root, ignore_errors=True)
