"""One daemon's services over a throwaway home, for ``test_backup_round_trip``.

Run as ``python _backup_profile.py HOME ACTION [ARG...]`` in a process of its
own: the services are built by the daemon's own factory, with its own wiring.
Only the secret store (a JSON file) and the passphrase dialog are stand-ins.
"""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

PASSPHRASE = "correct horse"


class FileSecrets:
    name = "libsecret"
    session_backed = False

    def __init__(self, path):
        self._path = Path(path)

    def _read(self):
        return json.loads(self._path.read_text()) if self._path.exists() else {}

    def is_available(self):
        return True

    is_unlocked = is_available

    def store(self, spec, secret):
        self._path.write_text(json.dumps({**self._read(), spec.keyring_account: secret}))
        return True

    def lookup(self, spec):
        return self._read().get(spec.keyring_account)

    def delete(self, spec):
        data = self._read()
        found = data.pop(spec.keyring_account, None) is not None
        self._path.write_text(json.dumps(data))
        return found


class Passphrase:
    def create(self, **_kwargs):
        return SimpleNamespace(id="prompt", session_id=None)

    def wait_for_result(self, _prompt, **_kwargs):
        return SimpleNamespace(secret=bytearray(PASSPHRASE.encode()))

    def request_client_secret(self, **_kwargs):
        return bytearray(PASSPHRASE.encode())

    def request_client_secret_with_status(self, **_kwargs):
        from sshpilot.api.models.interactions import InteractionState

        return bytearray(PASSPHRASE.encode()), InteractionState.ANSWERED


def services(home):
    for name, folder in (("XDG_CONFIG_HOME", "config"), ("XDG_DATA_HOME", "data"),
                         ("XDG_STATE_HOME", "state"), ("XDG_CACHE_HOME", "cache"),
                         ("XDG_RUNTIME_DIR", "run"), ("SSHPILOT_SSH_DIR", ".ssh")):
        os.makedirs(f"{home}/{folder}", mode=0o700, exist_ok=True)
        os.environ[name] = f"{home}/{folder}"
    os.environ["HOME"] = home
    from sshpilot.daemon.cli import _production_core_services
    from sshpilot.secret_storage import get_secret_manager

    secrets = FileSecrets(f"{home}/secrets.json")
    get_secret_manager()._backends = {"libsecret": secrets, "keyring": secrets}
    core = _production_core_services()
    core.secrets.attach_interaction_broker(Passphrase())
    return core


def profiles(core):
    return next(v for v in vars(core.login_profiles).values()
                if type(v).__name__ == "LoginProfileService")


def describe(core, home):
    repo = core.connections._repository
    repo.reload()
    store = repo.snapshot_for_backup()
    groups = {g["id"]: g["name"] for g in store["groups"]}
    config = json.loads(Path(home, "config/sshpilot/config.json").read_text())
    login = profiles(core)
    return {
        "connections": {c["id"]: c for c in store["connections"]},
        "groups": sorted([g["name"], groups.get(g.get("parent_id")), g.get("color", ""),
                          sorted(g["connection_ids"])] for g in store["groups"]),
        "metadata": {m["connection_id"]: {k: v for k, v in m["values"].items()
                                          if k != "login_profile"}
                     for m in store["metadata"]},
        "profile of db": getattr(getattr(login.effective_for("db"), "profile", None), "name", None),
        "passwords": {c["id"]: core.connections.lookup_daemon_password(c["id"])
                      for c in store["connections"]},
        "profile passwords": {p.name: login.lookup_password(p.id) for p in login.list_profiles()},
        "ssh files": {str(p.relative_to(f"{home}/.ssh")): p.read_text()
                      for p in sorted(Path(home, ".ssh").rglob("*")) if p.is_file()},
        "font": config["terminal"]["font"],
        "sidebar": config["ui"]["sidebar_width"],
    }


def main(home, action, *args):
    core = services(home)
    if action == "describe":
        print(json.dumps(describe(core, home), default=list))
        return
    if action == "password":
        assert core.connections.store_daemon_password(*args)
        return
    if action == "link":
        login = profiles(core)
        login.assign_connections(
            [args[0]], "explicit", login.create_profile(json.loads(args[1])).id)
        return
    if action == "links":
        login = profiles(core)
        print(json.dumps({
            cid: {"profile": eff and eff.profile.name, "applied": login.is_applied(link, eff),
                  "identity_agent": eff and eff.profile.identity_agent,
                  "identity_files": list(eff.profile.identity_files) if eff else []}
            for cid, link, eff in login.link_states()}))
        return
    request = dict(options=json.loads(args[1]), owner_client_id="test")
    result = (core.secrets.export_backup(destination=args[0], **request)
              if action == "export"
              else core.secrets.import_backup(source=args[0], **request))
    assert result.status.value == "success", result.message


if __name__ == "__main__":
    main(*sys.argv[1:])
