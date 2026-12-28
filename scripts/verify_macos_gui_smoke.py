#!/usr/bin/env python3
"""Release smoke test of the built macOS app: window, SSH tab, local shell, quit.

The other bundle checks (verify_macos_daemon_bundle.py,
verify_macos_pty_spawn.py) drive the bundled daemon over its socket and never
open the app's window. This one launches the app itself, the way a user does:

1. ``SSHPilot smoketest`` opens a saved connection to a throwaway ``sshd`` on
   localhost (macOS's own /usr/sbin/sshd, key login, its own host key). The
   key's forced command writes a marker only for a session with a terminal,
   so the marker means the app's tab logged in and got a PTY -- not that some
   background probe reached the host.
2. Cmd+Shift+T, posted as a real key event, opens a local terminal. The
   scratch home's shell startup files write a second marker.
3. Cmd+Q (Ctrl+Shift+Q off macOS), then Return (the quit dialog's default is
   "terminate"), quits. Not Cmd+Shift+Q: macOS reserves it for Log Out and
   never hands it to the app.
   The app must exit 0 within the time limit, write no crash.log, and leave
   no process of its own behind; the SSH session's forced command records the
   hang-up, so a surviving ssh child fails the check too.

Everything lives in a scratch home: HOME, XDG_*, SSHPILOT_SSH_DIR, the keys,
known_hosts and the server. On failure a screenshot, the app's logs and the
server log are copied to ``--artifacts``.

    scripts/verify_macos_gui_smoke.py dist/SSHPilot.app --artifacts out/

``--command`` runs something else in place of the bundle (for example
``--command "python3 run.py"`` from a checkout); key events then go through
xdotool, so a dry run of the script's own logic works on Linux under Xvfb.
"""

from __future__ import annotations

import argparse
import os
import platform
import pwd
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SSH_ALIAS = "smoketest"
APP_ID = "io.github.mfat.sshpilot.smoketest"

# macOS virtual key codes (HIToolbox kVK_*).
_MAC_KEYCODES = {"t": 0x11, "q": 0x0C, "Return": 0x24}


class SmokeFailure(RuntimeError):
    pass


def _log(message: str) -> None:
    print(f"[gui-smoke] {message}", flush=True)


def _wait_for(predicate, timeout: float, what: str, app: subprocess.Popen | None = None) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        if app is not None and app.poll() is not None:
            raise SmokeFailure(f"the app exited (code {app.returncode}) while waiting for {what}")
        time.sleep(0.25)
    raise SmokeFailure(f"timed out after {timeout:.0f}s waiting for {what}")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _keygen(path: Path) -> str:
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "smoke", "-f", str(path)],
        check=True,
    )
    return path.with_suffix(".pub").read_text().strip()


def _write_executable(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


class Keys:
    """Posts key chords to the app: Quartz on macOS, xdotool elsewhere."""

    def __init__(self, pid: int, bundle_id: str | None) -> None:
        self.pid = pid
        self.bundle_id = bundle_id
        self.mac = platform.system() == "Darwin"
        if self.mac:
            import AppKit  # noqa: F401  (pyobjc-framework-Cocoa)
            import Quartz  # noqa: F401  (pyobjc-framework-Quartz)

    def _activate_mac(self) -> None:
        import AppKit

        apps = []
        running = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(self.pid)
        if running is not None:
            apps.append(running)
        if self.bundle_id:
            apps.extend(AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_(self.bundle_id))
        for app in apps:
            app.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
        time.sleep(0.5)

    def allowed(self) -> bool:
        """Whether macOS says this process may send key events to others."""
        if not self.mac:
            return True
        import Quartz

        return bool(Quartz.CGPreflightPostEventAccess())

    def chord(self, key: str, command: bool = False, shift: bool = False) -> None:
        if self.mac:
            import Quartz

            self._activate_mac()
            flags = 0
            if command:
                flags |= Quartz.kCGEventFlagMaskCommand
            if shift:
                flags |= Quartz.kCGEventFlagMaskShift
            code = _MAC_KEYCODES[key]
            for down in (True, False):
                event = Quartz.CGEventCreateKeyboardEvent(None, code, down)
                Quartz.CGEventSetFlags(event, flags)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
                time.sleep(0.05)
            return
        parts = (["ctrl"] if command else []) + (["shift"] if shift else []) + [key]
        window = subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--pid", str(self.pid)],
            capture_output=True, text=True,
        ).stdout.split()
        if window:
            subprocess.run(["xdotool", "windowfocus", "--sync", window[-1]], check=False)
        subprocess.run(["xdotool", "key", "--clearmodifiers", "+".join(parts)], check=True)


def _screenshot(path: Path) -> None:
    if platform.system() == "Darwin":
        command = ["screencapture", "-x", str(path)]
    else:
        command = ["import", "-window", "root", str(path)]
    try:
        subprocess.run(command, check=False, timeout=20)
    except (OSError, subprocess.SubprocessError) as error:
        _log(f"screenshot failed: {error}")


def _our_processes(marker: str, exclude: set[int]) -> list[tuple[int, str]]:
    """Processes whose command line or environment names the scratch directory.

    The environment matters: a local shell's argv is just ``-zsh``, but it
    carries HOME (and every child of the app the XDG_* paths) from here.
    """
    if platform.system() == "Darwin":
        command = ["ps", "-axwwE", "-o", "pid=,command="]
    else:
        command = ["ps", "axww", "e", "-o", "pid=,command="]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0 or not result.stdout.strip():
        # An empty listing would read as "nothing left behind".
        raise SmokeFailure(f"could not list processes ({' '.join(command)}): {result.stderr.strip()}")
    out = result.stdout
    found = []
    for line in out.splitlines():
        pid_text, _, command = line.strip().partition(" ")
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        if pid not in exclude and pid != os.getpid() and marker in command:
            found.append((pid, command.strip()))
    return found


def _bundle_id(bundle: Path) -> str | None:
    import plistlib

    try:
        with (bundle / "Contents" / "Info.plist").open("rb") as handle:
            return plistlib.load(handle).get("CFBundleIdentifier")
    except (OSError, ValueError):
        return None


def run(args: argparse.Namespace) -> int:
    if args.command:
        app_argv = shlex.split(args.command)
        bundle_id = None
    else:
        bundle = args.bundle.resolve()
        executable = bundle / "Contents" / "MacOS" / "SSHPilot"
        if not executable.is_file():
            raise SystemExit(f"bundle executable not found: {executable}")
        app_argv = [str(executable)]
        bundle_id = _bundle_id(bundle)

    # Short and symlink-free: the daemon socket must stay under macOS's
    # 104-byte AF_UNIX limit, and the daemon treats a home with a symlink in
    # it (/tmp -> /private/tmp) as read-only.
    work = Path(tempfile.mkdtemp(prefix="spgs", dir="/tmp")).resolve()
    home = work / "home"
    ssh_dir = home / ".ssh"
    server = work / "server"
    markers = work / "markers"
    for path in (ssh_dir, server, markers, work / "run", work / "cfg", work / "data",
                 work / "state", work / "cache"):
        path.mkdir(parents=True, exist_ok=True)
    ssh_dir.chmod(0o700)
    (work / "run").chmod(0o700)

    ssh_marker = markers / "ssh-tty"
    ssh_hangup = markers / "ssh-hangup"
    shell_marker = markers / "local-shell"

    sshd = app = None
    app_log_path = work / "app-stdout.log"
    sshd_log = server / "sshd.log"
    ok = False
    try:
        # --- throwaway sshd ---------------------------------------------
        host_pub = _keygen(server / "host_ed25519")
        client_pub = _keygen(ssh_dir / "id_smoke")
        forced = server / "forced.sh"
        _write_executable(forced, f"""#!/bin/sh
# Anything without a terminal (probes, ssh -G is local anyway) runs as asked.
if [ -z "$SSH_TTY" ]; then
    exec /bin/sh -c "$SSH_ORIGINAL_COMMAND"
fi
child=
trap 'echo hangup > {ssh_hangup}; [ -n "$child" ] && kill "$child" 2>/dev/null; exit 0' HUP TERM EXIT
echo "$SSH_TTY" > {ssh_marker}
echo SSHPILOT_SMOKE_SSH_OK
sleep 600 &
child=$!
wait
""")
        (server / "authorized_keys").write_text(f'command="{forced}" {client_pub}\n')
        port = _free_port()
        sshd_config = server / "sshd_config"
        sshd_config.write_text(f"""Port {port}
ListenAddress 127.0.0.1
HostKey {server / 'host_ed25519'}
PidFile {server / 'sshd.pid'}
AuthorizedKeysFile {server / 'authorized_keys'}
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM no
StrictModes no
LogLevel VERBOSE
""")
        sshd_bin = shutil.which("sshd") or "/usr/sbin/sshd"
        sshd = subprocess.Popen(
            [sshd_bin, "-D", "-f", str(sshd_config), "-E", str(sshd_log)],
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
        _wait_for(lambda: _port_open(port) or sshd.poll() is not None, 15, "sshd to listen")
        if sshd.poll() is not None:
            raise SmokeFailure(f"sshd exited with {sshd.returncode}")
        _log(f"sshd listening on 127.0.0.1:{port}")

        (ssh_dir / "known_hosts").write_text(f"[127.0.0.1]:{port} {' '.join(host_pub.split()[:2])}\n")
        # Not getpass: a CI runner can have another name in LOGNAME.
        (ssh_dir / "config").write_text(f"""Host {SSH_ALIAS}
    HostName 127.0.0.1
    Port {port}
    User {pwd.getpwuid(os.getuid()).pw_name}
    IdentityFile {ssh_dir / 'id_smoke'}
    IdentitiesOnly yes
    UserKnownHostsFile {ssh_dir / 'known_hosts'}
    StrictHostKeyChecking yes
""")
        (ssh_dir / "config").chmod(0o600)

        # --- local shell markers ----------------------------------------
        startup = f'[ -t 0 ] && echo "$0" > {shell_marker}\n'
        for name in (".zshrc", ".zprofile", ".bashrc", ".bash_profile", ".profile"):
            (home / name).write_text(startup)

        # --- launch -----------------------------------------------------
        env = dict(os.environ)
        for name in ("ZDOTDIR", "SSH_AUTH_SOCK", "BASH_ENV", "ENV"):
            env.pop(name, None)
        env.update({
            "HOME": str(home),
            "XDG_RUNTIME_DIR": str(work / "run"),
            "XDG_CONFIG_HOME": str(work / "cfg"),
            "XDG_DATA_HOME": str(work / "data"),
            "XDG_STATE_HOME": str(work / "state"),
            "XDG_CACHE_HOME": str(work / "cache"),
            "SSHPILOT_SSH_DIR": str(ssh_dir),
            "SSHPILOT_APP_ID": APP_ID,
        })
        if not args.command:
            env["SSHPILOT_PACKAGED"] = "1"
        _log(f"launching: {' '.join(app_argv)} {SSH_ALIAS}")
        with app_log_path.open("w") as app_log:
            app = subprocess.Popen(
                [*app_argv, "--verbose", SSH_ALIAS],
                stdin=subprocess.DEVNULL, stdout=app_log, stderr=subprocess.STDOUT,
                start_new_session=True, env=env, cwd=str(home),
            )
        keys = Keys(app.pid, bundle_id)
        _log(f"macOS lets this process send keys: {keys.allowed()}")

        # --- 1. SSH tab -------------------------------------------------
        _wait_for(ssh_marker.exists, args.timeout, "the SSH tab to log in with a terminal", app)
        _log(f"SSH tab logged in (remote tty {ssh_marker.read_text().strip()})")

        # --- 2. local shell ---------------------------------------------
        # The first terminal on a fresh profile can hold the main loop for
        # half a minute (font cache), so the first press gets a long wait;
        # pressing again only queues more tabs behind the same stall.
        time.sleep(2)
        for attempt in range(3):
            keys.chord("t", command=True, shift=True)
            try:
                _wait_for(shell_marker.exists, 60 if attempt == 0 else 20,
                          "a local shell after Cmd+Shift+T", app)
                break
            except SmokeFailure:
                if attempt == 2:
                    if not args.keys_optional or keys.allowed():
                        raise
                    crash_logs = [p for p in work.rglob("crash.log") if p.stat().st_size > 0]
                    if crash_logs:
                        raise SmokeFailure("crash.log written: " + ", ".join(map(str, crash_logs)))
                    print("::warning::GUI smoke test: macOS does not let this machine send key "
                          "events; the shortcut and quit were not tested", flush=True)
                    _log("window and SSH tab work and the app is still running; the rest was skipped")
                    ok = True
                    return 0
                _log("no local shell yet, pressing Cmd+Shift+T again")
        _log(f"local shell started ({shell_marker.read_text().strip()})")

        # --- 3. quit ----------------------------------------------------
        time.sleep(1)
        keys.chord("q", command=True, shift=not keys.mac)
        deadline = time.monotonic() + 45
        confirmed = 0
        while app.poll() is None and time.monotonic() < deadline:
            time.sleep(2)
            if app.poll() is None and confirmed < 3:
                keys.chord("Return")  # quit dialog: default response is "terminate"
                confirmed += 1
        if app.poll() is None:
            raise SmokeFailure("the app did not exit within 45s of the quit shortcut")
        if app.returncode != 0:
            raise SmokeFailure(f"the app exited with code {app.returncode}")
        _log("app quit with exit code 0")

        crash_logs = [p for p in work.rglob("crash.log") if p.stat().st_size > 0]
        if crash_logs:
            raise SmokeFailure("crash.log written: " + ", ".join(map(str, crash_logs)))

        _wait_for(ssh_hangup.exists, 15, "the SSH session to end after quit")
        exclude = {sshd.pid}
        leftovers: list[tuple[int, str]] = []

        def _clean() -> bool:
            nonlocal leftovers
            leftovers = [p for p in _our_processes(str(work), exclude) if "sshd" not in p[1]
                         and str(forced) not in p[1] and "sleep 600" not in p[1]]
            return not leftovers

        try:
            _wait_for(_clean, 15, "the app's processes to exit")
        except SmokeFailure:
            raise SmokeFailure("left running after quit:\n" + "\n".join(f"  {p} {c}" for p, c in leftovers))
        _log("no processes left behind; smoke test passed")
        ok = True
        return 0
    except SmokeFailure as error:
        print(f"::error::GUI smoke test: {error}", flush=True)
        return 1
    finally:
        if not ok and args.artifacts:
            out = args.artifacts.resolve()
            out.mkdir(parents=True, exist_ok=True)
            if app is not None and app.poll() is None:
                _screenshot(out / "screen.png")
            for source in (app_log_path, sshd_log):
                if source.exists():
                    shutil.copy2(source, out / source.name)
            for sub in ("state", "data", "cfg"):
                if (work / sub).exists():
                    shutil.copytree(work / sub, out / sub, dirs_exist_ok=True,
                                    ignore=shutil.ignore_patterns("*.sock"))
            for marker in markers.iterdir():
                shutil.copy2(marker, out / f"marker-{marker.name}")
            _log(f"diagnostics in {out}")
        if not ok and app_log_path.exists():
            print("--- app output (last 80 lines) ---")
            print("\n".join(app_log_path.read_text(errors="replace").splitlines()[-80:]))
        # Stop only what this run started: the app's own process group and
        # processes naming the scratch directory, by PID.
        for process in (app, sshd):
            if process is not None and process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except OSError:
                        pass
        for pid, _command in _our_processes(str(work), set()):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("bundle", type=Path, nargs="?", help="path to SSHPilot.app")
    parser.add_argument("--command", help="run this instead of the bundle (dry runs from a checkout)")
    parser.add_argument("--artifacts", type=Path, help="where to copy diagnostics on failure")
    parser.add_argument("--timeout", type=float, default=90, help="seconds to wait for the SSH tab")
    parser.add_argument("--keys-optional", action="store_true",
                        help="pass without the shortcut and quit where macOS forbids sending keys")
    args = parser.parse_args()
    if not args.bundle and not args.command:
        parser.error("give the app bundle or --command")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
