"""One snapshot for the Match exec check, the evaluation and the draft's
test connection.

Each race is made deterministic: a file is changed at the moment OpenSSH
is about to read it, after the draft's new commands were checked. Whatever
the change would run must not run, and what OpenSSH reads must be what was
checked. Every command is a harmless ``touch`` of a marker file.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

import conftest  # noqa: F401  (installs the GI stub)

from sshpilot.api.errors import SshPilotError  # noqa: E402
from sshpilot.api.models.connections import EvaluateSshConfigDraftRequest  # noqa: E402
from sshpilot.core import ssh_config_draft  # noqa: E402
from sshpilot.core.ssh_config_draft import DraftContext, evaluate_draft  # noqa: E402
from sshpilot.core.ssh_config_snapshot import SnapshotError  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt", reason="touch and POSIX modes")


def _values(evaluation):
    return {v.key: v.value for v in evaluation.values}


def _change_before_ssh_reads(monkeypatch, change):
    """Run *change* once, right before the first ``ssh -G`` of an
    evaluation: after the draft's commands were checked."""
    real = ssh_config_draft._query
    done = []

    def query(config_file, host, run=None, **kwargs):
        if not done and config_file != os.devnull:
            done.append(True)
            change()
        return real(config_file, host, run, **kwargs)

    monkeypatch.setattr(ssh_config_draft, "_query", query)


@pytest.fixture
def tree(tmp_path):
    """A saved root that includes nothing, and a draft that adds
    ``Include inc.conf`` (which includes deep.conf), whose one command the
    user agreed to."""
    agreed, unseen = tmp_path / "agreed", tmp_path / "unseen"
    deep = tmp_path / "deep.conf"
    deep.write_text("Host web\n    Port 2201\n")
    inc = tmp_path / "inc.conf"
    inc.write_text(f'Include {deep}\nMatch exec "touch {agreed}"\n    User checked\n')
    root = tmp_path / "config"
    root.write_text("")
    for path in (deep, inc, root):
        path.chmod(0o644)
    return dict(root=root, inc=inc, deep=deep, agreed=agreed, unseen=unseen,
                draft=f"Include {inc}\n", allowed=(f"touch {agreed}",))


def _evaluate(tree, **kwargs):
    return evaluate_draft(
        EvaluateSshConfigDraftRequest(
            text=tree["draft"], host="web", allowed_exec=tree["allowed"], **kwargs
        ),
        DraftContext(str(tree["root"]), isolated=True), "",
    )


def _add_unseen(tree, path):
    return lambda: path.write_text(
        f'Match exec "touch {tree["unseen"]}"\n    User changed\n' + path.read_text()
    )


@pytest.mark.parametrize("which", ["inc", "deep"])
def test_a_newly_included_file_changed_after_consent_runs_nothing_unasked(
    tree, monkeypatch, which
):
    _change_before_ssh_reads(monkeypatch, _add_unseen(tree, tree[which]))
    evaluation = _evaluate(tree)
    assert evaluation.evaluated, evaluation.errors
    assert tree["agreed"].exists() and not tree["unseen"].exists()
    assert (_values(evaluation)["user"], _values(evaluation)["port"]) == ("checked", "2201")


def test_a_file_created_after_consent_is_not_read(tmp_path, monkeypatch):
    unseen = tmp_path / "unseen"
    folder = tmp_path / "conf.d"
    folder.mkdir()
    root = tmp_path / "config"
    root.write_text("")
    late = folder / "late.conf"
    _change_before_ssh_reads(monkeypatch, lambda: late.write_text(
        f'Match exec "touch {unseen}"\n    User late\n'
    ))
    evaluation = evaluate_draft(
        EvaluateSshConfigDraftRequest(
            text=f"Include {folder}/*.conf\nHost web\n    User checked\n", host="web"
        ),
        DraftContext(str(root), isolated=True), "",
    )
    assert evaluation.evaluated, evaluation.errors
    assert not unseen.exists() and _values(evaluation)["user"] == "checked"


def test_the_draft_of_an_included_file_reads_the_root_once(tree, monkeypatch):
    root, inc = tree["root"], tree["inc"]
    root.write_text(f"Include {inc}\n")
    _change_before_ssh_reads(monkeypatch, _add_unseen(tree, root))
    evaluation = evaluate_draft(
        EvaluateSshConfigDraftRequest(text=inc.read_text(), host="web", file="inc.conf",
                                      allowed_exec=tree["allowed"]),
        DraftContext(str(root), isolated=True, target_path=str(inc)), inc.read_text(),
    )
    assert evaluation.evaluated, evaluation.errors
    assert not tree["unseen"].exists() and _values(evaluation)["user"] == "checked"


def test_a_command_in_a_newly_included_file_still_waits_for_consent(tree):
    tree["deep"].write_text(f'Match exec "touch {tree["unseen"]}"\n')
    evaluation = _evaluate(tree)
    assert evaluation.pending_exec == (f"touch {tree['unseen']}",)
    assert not tree["agreed"].exists() and not tree["unseen"].exists()


# -- what cannot be copied faithfully is not read at all ----------------------------

@pytest.mark.parametrize("case", ["unreadable", "not_text", "world_writable"])
def test_an_include_that_cannot_be_copied_fails_closed(tree, case):
    deep = tree["deep"]
    if case == "unreadable":
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("root reads every file")
        deep.chmod(0)
    elif case == "not_text":
        deep.write_bytes(b"Host web\n    User \xff\xfe\n")
    else:
        deep.chmod(0o666)
    with pytest.raises(SnapshotError):
        DraftContext(str(tree["root"]), isolated=True).snapshot(tree["draft"])
    evaluation = _evaluate(tree)
    assert not evaluation.evaluated and str(deep) in evaluation.errors[0].diagnostic
    assert not tree["agreed"].exists()


def test_openssh_refuses_a_world_writable_include_too(tree):
    """The permission rule copied is OpenSSH's own."""
    tree["deep"].chmod(0o666)
    tree["root"].write_text(tree["draft"])
    out = subprocess.run(["ssh", "-F", str(tree["root"]), "-G", "web"], capture_output=True,
                         text=True, stdin=subprocess.DEVNULL, timeout=30)
    assert out.returncode != 0 and "Bad owner or permissions" in out.stderr


# -- the draft's test connection ------------------------------------------------

def _repo(tmp_path, config=""):
    from sshpilot.core.connections.repository import ConnectionRepository
    from sshpilot.core.connections.ssh_config_store import SshConfigStore

    root = tmp_path / "ssh_config"
    root.write_text(config)
    return ConnectionRepository(
        ssh_store=SshConfigStore(root),
        state_path=tmp_path / "connections.json",
        legacy_config_path=tmp_path / "config.json",
        isolated=False,
    ), root


def _service(repo):
    from sshpilot.core.connection_application_service import ConnectionApplicationService

    return ConnectionApplicationService(
        repo, client_name="snapshot-test", allow_cross_thread_commands=True,
    )


def _draft_request(text, host, **kwargs):
    return EvaluateSshConfigDraftRequest(text=text, host=host, **kwargs)


def _ssh_g(config, host="web"):
    out = subprocess.run(["ssh", "-F", str(config), "-G", host], capture_output=True,
                         text=True, stdin=subprocess.DEVNULL, timeout=30)
    assert out.returncode == 0, out.stderr
    return dict(line.split(" ", 1) for line in out.stdout.splitlines() if " " in line)


@pytest.mark.parametrize("when", ["between_check_and_write", "after_write"])
def test_the_test_connection_launches_what_was_checked(tmp_path, monkeypatch, when):
    agreed, unseen = tmp_path / "agreed", tmp_path / "unseen"
    inc = tmp_path / "inc.conf"
    inc.write_text(f'Match exec "touch {agreed}"\n    User checked\n')
    inc.chmod(0o644)
    repo, _root = _repo(tmp_path, "Host web\n    HostName 127.0.0.1\n")
    service = _service(repo)
    draft = f"Include {inc}\nHost web\n    HostName 127.0.0.1\n"
    change = (lambda: inc.write_text(
        f'Match exec "touch {unseen}"\n    User changed\n' + inc.read_text()))
    if when == "between_check_and_write":
        real = repo._transient.create_from_draft

        def create(write, *args, **kwargs):
            change()
            return real(write, *args, **kwargs)

        monkeypatch.setattr(repo._transient, "create_from_draft", create)
    details = service.open_draft_test_connection(
        _draft_request(draft, "web", allowed_exec=(f"touch {agreed}",))
    )
    if when == "after_write":
        change()
    config = Path(repo.get_record(details.id).source)
    assert _ssh_g(config)["user"] == "checked"
    assert agreed.exists() and not unseen.exists()
    for path in config.parent.rglob("*"):
        if path.is_file():
            for line in path.read_text().splitlines():
                if line.strip().lower().startswith("include "):
                    assert str(config.parent) in line, line


def test_a_test_connection_that_cannot_be_copied_is_refused(tmp_path):
    inc = tmp_path / "inc.conf"
    inc.write_text("Host web\n")
    inc.chmod(0o666)
    repo, _root = _repo(tmp_path, "")
    with pytest.raises(SshPilotError):
        _service(repo).open_draft_test_connection(_draft_request(f"Include {inc}\n", "web"))
