"""Ásbrú import apply path through ConnectionApplicationService."""
from __future__ import annotations

from pathlib import Path

import pytest

from sshpilot.api.models.connections import AsbruImportMessageCode as Code, AsbruImportRequest
from sshpilot.core.connection_application_service import ConnectionApplicationService
from tests.helpers.fake_connection_repository import make_test_repository


pytest.importorskip("yaml")


SAMPLE = """
g1:
  _is_group: 1
  name: Lab
  parent: __PAC__EXPORTED__
c1:
  _is_group: 0
  name: lab-host
  parent: g1
  method: SSH
  ip: 192.0.2.10
  user: alice
  options: "-L 18080:localhost:80"
  jump ip: jump.example
  jump user: juser
  public_key: ~/.ssh/id_ed25519
c2:
  _is_group: 0
  name: lab-host
  parent: g1
  method: SSH
  ip: 192.0.2.11
  user: bob
"""


def test_preview_and_import_asbru(tmp_path: Path):
    client = ConnectionApplicationService(make_test_repository())
    export = tmp_path / "export.yml"
    export.write_text(SAMPLE, encoding="utf-8")

    preview = client.preview_asbru_import(str(export))
    assert preview.ok
    assert "lab-host" in preview.connections_to_add
    assert "lab-host-2" in preview.connections_to_add
    assert "Lab" in preview.groups_to_add

    result = client.import_asbru(AsbruImportRequest(source=str(export)))
    assert result.ok, (result.errors, result.partial_failures, result.message)
    assert result.message.code is Code.IMPORTED
    assert set(result.connections_added) == {"lab-host", "lab-host-2"}
    assert "Lab" in result.groups_added

    nicknames = {c.nickname for c in client.list_connections()}
    assert {"lab-host", "lab-host-2"} <= nicknames

    host = next(c for c in client.list_connections() if c.nickname == "lab-host")
    details = client.get_connection(host.id)
    assert details.hostname == "192.0.2.10"
    assert details.username == "alice"
    assert details.proxy_jump == ("juser@jump.example",)
    assert details.forwarding_rule_count == 1
    editor = client.get_connection_editor(host.id)
    assert editor.identity_files == ("~/.ssh/id_ed25519",)

    again = client.import_asbru(AsbruImportRequest(source=str(export)))
    assert again.connections_added == ()
    assert set(again.connections_skipped) == {"lab-host", "lab-host-2"}
    assert again.message.code is Code.ALL_EXIST
    client.close()


def test_missing_and_invalid_export_return_structured_errors(tmp_path: Path):
    client = ConnectionApplicationService(make_test_repository())
    missing = client.preview_asbru_import(str(tmp_path / "missing.yml"))
    assert missing.errors[0].code is Code.EXPORT_NOT_FOUND
    assert missing.errors[0].parameters == {"path": str(tmp_path / "missing.yml")}

    invalid_path = tmp_path / "invalid.yml"
    invalid_path.write_text("a: [broken", encoding="utf-8")
    invalid = client.import_asbru(AsbruImportRequest(source=str(invalid_path)))
    assert not invalid.ok
    assert invalid.message.code is Code.PARSE_FAILED
    assert invalid.errors[0].code is Code.YAML_INVALID
    assert invalid.errors[0].diagnostic
    client.close()


def test_partial_group_failure_keeps_opaque_detail_separate(tmp_path: Path, monkeypatch):
    client = ConnectionApplicationService(make_test_repository())
    export = tmp_path / "export.yml"
    export.write_text(SAMPLE, encoding="utf-8")

    from sshpilot.api.errors import ErrorCode, SshPilotError

    def fail_groups(*_args, **_kwargs):
        raise SshPilotError(ErrorCode.PERSISTENCE_FAILED, "opaque repository detail")

    monkeypatch.setattr(client._repository, "create_groups", fail_groups)
    result = client.import_asbru(AsbruImportRequest(source=str(export)))
    assert not result.ok
    assert result.message.code is Code.PARTIAL_FAILURES
    failure = result.partial_failures[0]
    assert failure.code is Code.GROUP_CREATE_FAILED
    assert failure.parameters == {"name": "Lab"}
    assert failure.diagnostic == "opaque repository detail"
    client.close()


def _real_service(tmp_path: Path):
    from sshpilot.core.connections.repository import ConnectionRepository
    from sshpilot.core.connections.ssh_config_store import SshConfigStore

    repository = ConnectionRepository(
        ssh_store=SshConfigStore(tmp_path / "ssh_config"),
        state_path=tmp_path / "connections.json",
        legacy_config_path=None,
        isolated=False,
    )
    return ConnectionApplicationService(repository), repository


def _export(tmp_path: Path, count: int) -> Path:
    export = tmp_path / f"hosts-{count}.yml"
    export.write_text(
        "".join(
            f"g{n}:\n  _is_group: 1\n  name: G{n}\n"
            + (f"  parent: g{n - 1}\n" if n % 2 else "")
            + f"c{n}:\n  name: h{n}\n  parent: g{n}\n  method: SSH\n  ip: 192.0.2.1\n"
            for n in range(count)
        ),
        encoding="utf-8",
    )
    return export


def test_import_commits_once_for_groups_and_once_for_connections(tmp_path: Path, monkeypatch):
    """One transaction per entry made the time grow with the square of the entries."""
    from sshpilot.core.connections import ssh_config_store

    loads = []
    real_load = ssh_config_store.load_ssh_configuration

    def counting_load(*args, **kwargs):
        loads.append(1)
        return real_load(*args, **kwargs)

    monkeypatch.setattr(ssh_config_store, "load_ssh_configuration", counting_load)
    client, repository = _real_service(tmp_path)
    changes = []
    repository.add_listener(changes.append)
    loads.clear()

    small = client.import_asbru(AsbruImportRequest(source=str(_export(tmp_path, 2))))
    loads_for_two, changes_for_two = len(loads), len(changes)
    loads.clear()
    changes.clear()
    large = client.import_asbru(AsbruImportRequest(source=str(_export(tmp_path, 40))))

    assert small.ok and large.ok
    assert len(large.connections_added) == len(large.groups_added) == 38
    assert (len(loads), len(changes)) == (loads_for_two, changes_for_two)
    assert changes_for_two == 2
    snapshot = repository.snapshot()
    groups = {group.name: group for group in snapshot.groups}
    assert all(groups[f"G{n}"].connection_ids == (f"h{n}",) for n in range(40))
    assert all(
        groups[f"G{n}"].parent_id == (groups[f"G{n - 1}"].id if n % 2 else None)
        for n in range(40)
    )
    assert snapshot.root_connection_ids == ()
    client.close()


def test_failed_connection_transaction_is_reported_for_every_entry(tmp_path: Path, monkeypatch):
    client, repository = _real_service(tmp_path)

    def fail_write(*_args, **_kwargs):
        raise OSError("injected state write failure")

    monkeypatch.setattr(
        "sshpilot.core.connections.repository.write_pending_identity_transaction",
        fail_write,
    )
    export = tmp_path / "export.yml"
    export.write_text(
        "one:\n  name: a\n  method: SSH\n  ip: 192.0.2.1\n"
        "two:\n  name: b\n  method: SSH\n  ip: 192.0.2.2\n",
        encoding="utf-8",
    )

    result = client.import_asbru(AsbruImportRequest(source=str(export)))

    assert not result.ok
    assert result.connections_added == ()
    assert [(f.code, f.parameters["nickname"]) for f in result.partial_failures] == [
        (Code.CONNECTION_CREATE_FAILED, "a"), (Code.CONNECTION_CREATE_FAILED, "b"),
    ]
    assert repository.snapshot().connections == ()
    assert not (tmp_path / "ssh_config").exists()
    client.close()
