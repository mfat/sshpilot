"""Backups through the daemon's own service wiring, whole profiles at a time.

The unit tests call the backup functions with the pieces each needs. Merge
protection passed all of them and did nothing in the app, because the daemon
never handed one piece over; here the daemon's factory builds everything.

``release_6_5_6/backup.spbk`` was written by that release: what users have on
disk must stay readable.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX home layout")

DRIVER = Path(__file__).with_name("_backup_profile.py")
OLD_BACKUP = Path(__file__).parents[1] / "fixtures" / "release_6_5_6" / "backup.spbk"
EVERYTHING = dict(app_settings=True, ssh_config=True, known_hosts=True, secrets=True,
                  private_keys=True)
CONFIG = """# my notes
Include conf.d/*.conf

Host web
    HostName 10.0.0.1
    User alice
    IdentityFile ~/.ssh/id_web
    LocalForward 8080 ${DBHOST}:80
    LocalForward 9090 intranet:90

Host tunnel
    HostName 10.0.0.1
    User alice
    Port 2222

Host plain
    HostName 10.0.0.9
    User bob

Match host *.corp
    ProxyJump web

Host *
    ServerAliveInterval 30
"""


def _run(home, *args):
    environment = {k: v for k, v in os.environ.items()
                   if not k.startswith(("SSHPILOT", "XDG", "SSH_AUTH", "DBUS"))}
    environment["PYTHONPATH"] = os.pathsep.join(sys.path)
    os.makedirs(home, exist_ok=True)
    done = subprocess.run([sys.executable, str(DRIVER), str(home), *map(str, args)],
                          env=environment, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-3000:]
    return done.stdout


def _describe(home):
    return json.loads(_run(home, "describe").splitlines()[-1])


def _restore(home, backup, mode):
    _run(home, "import", backup, json.dumps({**EVERYTHING, "mode": mode}))
    return _describe(home)


def _check_contents(profile):
    assert set(profile["connections"]) == {"web", "tunnel", "plain", "db", "desk"}
    assert profile["connections"]["plain"]["display_name"] == "Plain host"
    desk = profile["connections"]["desk"]
    assert (desk["protocol"], desk["port"], desk["plugin_data"]) == (
        "rdp", 3389, {"domain": "CORP", "size": "1600x900"})
    assert profile["groups"] == [["Prod", "Work", "", ["web"]], ["Work", None, "#ff0000", ["desk"]]]
    assert profile["metadata"]["web"] == {"pre_command": "echo hi", "tags": ["prod", "eu"]}
    assert profile["profile of db"] == "Ops"
    assert profile["profile passwords"] == {"Ops": "pw-ops"}
    assert profile["passwords"]["db"] == "pw-ops"
    assert profile["passwords"]["plain"] == "pw-plain"
    assert profile["passwords"]["desk"] == "pw-desk"
    assert profile["ssh files"]["conf.d/work.conf"] == (
        "Host db\n    HostName 10.0.0.2\n    User ops\n")
    assert (profile["font"], profile["sidebar"]) == ("Mono 13", 333)


@pytest.fixture(scope="module")
def restored(tmp_path_factory):
    """The old release's backup, restored by this one into an empty profile."""
    home = tmp_path_factory.mktemp("restored")
    return home, _restore(home, OLD_BACKUP, "replace")


def test_a_6_5_6_backup_restores_in_full(restored):
    _home, profile = restored
    _check_contents(profile)
    assert profile["ssh files"]["config"] == CONFIG
    # That release kept one password for both ports; it is either server's.
    assert (profile["passwords"]["web"], profile["passwords"]["tunnel"]) == (None, None)


@pytest.mark.parametrize("encrypted", [True, False], ids=["encrypted", "plain"])
def test_what_is_exported_is_what_comes_back(restored, tmp_path, encrypted):
    home, _profile = restored
    _run(home, "password", "web", "pw-web")
    _run(home, "password", "tunnel", "pw-tunnel")
    key = home / ".ssh" / "id_web"
    if not key.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
    before = _describe(home)
    backup = tmp_path / "backup.spbk"
    _run(home, "export", backup, json.dumps({**EVERYTHING, "encrypted": encrypted}))
    assert (b"pw-web" in backup.read_bytes()) is False

    after = _restore(tmp_path / "elsewhere", backup, "replace")
    assert after == before
    assert (tmp_path / "elsewhere/.ssh/id_web").stat().st_mode & 0o777 == 0o600
    _check_contents(after)
    assert (after["passwords"]["web"], after["passwords"]["tunnel"]) == ("pw-web", "pw-tunnel")


def test_merge_adds_hosts_and_leaves_what_is_there(tmp_path):
    home = tmp_path / "mine"
    (home / ".ssh").mkdir(parents=True)
    mine = ("Host mine\n    HostName 192.0.2.1\n    User me\n\n"
            "Host web\n    HostName 192.0.2.2\n    User me\n\nHost *\n    Compression yes\n")
    (home / ".ssh" / "config").write_text(mine)
    _run(home, "password", "web", "my own")

    for _again in range(2):  # importing the same backup twice changes nothing more
        profile = _restore(home, OLD_BACKUP, "merge")
        assert set(profile["connections"]) == {"mine", "web", "tunnel", "plain", "db", "desk"}
        assert profile["connections"]["web"]["hostname"] == "192.0.2.2"
        assert "web" not in profile["metadata"]
        assert profile["groups"] == [["Prod", "Work", "", []], ["Work", None, "#ff0000", ["desk"]]]
        assert profile["passwords"]["web"] == "my own"
        assert profile["passwords"]["plain"] == "pw-plain"
        assert profile["ssh files"]["config"].endswith("\n" + mine)
        assert profile["ssh files"]["config"].count("sshpilot-imported.conf") == 1


@pytest.mark.parametrize("key", ["bob@10.0.0.9", "bob@[10.0.0.9]:22"], ids=["old key", "new key"])
def test_restoring_never_replaces_a_saved_password(restored, tmp_path, key):
    """Also one still saved without its port: the restored key, with it,
    would be read first."""
    home, _profile = restored
    backup = tmp_path / "backup.spbk"
    _run(home, "export", backup, json.dumps(EVERYTHING))
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "secrets.json").write_text(json.dumps({key: "my current"}))
    assert _restore(target, backup, "replace")["passwords"]["plain"] == "my current"


@pytest.mark.parametrize("spelling", ["absolute", "tilde"])
def test_a_linked_host_stays_linked_under_another_home(tmp_path, spelling):
    """The profile's key paths move with the Host block's, so the move is
    not mistaken for an edit of the block."""
    home, elsewhere = tmp_path / "alice", tmp_path / "bob"
    (home / ".ssh").mkdir(parents=True, mode=0o700)
    (home / ".ssh/config").write_text("Host web\n    HostName 10.0.0.1\n")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f",
                    home / ".ssh/id_web"], check=True)
    key = "~/.ssh/id_web" if spelling == "tilde" else str(home / ".ssh/id_web")
    _run(home, "link", "web", json.dumps({
        "name": "Deploy", "username": "deploy", "identity_files": [key],
        "identity_agent": str(home / "agent.sock"),
    }))
    backup = tmp_path / "backup.spbk"
    _run(home, "export", backup, json.dumps({**EVERYTHING, "encrypted": True}))
    _run(elsewhere, "import", backup, json.dumps({**EVERYTHING, "mode": "replace"}))
    state = json.loads(_run(elsewhere, "links").splitlines()[-1])
    assert state["web"]["profile"] == "Deploy" and state["web"]["applied"] is True
    assert state["web"]["identity_agent"] == str(elsewhere / "agent.sock")
    assert str(home) not in (elsewhere / ".ssh/config").read_text()
    if spelling == "absolute":
        assert state["web"]["identity_files"] == [str(elsewhere / ".ssh/id_web")]
