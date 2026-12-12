"""Directory listings say what each symbolic link leads to."""

from types import SimpleNamespace

from sshpilot.api.models.operations import (
    ListDirectoryRequest,
    RemoteFileEntry,
    RemoteFileType,
)
from sshpilot.api.transport.codec import (
    remote_file_entry_from_wire,
    remote_file_entry_to_wire,
)

from tests.daemon.test_sftp_runtime import _make_runtime, _ready_service

_LINK, _DIR, _FILE = 0o120777, 0o040755, 0o100644


def _attr(name, mode):
    return SimpleNamespace(
        filename=name, st_mode=mode, st_size=1, st_uid=0, st_gid=0, st_mtime=1
    )


def _list(names, targets, limit=None):
    runtime, runner = _make_runtime()
    owner, summary, client = _ready_service(runtime, runner)
    asked = []
    client.listdir_attr = lambda _path: [_attr(*item) for item in names]

    def _stat_many(paths, *, missing_on_error=False):
        assert missing_on_error
        asked.append(list(paths))
        return [_attr("", targets[p]) if p in targets else None for p in paths]

    client.stat_many = _stat_many
    result = runtime.list_directory(
        ListDirectoryRequest(
            connection_id=summary.connection_id,
            path="/srv",
            service_id=summary.id,
            limit=limit,
        ),
        client_id=owner,
    )
    return result, asked


def test_links_carry_the_type_of_their_target():
    result, asked = _list(
        [("docs", _DIR), ("to-dir", _LINK), ("to-file", _LINK), ("broken", _LINK)],
        {"/srv/to-dir": _DIR, "/srv/to-file": _FILE},
    )
    assert {e.name: (e.file_type, e.target_type) for e in result.entries} == {
        "docs": (RemoteFileType.DIRECTORY, None),
        "to-dir": (RemoteFileType.SYMLINK, RemoteFileType.DIRECTORY),
        "to-file": (RemoteFileType.SYMLINK, RemoteFileType.REGULAR),
        "broken": (RemoteFileType.SYMLINK, None),
    }
    assert asked == [["/srv/to-dir", "/srv/to-file", "/srv/broken"]]


def test_no_extra_requests_without_links_or_past_the_limit():
    _result, asked = _list([("docs", _DIR), ("late", _LINK)], {}, limit=1)
    assert asked == []


def test_target_type_survives_the_wire():
    for target in (RemoteFileType.DIRECTORY, None):
        entry = RemoteFileEntry(
            name="l", path="/l", file_type=RemoteFileType.SYMLINK, target_type=target
        )
        assert remote_file_entry_from_wire(remote_file_entry_to_wire(entry)) == entry
