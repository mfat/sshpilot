"""Symbolic links in the file manager: a link to a folder looks and opens like
a folder, while deleting, copying and moving still act on the link."""

import os
from datetime import datetime, timezone

import pytest

from sshpilot.api.models.operations import RemoteFileEntry, RemoteFileType

pytestmark = pytest.mark.skipif(os.name == "nt", reason="creates symbolic links")


def _window(module):
    window = module.FileManagerWindow.__new__(module.FileManagerWindow)
    shown = []

    class _Pane:
        def show_entries(self, path, entries):
            shown.extend(entries)

        def show_toast(self, *_args, **_kwargs):
            pass

    window._left_pane = _Pane()
    window._local_pane = lambda: window._left_pane
    window._apply_pending_highlight = lambda *_a: None
    window._start_local_count_pass = lambda *_a: None
    window._watch_local_folder = lambda *_a: None
    window._refreshing_panes = set()
    window._pending_highlights = {}
    window._refresh_local_listing = lambda *_a: None
    return window, shown


def test_local_listing_tells_links_to_folders_from_other_links(
    load_file_manager_window, tmp_path
):
    module = load_file_manager_window()
    (tmp_path / "docs").mkdir()
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "to-docs").symlink_to("docs")
    (tmp_path / "to-file").symlink_to("a.txt")
    (tmp_path / "broken").symlink_to("missing")
    window, shown = _window(module)

    window._load_local(str(tmp_path))

    assert {e.name: (e.is_dir, e.is_link, e.links_to_dir) for e in shown} == {
        "docs": (True, False, False),
        "a.txt": (False, False, False),
        "to-docs": (False, True, True),
        "to-file": (False, True, False),
        "broken": (False, True, False),
    }


@pytest.mark.parametrize(
    "file_type, target_type, expected",
    [
        (RemoteFileType.SYMLINK, RemoteFileType.DIRECTORY, (False, True, True)),
        (RemoteFileType.SYMLINK, RemoteFileType.REGULAR, (False, True, False)),
        (RemoteFileType.SYMLINK, None, (False, True, False)),
        (RemoteFileType.DIRECTORY, None, (True, False, False)),
    ],
)
def test_remote_entry_mapping(file_type, target_type, expected):
    from sshpilot.daemon_sftp_backend import _remote_entry_to_file_entry

    entry = _remote_entry_to_file_entry(
        RemoteFileEntry(
            name="x",
            path="/x",
            file_type=file_type,
            modified_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            target_type=target_type,
        )
    )
    assert (entry.is_dir, entry.is_link, entry.links_to_dir) == expected


@pytest.mark.parametrize("remote", [False, True])
def test_activating_a_link_to_a_folder_opens_it(load_file_manager_window, remote):
    module = load_file_manager_window()
    pane = module.FilePane.__new__(module.FilePane)
    pane._is_remote = remote
    pane._current_path = "/srv"
    pane._entries = [
        module.FileEntry("www", False, 4, 0.0, is_link=True, links_to_dir=True)
    ]
    emitted = []
    pane.emit = lambda *args: emitted.append(args)

    pane._on_list_activate(None, 0)

    assert emitted == [("path-changed", "/srv/www")]


def test_links_to_folders_sort_with_folders(load_file_manager_window):
    module = load_file_manager_window()
    pane = module.FilePane.__new__(module.FilePane)
    pane._sort_key = "name"
    pane._sort_descending = False
    entries = [
        module.FileEntry("a.txt", False, 1, 0.0),
        module.FileEntry("z-link", False, 4, 0.0, is_link=True, links_to_dir=True),
        module.FileEntry("docs", True, 0, 0.0),
    ]
    assert [e.name for e in pane._sort_entries(entries)] == ["docs", "z-link", "a.txt"]


@pytest.mark.parametrize("move", [True, False])
def test_folder_is_not_pasted_into_itself_through_a_link(
    load_file_manager_window, tmp_path, move
):
    """shutil.move() would copy the folder into itself and delete it all."""
    module = load_file_manager_window()
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "keep.txt").write_text("keep")
    (tmp_path / "link").symlink_to("docs")
    window, _shown = _window(module)
    prompts = []
    window._confirm_into_itself_skip = lambda **kwargs: prompts.append(
        kwargs["invalid_count"]
    )

    window._perform_local_clipboard_operation(
        [module.FileEntry("docs", True, 0, 0.0)],
        str(tmp_path),
        str(tmp_path / "link"),
        move,
    )

    assert prompts == [1]
    assert sorted(os.listdir(docs)) == ["keep.txt"]
    assert (docs / "keep.txt").read_text() == "keep"


def test_link_is_not_moved_into_the_folder_it_leads_to(
    load_file_manager_window, tmp_path
):
    module = load_file_manager_window()
    (tmp_path / "docs").mkdir()
    (tmp_path / "link").symlink_to("docs")
    window, _shown = _window(module)
    prompts = []
    window._confirm_into_itself_skip = lambda **kwargs: prompts.append(1)

    window._perform_local_clipboard_operation(
        [module.FileEntry("link", False, 4, 0.0, is_link=True, links_to_dir=True)],
        str(tmp_path),
        str(tmp_path / "link"),
        True,
    )

    assert prompts == [1]
    assert (tmp_path / "link").is_symlink()
