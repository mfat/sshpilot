"""SSH_ASKPASS on Windows is a real exe, never a .cmd that cmd.exe parses.

Win32-OpenSSH ran ``askpass.cmd`` as ``cmd.exe /c ""askpass.cmd" "<prompt>""``
with a ``"`` in the prompt escaped as ``\\"``; cmd.exe ran whatever followed
it (verified on Windows 10 with OpenSSH 10.0p2). Server keyboard-interactive
prompts reach askpass unfiltered, so that was a client command injection.
"""

import io
import os
import subprocess
import sys
import zipfile

import pytest

from sshpilot.platform.windows import askpass_launcher
from sshpilot.platform.windows.askpass_launcher import (
    ASKPASS_MODE_VARIABLE,
    DAEMON_MODE,
    NATIVE_MODE,
    frozen_askpass_mode,
)

EXE = os.path.abspath(os.path.join("bundle", "sshpilot-cli.exe"))
PROMPT = "(alice@host) Code\"&echo>%TEMP%/pwned.txt&rem \"x: "


def _env(mode=DAEMON_MODE, target=EXE):
    env = {"SSH_ASKPASS": target}
    if mode is not None:
        env[ASKPASS_MODE_VARIABLE] = mode
    return env


@pytest.mark.parametrize("mode", [DAEMON_MODE, NATIVE_MODE])
def test_openssh_starting_the_console_exe_is_askpass(mode) -> None:
    assert frozen_askpass_mode([EXE, PROMPT], _env(mode), EXE) == mode
    assert frozen_askpass_mode([EXE], _env(mode), EXE) == mode


@pytest.mark.parametrize(
    "argv, env",
    [
        # No mode marker: an ordinary sshpilot-cli run.
        ([EXE, PROMPT], _env(mode=None)),
        ([EXE, PROMPT], _env(mode="bogus")),
        # A ProxyCommand child of ssh inherits both variables.
        ([EXE, "--daemon"], _env()),
        ([EXE, "connect", "host"], _env()),
        # SSH_ASKPASS names some other program.
        ([EXE, PROMPT], _env(target=os.path.abspath("other.exe"))),
        ([EXE, PROMPT], _env(target="")),
    ],
)
def test_other_runs_are_not_askpass(argv, env) -> None:
    assert frozen_askpass_mode(argv, env, EXE) is None


def test_launcher_exe_is_stub_shebang_and_zipped_main(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(askpass_launcher, "_console_launcher_stub", lambda: b"MZstub")
    path = tmp_path / "askpass.exe"
    assert askpass_launcher.write_python_launcher_exe(
        str(path), "print('hi')\n", python=r"C:\Py\python.exe"
    )
    data = path.read_bytes()
    assert data.startswith(b'MZstub#!"C:\\Py\\python.exe" -I\r\nPK')
    with zipfile.ZipFile(io.BytesIO(data[data.index(b"PK"):])) as bundle:
        assert bundle.read("__main__.py") == b"print('hi')\n"


def test_launcher_exe_reports_a_missing_stub(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(askpass_launcher, "_console_launcher_stub", lambda: None)
    path = tmp_path / "askpass.exe"
    assert not askpass_launcher.write_python_launcher_exe(str(path), "")
    assert not path.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="runs a Windows launcher exe")
def test_launcher_exe_passes_prompt_verbatim(tmp_path) -> None:
    path = tmp_path / "askpass.exe"
    marker = tmp_path / "pwned.txt"
    source = "import sys\nsys.stdout.write(repr(sys.argv[1]))\n"
    if not askpass_launcher.write_python_launcher_exe(str(path), source):
        pytest.skip("pip's launcher is not available")
    prompt = (
        "first line\nsecond (yes/no)? "
        f'"&echo>"{marker}"&rem "%USERNAME%'
    )
    completed = subprocess.run(
        [str(path), prompt], capture_output=True, text=True, timeout=30
    )
    assert completed.stdout == repr(prompt)
    assert not marker.exists()
