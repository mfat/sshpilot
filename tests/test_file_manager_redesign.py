"""The file manager redesign: path bar favorites, the two-state bottom bar,
the Access column and the transfer button's wording."""

import importlib
import sys
import types

import pytest

from sshpilot.file_manager import locations
from sshpilot.file_manager.locations import FAVORITE, RECENT, LocationBook, host_key


class _Settings:
    def __init__(self):
        self.data = {}

    def get_setting(self, key, default=None):
        return self.data.get(key, default)

    def set_setting(self, key, value):
        self.data[key] = value


# -- locations ---------------------------------------------------------------


def test_host_key_is_local_without_a_host():
    assert host_key("", "", 22) == "local"
    assert host_key("pilot", "bastion.example.com", 2222) == "pilot@bastion.example.com:2222"
    assert host_key(None, "web-01", None) == "web-01:22"


def test_favorites_are_kept_per_host_and_toggle():
    settings = _Settings()
    book = LocationBook(settings)
    assert book.toggle_favorite("a@h:22", "/var/log/") is True
    assert book.is_favorite("a@h:22", "/var/log")
    assert not book.is_favorite("local", "/var/log")
    assert book.toggle_favorite("a@h:22", "/var/log") is False
    assert book.favorites("a@h:22") == []
    # Host names with dots are keys inside one setting, not setting paths.
    book.set_favorite("u@bastion.example.com:22", "/etc", True)
    assert settings.data[locations.SETTING_KEY]["favorites"] == {
        "u@bastion.example.com:22": ["/etc"]
    }


def test_recent_folders_move_to_front_and_are_capped():
    book = LocationBook(_Settings())
    for index in range(locations.MAX_RECENT + 3):
        book.add_recent("local", f"/tmp/{index}")
    book.add_recent("local", "/tmp/5")
    recent = book.recent("local")
    assert recent[0] == "/tmp/5"
    assert len(recent) == locations.MAX_RECENT
    assert recent.count("/tmp/5") == 1


def test_suggestions_put_favorites_first_and_filter_by_typing():
    book = LocationBook(_Settings())
    book.set_favorite("k", "/var/log", True)
    book.set_favorite("k", "/home/pilot", True)
    book.add_recent("k", "/home/pilot/releases")
    book.add_recent("k", "/home/pilot")  # a favorite too: listed once
    book.add_recent("k", "/srv/www")

    everything = book.suggestions("k", "/srv/www", current="/srv/www")
    assert everything == [
        (FAVORITE, "/var/log"),
        (FAVORITE, "/home/pilot"),
        (RECENT, "/home/pilot/releases"),
    ]
    assert book.suggestions("k", "/home/") == [
        (FAVORITE, "/home/pilot"),
        (RECENT, "/home/pilot/releases"),
    ]
    # A bare word matches any folder name in the path.
    assert book.suggestions("k", "rel") == [(RECENT, "/home/pilot/releases")]


def test_unreadable_settings_give_empty_lists():
    settings = _Settings()
    settings.data[locations.SETTING_KEY] = {"favorites": "nonsense", "recent": {"k": [1, "/x"]}}
    book = LocationBook(settings)
    assert book.favorites("k") == []
    assert book.recent("k") == ["/x"]


def test_a_trailing_slash_means_that_folder_not_a_longer_name():
    book = LocationBook(_Settings())
    for path in ("/srv", "/srv/www", "/srvx"):
        book.set_favorite("k", path, True)
    assert book.suggestions("k", "/srv/") == [(FAVORITE, "/srv"), (FAVORITE, "/srv/www")]
    assert [p for _k, p in book.suggestions("k", "/srv")] == ["/srv", "/srv/www", "/srvx"]


def test_typed_words_match_where_a_folder_name_begins():
    book = LocationBook(_Settings())
    book.set_favorite("k", "/var/www/html", True)
    assert book.suggestions("k", "www/ht") == [(FAVORITE, "/var/www/html")]
    assert book.suggestions("k", "tml") == []  # not inside a name
    # A server's home is unknown: what follows ~ is matched anywhere.
    assert book.suggestions("k", "~/www") == [(FAVORITE, "/var/www/html")]


def test_tilde_is_home_when_it_is_known():
    book = LocationBook(_Settings())
    book.set_favorite("local", "/home/pilot/Projects", True)
    book.set_favorite("local", "/opt/Projects", True)
    assert book.suggestions("local", "~/Pro", home="/home/pilot") == [
        (FAVORITE, "/home/pilot/Projects")
    ]


@pytest.fixture
def windows_local(monkeypatch):
    monkeypatch.setattr(locations, "_LOCAL_WINDOWS", True)


def test_windows_folders_ignore_case_and_trailing_separators(windows_local):
    book = LocationBook(_Settings())
    assert book.set_favorite("local", "C:\\Users\\me\\Projects\\", True)
    assert book.favorites("local") == ["C:\\Users\\me\\Projects"]
    assert book.is_favorite("local", "c:/users/ME/projects")
    assert book.toggle_favorite("local", "c:\\users\\me\\projects") is False
    assert book.favorites("local") == []
    book.set_favorite("local", "D:", True)
    assert book.favorites("local") == ["D:\\"]
    # A server's paths stay POSIX, case and all, on Windows too.
    book.set_favorite("u@h:22", "/Srv/", True)
    assert not book.is_favorite("u@h:22", "/srv")


def test_windows_suggestions_match_folder_names_and_drives(windows_local):
    book = LocationBook(_Settings())
    book.set_favorite("local", "C:\\Users\\me\\Projects", True)
    book.add_recent("local", "C:\\Users\\me\\Downloads")
    book.add_recent("local", "c:\\users\\me\\downloads")  # the same folder
    assert book.recent("local") == ["C:\\Users\\me\\Downloads"]
    assert book.suggestions("local", "proj") == [(FAVORITE, "C:\\Users\\me\\Projects")]
    assert book.suggestions("local", "me\\down") == [(RECENT, "C:\\Users\\me\\Downloads")]
    assert len(book.suggestions("local", "c:/users/")) == 2
    assert book.suggestions("local", "D:") == []
    # Opening the bar in a folder shows everything.
    assert len(book.suggestions(
        "local", "C:\\Users\\me\\Downloads\\", current="c:\\users\\me\\downloads"
    )) == 1


def test_deferred_visits_are_written_once_on_flush():
    settings = _Settings()
    writes = []
    original = settings.set_setting
    settings.set_setting = lambda key, value: (writes.append(key), original(key, value))
    book = LocationBook(settings)
    for path in ("/a", "/b", "/c"):
        book.add_recent("k", path, defer=True)
    assert writes == []
    assert book.recent("k") == ["/c", "/b", "/a"]  # listed before written
    book.flush()
    assert writes == [locations.SETTING_KEY]
    assert settings.data[locations.SETTING_KEY]["recent"] == {"k": ["/c", "/b", "/a"]}
    book.flush()
    assert len(writes) == 1


def test_a_flush_keeps_what_another_pane_wrote_meanwhile():
    settings = _Settings()
    left, right = LocationBook(settings), LocationBook(settings)
    left.add_recent("k", "/left", defer=True)
    right.add_recent("k", "/right")
    right.set_favorite("k", "/fav", True)
    left.flush()
    assert left.recent("k") == ["/left", "/right"]
    assert left.favorites("k") == ["/fav"]


def test_a_favorite_change_writes_pending_visits_too():
    settings = _Settings()
    book = LocationBook(settings)
    book.add_recent("k", "/seen", defer=True)
    book.set_favorite("k", "/fav", True)
    assert not book.has_pending()
    assert settings.data[locations.SETTING_KEY]["recent"] == {"k": ["/seen"]}


# -- pane helpers ---------------------------------------------------------------


@pytest.fixture
def pane_module(load_file_manager_window):
    load_file_manager_window()
    return sys.modules["sshpilot.file_manager.pane"]


def test_split_path_starts_at_home_inside_it(load_file_manager_window):
    load_file_manager_window()
    controls = importlib.import_module("sshpilot.file_manager.pane_controls")
    assert controls.split_path("/home/demo/Projects", "/", "/home/demo") == [
        ("demo", "/home/demo"),
        ("Projects", "/home/demo/Projects"),
    ]
    assert controls.split_path("/etc/nginx", "/", "/home/demo") == [
        ("/", "/"),
        ("etc", "/etc"),
        ("nginx", "/etc/nginx"),
    ]
    assert controls.split_path("C:\\Users\\me", "\\") == [
        ("C:", "C:\\"),
        ("Users", "C:\\Users"),
        ("me", "C:\\Users\\me"),
    ]


def test_selection_summary_counts_files_and_folders(pane_module):
    FileEntry = pane_module.FileEntry
    files = [FileEntry("a.tar.gz", False, 48_200_000, 0), FileEntry("n.txt", False, 2_100, 0)]
    assert pane_module.selection_summary(files).startswith("2 selected · ")
    with_folder = files + [FileEntry("dir", True, 0, 0)]
    assert pane_module.selection_summary(with_folder).endswith("+ 1 folder")
    assert pane_module.selection_summary([FileEntry("dir", True, 0, 0)]) == "1 selected"


def test_access_text(pane_module):
    assert pane_module.access_text(0o40755) == "drwxr-xr-x"
    assert pane_module.access_text(0o100640) == "-rw-r-----"
    assert pane_module.access_text(None) == ""
    # Only the permission bits from the server: the type letter comes from
    # the entry, not "?".
    assert pane_module.access_text(0o755, is_dir=True) == "drwxr-xr-x"
    assert pane_module.access_text(0o644) == "-rw-r--r--"
    assert pane_module.access_text(0o777, is_link=True) == "lrwxrwxrwx"


# -- the bottom bar -------------------------------------------------------------


class _Widget:
    def __init__(self):
        self.visible = True
        self.sensitive = True
        self.text = ""
        self.tooltip = None

    def get_visible(self):
        return self.visible

    def get_sensitive(self):
        return self.sensitive

    def set_visible(self, value):
        self.visible = bool(value)

    def set_sensitive(self, value):
        self.sensitive = bool(value)

    def set_text(self, text):
        self.text = text

    def set_tooltip_text(self, text):
        self.tooltip = text


def _bar_pane(pane_module, *, selected, remote=False, partner_remote=True, can_paste=False):
    FilePane = pane_module.FilePane
    FileEntry = pane_module.FileEntry
    pane = FilePane.__new__(FilePane)
    pane._is_remote = remote
    pane._menu_actions = {}
    pane._action_buttons = {}
    for name in ("copy", "cut", "paste",
                 "rename", "edit", "delete", "clear_selection", "new_folder"):
        button = _Widget()
        button._fm_label = _Widget()
        pane._action_buttons[name] = button
    pane._status_label = _Widget()
    pane._selection_label = _Widget()
    pane._entries = [FileEntry("a.txt", False, 10, 0), FileEntry("b.txt", False, 20, 0)]
    pane._selection_model = types.SimpleNamespace(is_selected=lambda index: index in selected)
    pane.get_selected_entries = lambda: [pane._entries[i] for i in sorted(selected)]
    pane._current_path = "/home/demo"
    pane._can_paste = can_paste
    partner = types.SimpleNamespace(_is_remote=partner_remote, _current_path="/home/pilot")
    pane._partner_pane = partner
    window = types.SimpleNamespace(
        _local_pane=lambda: None if remote and partner_remote else (partner if remote else pane),
        pane_location=lambda p: ("pilot@bastion:22", "bastion") if p is partner else ("local", "This Computer"),
        pane_location_key=lambda p: "pilot@bastion:22" if p is partner else "local",
    )
    pane._get_file_manager_window = lambda: window
    return pane


def _visible(pane):
    return {name for name, button in pane._action_buttons.items() if button.visible}


def test_idle_bar_shows_status_and_new_folder(pane_module):
    pane = _bar_pane(pane_module, selected=set())
    pane._update_menu_state()
    assert _visible(pane) == {"new_folder"}
    assert pane._status_label.visible and not pane._selection_label.visible


def test_idle_bar_offers_paste_when_the_clipboard_has_files(pane_module):
    pane = _bar_pane(pane_module, selected=set(), can_paste=True)
    pane._update_menu_state()
    assert _visible(pane) == {"new_folder", "paste"}


def test_selection_bar_has_no_transfer_button(pane_module):
    # Sending to the other pane is the arrows' and the context menu's job.
    pane = _bar_pane(pane_module, selected={0, 1})
    pane._update_menu_state()
    assert _visible(pane) == {"copy", "cut", "delete", "clear_selection"}
    assert pane._selection_label.visible and not pane._status_label.visible
    assert pane._selection_label.text.startswith("2 selected")


def test_rename_only_for_one_item(pane_module):
    pane = _bar_pane(pane_module, selected={0})
    pane._update_menu_state()
    assert "rename" in _visible(pane)


def test_no_transfer_when_both_panes_show_this_computer(pane_module):
    pane = _bar_pane(pane_module, selected={0}, partner_remote=False)
    assert pane.transfer_action() is None


# -- the Transfers header button ---------------------------------------------------


def _header(states, *, selected_index, allowed=True):
    import sys as _sys
    if "cairo" not in _sys.modules:
        _sys.modules["cairo"] = types.SimpleNamespace()
    from sshpilot.window_tabs import WindowTabsMixin

    pages = [object() for _ in states]
    managers = []
    for state in states:
        rows = [] if state == "idle" else [types.SimpleNamespace(last_state=state)]
        indicator = types.SimpleNamespace(shown_rows=lambda rows=rows: rows)
        fm = types.SimpleNamespace()
        fm.__dict__["_transfer_indicator"] = indicator
        managers.append(fm)

    button = _Widget()
    button.css = set()
    button.add_css_class = button.css.add
    button.remove_css_class = button.css.discard

    class _Window(WindowTabsMixin):
        pass

    window = _Window.__new__(_Window)
    window._headerbar_transfers_button = button
    window.config = types.SimpleNamespace(
        get_setting=lambda key, default=None: allowed if key == "ui.headerbar_show_transfers" else default
    )
    window.tab_view = types.SimpleNamespace(
        get_selected_page=lambda: pages[selected_index] if selected_index is not None else None
    )
    window._file_managers_in_tabs = lambda: [
        (page, fm) for page, fm, state in zip(pages, managers, states) if fm is not None
    ]
    return window, button


@pytest.fixture
def _no_icons(monkeypatch):
    import sshpilot.icon_utils as icon_utils
    monkeypatch.setattr(icon_utils, "set_button_icon", lambda *_a, **_k: None)


def test_header_button_shows_on_a_files_tab(_no_icons):
    window, button = _header(["idle"], selected_index=0)
    window.update_transfers_header_button()
    assert button.visible


def test_header_button_hidden_elsewhere_when_idle(_no_icons):
    window, button = _header(["idle"], selected_index=None)
    window.update_transfers_header_button()
    assert not button.visible


def test_header_button_shows_elsewhere_while_a_transfer_runs(_no_icons):
    window, button = _header(["idle", "running"], selected_index=None)
    window.update_transfers_header_button()
    assert button.visible and "accent" in button.css


def test_header_button_respects_the_view_menu(_no_icons):
    window, button = _header(["running"], selected_index=0, allowed=False)
    window.update_transfers_header_button()
    assert not button.visible


# -- search in folder, the arrows, the idle bar's connection -----------------------


def test_search_keeps_names_containing_the_text(pane_module):
    FilePane = pane_module.FilePane
    FileEntry = pane_module.FileEntry
    pane = FilePane.__new__(FilePane)
    pane._show_hidden = False
    pane._cached_entries = [
        FileEntry("release-2.4.tar.gz", False, 1, 0),
        FileEntry("README.md", False, 1, 0),
        FileEntry("Notes.txt", False, 1, 0),
        FileEntry(".release", False, 1, 0),
    ]
    pane._name_filter = ""
    assert [e.name for e in pane._visible_cached_entries()] == [
        "release-2.4.tar.gz", "README.md", "Notes.txt",
    ]
    pane._name_filter = "re"
    # Case does not matter; hidden files stay hidden.
    assert [e.name for e in pane._visible_cached_entries()] == ["release-2.4.tar.gz", "README.md"]


def test_arrow_sends_the_selection_and_names_where(pane_module):
    pane = _bar_pane(pane_module, selected={0})
    started = []
    pane._on_upload_clicked = lambda _b: started.append("upload")
    text, start = pane.transfer_action()
    assert text == "Upload to bastion"
    start()
    assert started == ["upload"]
    idle = _bar_pane(pane_module, selected=set())
    assert idle.transfer_action() is None


def test_copy_on_one_server_names_the_whole_folder(pane_module):
    pane = _bar_pane(pane_module, selected={0}, remote=True)
    partner = pane._partner_pane
    window = pane._get_file_manager_window()
    window.pane_location_key = lambda p: "pilot@bastion:22"
    partner._current_path = "/"
    text, _start = pane.transfer_action()
    assert text == "Copy to /"
    partner._current_path = "/root"
    assert pane.transfer_action()[0] == "Copy to /root"
    # Both panes in one folder: nowhere to send it.
    partner._current_path = pane._current_path
    assert pane.transfer_action() is None


def test_server_idle_bar_says_who_is_connected(pane_module):
    pane = _bar_pane(pane_module, selected=set(), remote=True)
    identity = {"value": "pilot@10.0.4.12"}
    pane._get_file_manager_window().pane_connection_identity = lambda p: identity["value"]
    pane._update_status_text()
    assert pane._status_label.text == "2 items · connected as pilot@10.0.4.12"
    identity["value"] = "web-01"
    pane._update_status_text()
    assert pane._status_label.text == "2 items · connected to web-01"
    identity["value"] = None
    pane._update_status_text()
    assert pane._status_label.text == "2 items"


def test_connection_identity_only_while_connected(load_file_manager_window):
    module = load_file_manager_window()
    FileManagerWindow = module.FileManagerWindow
    window = FileManagerWindow.__new__(FileManagerWindow)
    left, right = object(), object()
    window._left_pane, window._right_pane = left, right
    window._username, window._host = "pilot", "bastion"
    assert window.pane_connection_identity(right) is None
    window.__dict__["_pane_connected"] = {right: True}
    assert window.pane_connection_identity(right) == "pilot@bastion"
    # The left pane shows this computer: nobody is connected there.
    window.__dict__["_pane_connected"][left] = True
    window.__dict__["_left_connection"] = None
    assert window.pane_connection_identity(left) is None


# -- the transfers panel ---------------------------------------------------------------


def _indicator_with_rows(states):
    from sshpilot.file_manager.transfer_indicator import TransferIndicator

    indicator = TransferIndicator.__new__(TransferIndicator)
    rows = []
    for index, state in enumerate(states):
        row = types.SimpleNamespace(last_state=state, started=float(index), shown=True)
        row.row = types.SimpleNamespace(_fm_transfer_row=row)
        rows.append(row)
    indicator._rows = rows
    return indicator, rows


def test_panel_lists_running_first_then_newest(load_file_manager_window):
    load_file_manager_window()
    indicator, rows = _indicator_with_rows(["done", "running", "failed", "running"])
    import functools
    ordered = sorted(
        [row.row for row in rows], key=functools.cmp_to_key(indicator._panel_sort)
    )
    assert [r._fm_transfer_row for r in ordered] == [rows[3], rows[1], rows[2], rows[0]]
    assert indicator._group_count(0) == 2
    assert indicator._group_count(1) == 2


def test_retry_starts_again_and_drops_the_failed_row(load_file_manager_window):
    load_file_manager_window()
    indicator, rows = _indicator_with_rows(["failed"])
    calls = []
    rows[0].transfer = types.SimpleNamespace(retry_transfer=lambda: calls.append("again"))
    removed = []
    indicator.remove = removed.append
    indicator.retry(rows[0])
    assert calls == ["again"] and removed == [rows[0]]

    def _broken():
        raise OSError("gone")

    rows[0].transfer = types.SimpleNamespace(retry_transfer=_broken)
    removed.clear()
    indicator.retry(rows[0])
    assert removed == []


# -- the header's one/two pane switch ------------------------------------------------


def test_header_layout_switch_follows_the_files_tab(_no_icons):
    window, _button = _header(["idle"], selected_index=0)
    box = _Widget()
    one, two = _Widget(), _Widget()
    for b in (one, two):
        b.active = False
        b.set_active = lambda v, b=b: setattr(b, "active", v)
        b.get_active = lambda b=b: b.active
    window._headerbar_layout_box = box
    window._headerbar_one_pane_button = one
    window._headerbar_two_panes_button = two
    fm = window._file_managers_in_tabs()[0][1]
    state = {"single": True}
    fm.is_single_pane = lambda: state["single"]
    fm.set_single_pane = lambda value: state.__setitem__("single", value)
    window.update_layout_header_switch()
    assert box.visible and one.active
    two.active = True
    window._on_headerbar_layout_toggled(two, False)
    assert state["single"] is False

    other, _b = _header(["idle"], selected_index=None)
    other._headerbar_layout_box = box
    other.update_layout_header_switch()
    assert not box.visible


def _other_view_shown(window):
    window._sidebar_view_stack = types.SimpleNamespace(get_visible_child_name=lambda: "easyenv")


def test_header_buttons_leave_with_the_tabs(_no_icons):
    # Another view (a plugin's) covers the tabs: the Files tab is still the
    # selected one, but its buttons are not shown.
    window, button = _header(["idle"], selected_index=0)
    box = _Widget()
    window._headerbar_layout_box = box
    window._file_managers_in_tabs()[0][1].is_single_pane = lambda: False
    _other_view_shown(window)
    window.update_transfers_header_button()
    assert not button.visible
    assert not box.visible


def test_running_transfer_still_shows_over_another_view(_no_icons):
    window, button = _header(["running"], selected_index=0)
    _other_view_shown(window)
    window.update_transfers_header_button()
    assert button.visible and "accent" in button.css


def test_folder_names_keep_their_spaces():
    book = LocationBook(_Settings())
    book.add_recent("k", "/srv/release ")
    book.set_favorite("k", " /srv/lead", True)
    assert book.recent("k") == ["/srv/release "]
    assert book.favorites("k") == [" /srv/lead"]
    assert not book.is_favorite("k", "/srv/lead")
    book.add_recent("k", "   ")
    assert book.recent("k") == ["/srv/release "]


def test_retry_refuses_once_the_pane_shows_another_server(load_file_manager_window):
    module = load_file_manager_window()
    FileManagerWindow = module.FileManagerWindow
    window = FileManagerWindow.__new__(FileManagerWindow)
    toasts, started = [], []
    pane = types.SimpleNamespace(show_toast=toasts.append)
    shown = {"key": "pilot@a:22", "name": "a"}
    window.pane_location = lambda p: (shown["key"], shown["name"])
    window._start_transfer_batch = lambda *args, **kwargs: started.append((args, kwargs))
    retry = window._transfer_retry("upload", [("/l", "/r", False)], pane, refresh_remote=pane)

    retry()  # same server: goes ahead
    assert len(started) == 1 and started[0][1]["remote_pane"] is pane

    shown.update(key="pilot@b:22", name="b")  # the pane moved to host B
    with pytest.raises(RuntimeError):
        retry()
    assert len(started) == 1
    assert toasts == ["Could not retry: the pane no longer shows a"]


# -- a split tab holds one file manager per terminal ----------------------------


class _Content:
    """Stands in for a file manager's embedded content widget."""

    def __init__(self):
        self.children = set()

    def is_ancestor(self, other):  # GTK: self is a descendant of *other*
        return other is self


class _Focus:
    def __init__(self, inside):
        self.inside = inside

    def is_ancestor(self, other):
        return other is self.inside


def _split_tab(states):
    window, button = _header(["idle"], selected_index=0)
    page = window.tab_view.get_selected_page()
    managers = []
    for state in states:
        rows = [] if state == "idle" else [types.SimpleNamespace(last_state=state)]
        fm = types.SimpleNamespace(_toolbar_view=_Content(), opened=[], single=[])
        fm.__dict__["_transfer_indicator"] = types.SimpleNamespace(shown_rows=lambda rows=rows: rows)
        fm.toggle_transfers_panel = lambda fm=fm: fm.opened.append(True)
        fm.set_single_pane = lambda value, fm=fm: fm.single.append(value)
        fm.is_single_pane = lambda: False
        managers.append(fm)
    window._file_managers_in_tabs = lambda: [(page, fm) for fm in managers]
    return window, button, managers


def test_layout_switch_works_on_the_panel_in_use(_no_icons):
    window, _button, (first, second) = _split_tab(["idle", "idle"])
    window.get_focus = lambda: _Focus(second._toolbar_view)
    window._headerbar_layout_box = _Widget()
    two = _Widget()
    two.get_active = lambda: True
    window._on_headerbar_layout_toggled(two, True)
    assert second.single == [True] and first.single == []


def test_transfers_opens_the_panel_whose_transfer_failed(_no_icons):
    window, _button, (first, second) = _split_tab(["idle", "failed"])
    window.get_focus = lambda: _Focus(first._toolbar_view)  # user is in the first
    window._on_headerbar_transfers_clicked()
    assert second.opened == [True] and first.opened == []


def test_transfers_opens_the_panel_in_use_when_nothing_failed(_no_icons):
    window, _button, (first, second) = _split_tab(["idle", "idle"])
    window.get_focus = lambda: _Focus(second._toolbar_view)
    window._on_headerbar_transfers_clicked()
    assert second.opened == [True] and first.opened == []


def test_header_hears_only_when_the_overall_state_changes(load_file_manager_window):
    module = load_file_manager_window()
    FileManagerWindow = module.FileManagerWindow
    window = FileManagerWindow.__new__(FileManagerWindow)
    told = []
    window._tell_header_about_transfers = lambda: told.append(True)
    window.is_transfers_panel_open = lambda: False
    rows = [types.SimpleNamespace(last_state="running")]
    indicator = types.SimpleNamespace(shown_rows=lambda: rows)
    for _tick in range(5):
        window._on_transfers_changed(indicator)
    assert len(told) == 1
    rows[0].last_state = "done"
    window._on_transfers_changed(indicator)
    window._on_transfers_changed(indicator)
    assert len(told) == 2
