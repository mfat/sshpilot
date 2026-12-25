import json
import sys
import types


def _ensure_cairo_stub():
    if 'cairo' not in sys.modules:
        sys.modules['cairo'] = types.SimpleNamespace()


# ── SessionManager persistence ─────────────────────────────────────────────────

def test_session_manager_round_trip(tmp_path, monkeypatch):
    from sshpilot import session_manager as sm

    monkeypatch.setattr(sm, 'get_config_dir', lambda: str(tmp_path))

    manager = sm.SessionManager()
    assert manager.list_session_names() == []

    data = {'tabs': [{'type': 'ssh', 'nickname': 'srv', 'custom_title': None}]}
    manager.save_session('Work', data)
    manager.save_session('Admin', {'tabs': []})

    # Case-insensitive sort
    assert manager.list_session_names() == ['Admin', 'Work']
    assert manager.has_session('Work')
    assert manager.get_session('Work') == data

    # Reload from disk via a fresh instance
    reloaded = sm.SessionManager()
    assert reloaded.get_session('Work') == data
    assert reloaded.list_session_names() == ['Admin', 'Work']

    assert reloaded.delete_session('Admin') is True
    assert reloaded.delete_session('Missing') is False
    assert reloaded.list_session_names() == ['Work']


def test_session_manager_previous_round_trip(tmp_path, monkeypatch):
    from sshpilot import session_manager as sm

    monkeypatch.setattr(sm, 'get_config_dir', lambda: str(tmp_path))

    manager = sm.SessionManager()
    assert manager.get_previous() is None

    prev = {'tabs': [{'type': 'local'}]}
    manager.save_previous(prev)

    reloaded = sm.SessionManager()
    assert reloaded.get_previous() == prev


def test_session_manager_empty_name_rejected(tmp_path, monkeypatch):
    from sshpilot import session_manager as sm

    monkeypatch.setattr(sm, 'get_config_dir', lambda: str(tmp_path))
    manager = sm.SessionManager()

    try:
        manager.save_session('   ', {'tabs': []})
    except ValueError:
        pass
    else:
        raise AssertionError("Expected ValueError for empty session name")


def test_session_manager_rename(tmp_path, monkeypatch):
    from sshpilot import session_manager as sm

    monkeypatch.setattr(sm, 'get_config_dir', lambda: str(tmp_path))
    manager = sm.SessionManager()

    data = {'tabs': [{'type': 'local'}]}
    manager.save_session('Old', data)
    manager.set_pinned('Old', True)

    manager.rename_session('Old', 'New')
    assert not manager.has_session('Old')
    assert manager.has_session('New')
    # Payload and pinned state preserved
    assert manager.get_session('New').get('tabs') == data['tabs']
    assert manager.is_pinned('New')

    # Renaming to an existing name is rejected
    manager.save_session('Other', {'tabs': []})
    try:
        manager.rename_session('New', 'Other')
    except ValueError:
        pass
    else:
        raise AssertionError("Expected ValueError when renaming to existing name")


def test_session_manager_pin_round_trip(tmp_path, monkeypatch):
    from sshpilot import session_manager as sm

    monkeypatch.setattr(sm, 'get_config_dir', lambda: str(tmp_path))
    manager = sm.SessionManager()

    manager.save_session('A', {'tabs': []})
    manager.save_session('B', {'tabs': []})
    assert manager.get_pinned_session_names() == []

    manager.set_pinned('A', True)
    assert manager.is_pinned('A')
    assert manager.get_pinned_session_names() == ['A']

    # Re-saving over a pinned session preserves the pin
    manager.save_session('A', {'tabs': [{'type': 'local'}]})
    assert manager.is_pinned('A')

    # Reload from disk keeps pinned state
    reloaded = sm.SessionManager()
    assert reloaded.get_pinned_session_names() == ['A']

    reloaded.set_pinned('A', False)
    assert reloaded.get_pinned_session_names() == []


# ── capture_session ─────────────────────────────────────────────────────────────

def _make_page(child, custom_title=None):
    page = types.SimpleNamespace(get_child=lambda: child)
    page.custom_tab_title = custom_title
    return page


def test_capture_session_schema(monkeypatch):
    _ensure_cairo_stub()
    from sshpilot import window as window_module
    from sshpilot import window_session as window_session_module
    # capture_session lives on WindowSessionMixin and uses that module's
    # TerminalWidget in an isinstance() check. In full-suite order a sibling
    # may have imported window_session (binding TerminalWidget) before
    # sshpilot.terminal was re-imported as a fresh module, so a separate
    # ``from sshpilot.terminal import TerminalWidget`` would yield a different
    # class and the regular/local tabs would be silently dropped. Use the
    # exact class the mixin checks against.
    TerminalWidget = window_session_module.TerminalWidget
    from sshpilot.split_view import SplitViewTab

    win = window_module.MainWindow.__new__(window_module.MainWindow)

    # SSH terminal
    ssh_term = TerminalWidget.__new__(TerminalWidget)
    ssh_term._is_local_terminal = lambda: False
    ssh_conn = types.SimpleNamespace(nickname='server1')

    # Local terminal
    local_term = TerminalWidget.__new__(TerminalWidget)
    local_term._is_local_terminal = lambda: True
    local_conn = types.SimpleNamespace(nickname='Local Terminal')

    # Split view with one connection per pane
    split = SplitViewTab.__new__(SplitViewTab)
    split.get_layout_mode = lambda: SplitViewTab.HORIZONTAL
    pane_term = TerminalWidget.__new__(TerminalWidget)
    pane_conn = types.SimpleNamespace(nickname='server2')
    pane = types.SimpleNamespace(get_terminals=lambda: [pane_term])
    empty_pane = types.SimpleNamespace(get_terminals=list)
    split._panes = [pane, empty_pane]

    win.terminal_to_connection = {
        ssh_term: ssh_conn,
        local_term: local_conn,
        pane_term: pane_conn,
    }

    pages = [
        _make_page(ssh_term, custom_title='prod'),
        _make_page(local_term),
        _make_page(split),
    ]
    pages[0]._sshpilot_pinned = True
    win.tab_view = types.SimpleNamespace(
        get_n_pages=lambda: len(pages),
        get_nth_page=lambda i: pages[i],
    )

    session = win.capture_session()

    assert session == {
        'tabs': [
            {
                'type': 'ssh',
                'nickname': 'server1',
                'connection_id': 'server1',
                'custom_title': 'prod',
                'pinned': True,
            },
            {'type': 'local'},
            {
                'type': 'split',
                'layout': 'horizontal',
                'custom_title': None,
                'panes': [[{'nickname': 'server2', 'connection_id': 'server2'}]],
            },
        ]
    }


# ── restore_session dispatch ─────────────────────────────────────────────────────

def test_restore_session_dispatch_and_replace(monkeypatch):
    _ensure_cairo_stub()
    from sshpilot import window as window_module

    win = window_module.MainWindow.__new__(window_module.MainWindow)

    calls = {'closed': 0, 'ssh': [], 'local': 0, 'split': []}

    win._close_all_tabs = lambda: calls.__setitem__('closed', calls['closed'] + 1)
    win._restore_split_tab = lambda entry: calls['split'].append(entry)

    connections = {
        'server1': types.SimpleNamespace(nickname='server1'),
    }
    win.connection_manager = types.SimpleNamespace(
        find_connection_by_nickname=lambda nick: connections.get(nick)
    )
    win.terminal_manager = types.SimpleNamespace(
        connect_to_host=lambda conn, force_new=False, on_page=None: calls['ssh'].append((conn.nickname, force_new)),
        show_local_terminal=lambda: calls.__setitem__('local', calls['local'] + 1),
    )
    # No selected page so the custom-title branch is skipped safely
    win.tab_view = types.SimpleNamespace(get_selected_page=lambda: None)

    data = {
        'tabs': [
            {'type': 'ssh', 'nickname': 'server1', 'custom_title': 'x'},
            {'type': 'ssh', 'nickname': 'missing'},
            {'type': 'local'},
            {'type': 'split', 'layout': 'vertical', 'panes': [[{'nickname': 'server1'}]]},
        ]
    }

    win.restore_session(data, replace=True)

    assert calls['closed'] == 1
    assert calls['ssh'] == [('server1', True)]  # missing connection skipped
    assert calls['local'] == 1
    assert calls['split'] == [data['tabs'][3]]


def test_restore_session_no_replace_skips_close():
    _ensure_cairo_stub()
    from sshpilot import window as window_module

    win = window_module.MainWindow.__new__(window_module.MainWindow)
    calls = {'closed': 0}
    win._close_all_tabs = lambda: calls.__setitem__('closed', calls['closed'] + 1)
    win.connection_manager = types.SimpleNamespace(find_connection_by_nickname=lambda nick: None)
    win.terminal_manager = types.SimpleNamespace()

    win.restore_session({'tabs': []}, replace=False)
    assert calls['closed'] == 0


def test_capture_session_other_tab_kinds():
    """Local split panes, RDP (docked or detached), file manager, dashboard
    and plugin tabs are saved; web tabs are not (their tunnel ends with the
    app)."""
    _ensure_cairo_stub()
    from sshpilot import window as window_module
    from sshpilot import window_session as window_session_module
    from sshpilot.host_info_tab import HostInfoTab
    from sshpilot.rdp_tab import RdpTab
    from sshpilot.split_view import SplitViewTab

    TerminalWidget = window_session_module.TerminalWidget
    win = window_module.MainWindow.__new__(window_module.MainWindow)

    split = SplitViewTab.__new__(SplitViewTab)
    split.get_layout_mode = lambda: SplitViewTab.VERTICAL
    local_pane_term = TerminalWidget.__new__(TerminalWidget)
    local_pane_term._is_local_terminal = lambda: True
    ssh_pane_term = TerminalWidget.__new__(TerminalWidget)
    ssh_pane_term._is_local_terminal = lambda: False
    split._panes = [
        types.SimpleNamespace(get_terminals=lambda: [local_pane_term]),
        types.SimpleNamespace(get_terminals=lambda: [ssh_pane_term]),
    ]
    win.terminal_to_connection = {
        # A local pane's stand-in connection is named after its title.
        local_pane_term: types.SimpleNamespace(nickname='Terminal'),
        ssh_pane_term: types.SimpleNamespace(nickname='server2'),
    }

    rdp = RdpTab.__new__(RdpTab)
    rdp.connection = types.SimpleNamespace(nickname='desk')
    detached_rdp = RdpTab.__new__(RdpTab)
    detached_rdp.connection = types.SimpleNamespace(nickname='desk2')
    detached_page = _make_page(detached_rdp, custom_title='other office')
    win._rdp_windows = [types.SimpleNamespace(
        tab=detached_rdp,
        tab_view=types.SimpleNamespace(get_page=lambda tab: detached_page),
    )]

    files = types.SimpleNamespace(_sshpilot_session_entry={
        'type': 'files', 'nickname': 'server1', 'connection_id': 'server1'})
    machine_info = types.SimpleNamespace(_sshpilot_machine_info=types.SimpleNamespace(
        connection=types.SimpleNamespace(nickname='server3')))
    host_info = HostInfoTab.__new__(HostInfoTab)
    host_info._connection = types.SimpleNamespace(nickname='server4')
    web = types.SimpleNamespace()
    plugin_child = types.SimpleNamespace()

    pages = [
        _make_page(split),
        _make_page(rdp, custom_title='office'),
        _make_page(files),
        _make_page(machine_info),
        _make_page(host_info),
        _make_page(web),
        _make_page(plugin_child),
    ]
    plugin_page = pages[-1]
    win.plugin_host = types.SimpleNamespace(ui=types.SimpleNamespace(
        session_entry_for_page=lambda page: (
            {'page_id': 'p:x', 'action': 'p:open', 'nickname': 'server1'}
            if page is plugin_page else None
        )))
    win.tab_view = types.SimpleNamespace(
        get_n_pages=lambda: len(pages),
        get_nth_page=lambda i: pages[i],
    )

    assert win.capture_session() == {'tabs': [
        {'type': 'split', 'layout': 'vertical', 'custom_title': None,
         'panes': [[{'type': 'local'}],
                   [{'nickname': 'server2', 'connection_id': 'server2'}]]},
        {'type': 'ssh', 'nickname': 'desk', 'connection_id': 'desk',
         'custom_title': 'office'},
        {'type': 'files', 'nickname': 'server1', 'connection_id': 'server1'},
        {'type': 'dashboard', 'nickname': 'server3', 'connection_id': 'server3'},
        {'type': 'dashboard', 'nickname': 'server4', 'connection_id': 'server4'},
        {'type': 'plugin-page', 'page_id': 'p:x', 'action': 'p:open',
         'nickname': 'server1'},
        {'type': 'ssh', 'nickname': 'desk2', 'connection_id': 'desk2',
         'custom_title': 'other office'},
    ]}


def test_restore_session_other_tab_kinds():
    _ensure_cairo_stub()
    from sshpilot import window as window_module

    win = window_module.MainWindow.__new__(window_module.MainWindow)
    calls = []
    win._close_all_tabs = lambda: None
    server1 = types.SimpleNamespace(nickname='server1')
    win.connection_manager = types.SimpleNamespace(
        find_connection_by_nickname=lambda nick: server1 if nick == 'server1' else None)
    win._open_builtin_file_manager = lambda conn, on_page=None: calls.append(('files', conn.nickname))
    win._open_file_manager_with_picker = lambda: calls.append(('files-picker',))
    win._open_dashboard_for_connection = lambda conn: calls.append(('dashboard', conn.nickname))
    win.plugin_host = types.SimpleNamespace(ui=types.SimpleNamespace(
        restore_page=lambda entry: calls.append(('plugin', entry['page_id'])) or True))

    win.restore_session({'tabs': [
        {'type': 'files', 'nickname': 'server1', 'connection_id': 'server1'},
        {'type': 'files'},
        {'type': 'files', 'nickname': 'gone', 'connection_id': 'gone'},
        {'type': 'dashboard', 'nickname': 'server1', 'connection_id': 'server1'},
        {'type': 'dashboard', 'nickname': 'gone', 'connection_id': 'gone'},
        {'type': 'plugin-page', 'page_id': 'p:x'},
        {'type': 'from-a-newer-version'},
    ]})

    assert calls == [
        ('files', 'server1'),
        ('files-picker',),  # a manager still choosing its host
        ('dashboard', 'server1'),
        ('plugin', 'p:x'),
    ]


def test_restore_split_tab_reopens_local_panes(monkeypatch):
    _ensure_cairo_stub()
    from sshpilot import split_view
    from sshpilot import window as window_module

    class FakePane:
        def __init__(self):
            self.added = []

        def add_local_terminal(self):
            self.added.append('local')

        def add_connection(self, conn):
            self.added.append(conn.nickname)

    class FakeSplit:
        HORIZONTAL, VERTICAL = 'horizontal', 'vertical'

        def __init__(self, _window):
            self._panes = [FakePane(), FakePane()]

        def add_pane(self, reveal=True):
            self._panes.append(FakePane())
            return self._panes[-1]

        def set_layout_mode(self, _mode):
            pass

    monkeypatch.setattr(split_view, 'SplitViewTab', FakeSplit)
    win = window_module.MainWindow.__new__(window_module.MainWindow)
    page = types.SimpleNamespace(set_title=lambda _t: None, set_icon=lambda _i: None)
    added = []
    win.tab_view = types.SimpleNamespace(
        append=lambda svt: added.append(svt) or page,
        set_selected_page=lambda _p: None,
    )
    win.show_tab_view = lambda: None
    server1 = types.SimpleNamespace(nickname='server1')
    win.connection_manager = types.SimpleNamespace(
        find_connection_by_nickname=lambda nick: server1 if nick == 'server1' else None)

    win._restore_split_tab({'type': 'split', 'panes': [
        [{'type': 'local'}],
        # Older versions saved a local pane as a connection named "Terminal".
        [{'nickname': 'Terminal', 'connection_id': 'Terminal'}],
        [{'nickname': 'server1', 'connection_id': 'server1'}],
    ]})

    assert [p.added for p in added[0]._panes] == [['local'], ['local'], ['server1']]


class _FakePage:
    def __init__(self, child, title):
        self._child = child
        self.title = title
        self.custom_tab_title = None
        self.icon = 'original'

    def get_icon(self):
        return self.icon

    def set_icon(self, icon):
        self.icon = icon

    def get_child(self):
        return self._child


class _FakeTabView:
    def __init__(self):
        self.pages = []
        self.handlers = {}
        self.selected = None
        self.selection_handlers = {}

    def get_selected_page(self):
        return self.selected

    def set_selected_page(self, page):
        if page is self.selected:
            return
        self.selected = page
        for callback in list(self.selection_handlers.values()):
            callback(self)

    def append(self, page):
        self.pages.append(page)
        for callback in list(self.handlers.values()):
            callback(self, page, len(self.pages) - 1)

    def get_n_pages(self):
        return len(self.pages)

    def get_pages(self):
        return list(self.pages)

    def get_nth_page(self, index):
        return self.pages[index]

    def get_page_position(self, page):
        return self.pages.index(page)

    def reorder_page(self, page, position):
        self.pages.remove(page)
        self.pages.insert(position, page)

    def connect(self, signal, callback):
        handler = object()
        handlers = {'page-attached': self.handlers,
                    'notify::selected-page': self.selection_handlers}[signal]
        handlers[handler] = callback
        return handler

    def disconnect(self, handler):
        for handlers in (self.handlers, self.selection_handlers):
            handlers.pop(handler, None)


def test_pin_menu_and_close_actions(monkeypatch):
    _ensure_cairo_stub()
    from sshpilot import window, tab_pinning
    monkeypatch.setattr(tab_pinning.icon_utils, 'new_gicon_from_icon_name', str)
    win = window.MainWindow.__new__(window.MainWindow)
    view = win.tab_view = _FakeTabView()
    a, b, c = view.pages = [_FakePage(object(), name) for name in 'abc']
    actions = {}
    win.lookup_action = lambda name: types.SimpleNamespace(
        set_enabled=lambda value: actions.update({name: value}))
    win._enabled_tab_actions = lambda child: {'tabmenu-close'}
    win._start_tab_page = None

    def activate(page, name):
        win._on_tab_setup_menu(view, page)
        assert actions[name] and actions['tabmenu-close']
        win._on_tabmenu_pin(types.SimpleNamespace(get_name=lambda: name))

    activate(c, 'tabmenu-pin')
    activate(b, 'tabmenu-pin')
    assert view.pages == [c, b, a]
    assert c.icon == 'view-pin-symbolic'
    assert win._bulk_close_target_pages(a, False) == [c, b]
    assert win._bulk_close_target_pages(c, True) == [b, a]
    view.close_page = lambda page: actions.update(closed=page)
    win._on_tabmenu_close(None)
    assert actions['closed'] is b
    activate(c, 'tabmenu-unpin')
    assert not actions['tabmenu-pin']
    assert view.pages == [b, c, a]
    assert c.icon == 'original'
    win._start_tab_page = a
    win._on_tab_setup_menu(view, a)
    assert not actions['tabmenu-pin'] and not actions['tabmenu-unpin']


def test_add_session_with_late_pins_and_drag_across_groups(monkeypatch):
    _ensure_cairo_stub()
    from sshpilot import window, tab_pinning
    monkeypatch.setattr(tab_pinning.icon_utils, 'new_gicon_from_icon_name', str)
    monkeypatch.setattr(tab_pinning.GLib, 'idle_add', lambda fn, *args: fn(*args))
    win = window.MainWindow.__new__(window.MainWindow)
    view = win.tab_view = _FakeTabView()
    existing, regular = view.pages = [_FakePage(object(), t) for t in ('pin', 'old')]
    tab_pinning.set_tab_pinned(view, existing, True)
    pending = []
    win.connection_manager = types.SimpleNamespace(find_connection_by_nickname=str)
    win.terminal_manager = types.SimpleNamespace(
        connect_to_host=lambda conn, force_new, on_page: pending.append(on_page),
        show_local_terminal=lambda: view.append(_FakePage(object(), 'local')))
    ssh = {'type': 'ssh', 'connection_id': 'server', 'pinned': True}
    win.restore_session({'tabs': [ssh, ssh, {'type': 'local'}]}, replace=False)
    for i in (1, 0):
        page = _FakePage(object(), str(i))
        view.append(page)
        pending[i](page)
    expected = ['pin', '0', '1', 'old', 'local']
    assert [p.title for p in view.pages] == expected
    assert [tab_pinning.is_tab_pinned(p) for p in view.pages] == [True] * 3 + [False] * 2
    view.reorder_page(regular, 0)
    tab_pinning.keep_tab_group(view, regular, 0)
    assert [p.title for p in view.pages] == expected
    last_pin = view.pages[2]
    view.reorder_page(last_pin, 4)
    tab_pinning.keep_tab_group(view, last_pin, 4)
    assert [p.title for p in view.pages] == expected


def test_restore_puts_late_tabs_in_saved_order_with_titles():
    """Connection tabs open after the vault check, behind tabs that open at
    once; each goes back to its saved place with its saved title. A tab the
    user opens for the same host meanwhile is not mistaken for it."""
    _ensure_cairo_stub()
    from sshpilot import window as window_module

    win = window_module.MainWindow.__new__(window_module.MainWindow)
    win.tab_view = _FakeTabView()
    win._close_all_tabs = lambda: None
    win._apply_tab_title = lambda page, title: setattr(page, 'title', title)
    conns = {n: types.SimpleNamespace(nickname=n) for n in ('a', 'b')}
    win.connection_manager = types.SimpleNamespace(
        find_connection_by_nickname=conns.get)
    pending = {}

    def open_page(title):
        page = _FakePage(object(), title)
        win.tab_view.append(page)
        return page

    win.terminal_manager = types.SimpleNamespace(
        connect_to_host=lambda conn, force_new, on_page: pending.__setitem__(
            conn.nickname, on_page),
        show_local_terminal=lambda: open_page('Terminal'),
    )

    win.restore_session({'tabs': [
        {'type': 'ssh', 'nickname': 'a', 'connection_id': 'a', 'custom_title': None},
        {'type': 'local'},
        {'type': 'ssh', 'nickname': 'b', 'connection_id': 'b', 'custom_title': 'prod'},
    ]})
    assert sorted(pending) == ['a', 'b']

    # The user opens host b themselves before the restored tabs arrive.
    open_page('my b')
    # The vault check finishes for b before a.
    for nickname in ('b', 'a'):
        pending[nickname](open_page(nickname))

    # Saved order a, Terminal, prod across the places restored tabs hold;
    # the user's own tab keeps its place and its title.
    assert [p.title for p in win.tab_view.pages] == ['a', 'my b', 'Terminal', 'prod']


def _window_with_late_tabs():
    _ensure_cairo_stub()
    from sshpilot import window as window_module

    win = window_module.MainWindow.__new__(window_module.MainWindow)
    win.client = object()
    win._start_tab_page = None
    view = win.tab_view = _FakeTabView()
    pending = {}

    def open_page(title):
        page = _FakePage(object(), title)
        view.append(page)
        view.set_selected_page(page)
        return page

    win.connection_manager = types.SimpleNamespace(
        find_connection_by_nickname=lambda name: None if name == 'gone' else name)
    win.terminal_manager = types.SimpleNamespace(
        connect_to_host=lambda conn, force_new, on_page: pending.__setitem__(conn, on_page))
    win._close_all_tabs = lambda: None
    return win, open_page, pending


def _pin(name):
    return {'type': 'ssh', 'nickname': name, 'connection_id': name, 'pinned': True}


def test_startup_pins_leave_the_tab_in_use_in_front(monkeypatch):
    from sshpilot import tab_pinning
    monkeypatch.setattr(tab_pinning.icon_utils, 'new_gicon_from_icon_name', str)
    win, open_page, pending = _window_with_late_tabs()
    view = win.tab_view
    shell = open_page('shell')
    win.restore_session({'tabs': [_pin('a'), _pin('b')]}, replace=False, startup=True)
    pending['b'](open_page('b'))
    assert view.get_selected_page() is shell
    mine = open_page('mine')  # the user moves on before the last one arrives
    pending['a'](open_page('a'))
    assert view.get_selected_page() is mine
    assert not view.selection_handlers
    assert [p.title for p in view.pages] == ['a', 'b', 'shell', 'mine']


def _window_with_reused_pages(monkeypatch):
    """Dashboards and plugin pages: opening one again shows the open tab."""
    from sshpilot import tab_pinning
    monkeypatch.setattr(tab_pinning.icon_utils, 'new_gicon_from_icon_name', str)
    win, open_page, _pending = _window_with_late_tabs()
    entries = {}

    def show(title, entry):
        for page in win.tab_view.pages:
            if page.title == title:
                win.tab_view.set_selected_page(page)
                return True
        entries[title] = entry
        open_page(title)
        return True

    win._capture_page = lambda page: entries.get(page.title)
    win._open_dashboard_for_connection = lambda conn: show(
        f'dash {conn}', {'type': 'dashboard', 'nickname': conn, 'connection_id': conn})
    win.plugin_host = types.SimpleNamespace(ui=types.SimpleNamespace(
        restore_page=lambda entry: entry['page_id'] != 'p:gone' and show(
            entry['page_id'], {'type': 'plugin-page', **entry})))
    return win, open_page


def test_a_pinned_page_that_is_already_open_gets_its_pin(monkeypatch):
    from sshpilot.tab_pinning import is_tab_pinned
    win, open_page = _window_with_reused_pages(monkeypatch)
    win._open_dashboard_for_connection('web')
    win.plugin_host.ui.restore_page({'page_id': 'p:docker'})  # from Tools: no action
    shell = open_page('shell')
    win.restore_session({'tabs': [
        {'type': 'dashboard', 'nickname': 'web', 'connection_id': 'web', 'pinned': True},
        {'type': 'plugin-page', 'page_id': 'p:docker', 'action': 'p:open',
         'nickname': 'web', 'pinned': True},
        {'type': 'plugin-page', 'page_id': 'p:gone', 'pinned': True},
    ]}, replace=False, startup=True)
    assert [(p.title, is_tab_pinned(p)) for p in win.tab_view.pages] == [
        ('dash web', True), ('p:docker', True), ('shell', False)]
    assert win.tab_view.get_selected_page() is shell
    assert win._unrestored_tabs == []


def test_a_restored_page_that_is_in_use_stays_in_front(monkeypatch):
    win, open_page = _window_with_reused_pages(monkeypatch)
    win._open_dashboard_for_connection('web')
    mine = win.tab_view.get_selected_page()
    win.restore_session({'tabs': [
        {'type': 'plugin-page', 'page_id': 'p:docker', 'pinned': True},
        {'type': 'dashboard', 'nickname': 'web', 'connection_id': 'web', 'pinned': True},
    ]}, replace=False, startup=True)
    assert win.tab_view.get_selected_page() is mine


def test_first_restored_tab_is_shown_before_the_others_open(monkeypatch):
    """One that opens at once must not be seen before a slower first one."""
    from sshpilot import tab_pinning, window_session
    monkeypatch.setattr(tab_pinning.icon_utils, 'new_gicon_from_icon_name', str)
    monkeypatch.setattr(window_session.GLib, 'idle_add', lambda fn, *a: fn(*a))
    win, open_page, pending = _window_with_late_tabs()
    win.terminal_manager.show_local_terminal = lambda: open_page('local')
    view = win.tab_view
    shown = []
    view.connect('notify::selected-page', lambda v: shown.append(v.get_selected_page().title))
    tabs = [_pin('external'), _pin('a'), {'type': 'local', 'pinned': True}, _pin('b')]
    win.restore_session({'tabs': tabs}, replace=False, startup=True)
    pending['external'](None)  # opens in another app: the next one is first
    assert list(pending) == ['external', 'a'] and not view.pages
    assert [tab.entry for tab in win._unrestored_tabs] == tabs[1:]  # kept on quit
    pending['a'](open_page('a'))
    assert [p.title for p in view.pages] == ['a', 'local']
    pending['b'](open_page('b'))
    assert [p.title for p in view.pages] == ['a', 'local', 'b']
    assert view.get_selected_page().title == 'a'
    assert shown == ['a', 'local', 'a', 'b', 'a']  # each pair before a redraw


def test_a_first_tab_that_fails_does_not_hold_up_the_others(monkeypatch):
    from sshpilot import tab_pinning, window_session
    monkeypatch.setattr(tab_pinning.icon_utils, 'new_gicon_from_icon_name', str)
    monkeypatch.setattr(window_session.GLib, 'idle_add', lambda fn, *a: fn(*a))
    win, open_page, pending = _window_with_late_tabs()
    win.restore_session({'tabs': [_pin('a'), _pin('b')]}, replace=False, startup=True)
    assert list(pending) == ['a']
    win._restored_tab_failed()
    pending['b'](open_page('b'))
    assert [p.title for p in win.tab_view.pages] == ['b']
    assert [tab.entry for tab in win._unrestored_tabs] == [_pin('a')]


def test_pins_are_added_to_a_session_only_once():
    from sshpilot.session_manager import pinned_tabs, tabs_with_pins

    prod = {'type': 'ssh', 'nickname': 'prod', 'connection_id': 'id-1', 'custom_title': None}
    split = {'type': 'split', 'layout': 'vertical', 'custom_title': None,
             'panes': [[{'nickname': 'a', 'connection_id': 'a'}], [{'type': 'local'}]]}
    session = [{'type': 'local'}, {**prod, 'nickname': 'old name', 'custom_title': 'Mine'}, split]
    before = json.loads(json.dumps(session))
    pins = pinned_tabs({'tabs': [
        {**prod, 'pinned': True}, {**prod, 'pinned': True},
        {'type': 'files', 'nickname': 'prod', 'connection_id': 'id-1', 'pinned': True},
        {**split, 'pinned': True}, {'type': 'dashboard', 'nickname': 'x'},
    ]})
    assert tabs_with_pins(session, pins) == [
        pins[1], pins[2],  # a second tab of the same host, and another kind
        session[0], {**session[1], 'pinned': True}, {**split, 'pinned': True},
    ]
    assert session == before
    assert pinned_tabs(None) == [] and tabs_with_pins([], []) == []


def test_a_pin_goes_to_the_tab_with_its_title():
    from sshpilot.session_manager import tabs_with_pins

    def tab(title, **more):
        return {'type': 'ssh', 'nickname': 'prod', 'custom_title': title, **more}

    logs, deploy = tab('Logs'), tab('Deploy')
    pinned = tab('Deploy', pinned=True)
    assert tabs_with_pins([logs, deploy], [pinned]) == [logs, pinned]
    # A pin without a tab of its title does not take another pin's tab.
    assert tabs_with_pins([logs, deploy], [tab('New', pinned=True), pinned]) == [
        tab('Logs', pinned=True), pinned]
    # Renamed since: still the tab that was pinned.
    renamed = tab('Release', pinned=True)
    assert tabs_with_pins([logs, pinned], [renamed], only=True) == [logs, pinned]
    assert tabs_with_pins([tab('Logs', pinned=True), deploy], [pinned], only=True) == [
        logs, pinned]


def test_tabs_not_opened_yet_stay_in_the_saved_session(monkeypatch):
    """Quitting at the unlock prompt must not forget the pins behind it."""
    from sshpilot import tab_pinning
    monkeypatch.setattr(tab_pinning.icon_utils, 'new_gicon_from_icon_name', str)
    win, open_page, pending = _window_with_late_tabs()
    win.capture_session = lambda: {'tabs': [{'title': p.title} for p in win.tab_view.pages]}
    open_page('shell')
    win.restore_session({'tabs': [_pin(n) for n in ('a', 'gone', 'b', 'external')]},
                        replace=False, startup=True)
    pending['external'](None)  # opened outside the tab bar
    assert win.session_for_next_start()['tabs'] == [
        _pin('a'), {'title': 'shell'}, _pin('b')]
    pending['b'](open_page('b'))
    assert win.session_for_next_start()['tabs'] == [
        _pin('a'), {'title': 'b'}, {'title': 'shell'}]
    # Replacing the tabs with another session gives the waiting ones up.
    win.restore_session({'tabs': []}, replace=True)
    assert _pin('a') not in win.session_for_next_start()['tabs']


def test_closing_all_tabs_closes_detached_rdp_windows_without_asking():
    """A detached RDP window is part of the saved session; replacing the
    session must end it, or restoring opens a second connection. Like the
    tabs, it closes without the "disconnect?" question."""
    _ensure_cairo_stub()
    from sshpilot import window as window_module

    win = window_module.MainWindow.__new__(window_module.MainWindow)
    asked = []
    win._close_all_rdp_windows = lambda: asked.append(win._suppress_close_confirmation)
    win.tab_view = _FakeTabView()
    win.show_start_tab = lambda: None
    win._close_all_tabs()
    assert asked == [True]
    assert win._suppress_close_confirmation is False


# ── Saved sessions are per operation mode ─────────────────────────────────────

def test_saved_sessions_are_separate_per_operation_mode(tmp_path, monkeypatch):
    """A session names its tabs by nickname, and a nickname means a different
    server in each SSH configuration root -- so one shared store would reopen
    the wrong hosts after a mode switch."""
    from sshpilot import session_manager as sm

    monkeypatch.setattr(sm, 'get_config_dir', lambda: str(tmp_path))

    manager = sm.SessionManager()
    manager.save_session('Default Work', {'tabs': [{'type': 'ssh', 'nickname': 'web'}]})

    manager.set_isolated(True)
    assert manager.list_session_names() == []
    manager.save_session('Isolated Work', {'tabs': [{'type': 'ssh', 'nickname': 'web'}]})
    assert manager.list_session_names() == ['Isolated Work']

    manager.set_isolated(False)
    assert manager.list_session_names() == ['Default Work']

    assert (tmp_path / 'sessions.json').exists()
    assert (tmp_path / 'sessions-isolated.json').exists()


def test_session_store_path_follows_the_mode(tmp_path, monkeypatch):
    from sshpilot import session_manager as sm

    monkeypatch.setattr(sm, 'get_config_dir', lambda: str(tmp_path))

    assert sm.sessions_path_for(False).endswith('sessions.json')
    assert sm.sessions_path_for(True).endswith('sessions-isolated.json')


def test_previous_session_is_not_carried_across_a_mode_switch(tmp_path, monkeypatch):
    """The auto-captured previous session is workspace state too."""
    from sshpilot import session_manager as sm

    monkeypatch.setattr(sm, 'get_config_dir', lambda: str(tmp_path))

    manager = sm.SessionManager()
    manager.save_previous({'tabs': [{'type': 'ssh', 'nickname': 'web'}]})
    assert manager.get_previous() is not None

    manager.set_isolated(True)
    assert manager.get_previous() is None

    manager.set_isolated(False)
    assert manager.get_previous() is not None


def test_startup_without_stored_name_opens_the_first_session():
    from sshpilot import window as window_module

    restored = []
    data = {'tabs': [{'type': 'local'}]}
    win = window_module.MainWindow.__new__(window_module.MainWindow)
    win.session_manager = types.SimpleNamespace(
        list_session_names=lambda: ['Admin', 'Work'],
        get_session=lambda name: data if name == 'Admin' else None,
        get_previous=lambda: None,
    )
    win.config = types.SimpleNamespace(get_setting=lambda key, default=None: default)
    win.restore_session = lambda payload, replace, startup: restored.append(payload)
    win._restore_startup_session('saved-session')
    assert restored == [data]


def test_a_deleted_startup_session_opens_the_previous_one():
    from sshpilot import window as window_module

    previous = {'tabs': [{'type': 'ssh', 'nickname': 'prod'}, {'type': 'local', 'pinned': True}]}
    win = window_module.MainWindow.__new__(window_module.MainWindow)
    win.session_manager = types.SimpleNamespace(
        get_session=lambda name: None, get_previous=lambda: previous)
    win.config = types.SimpleNamespace(get_setting=lambda key, default=None: 'Gone')
    assert win._startup_session_tabs('saved-session') == previous['tabs']


def _start_page_window(monkeypatch, *names):
    from sshpilot import tab_pinning, window_session
    monkeypatch.setattr(tab_pinning.icon_utils, 'new_gicon_from_icon_name', str)
    monkeypatch.setattr(window_session.GLib, 'idle_add', lambda fn, *a: fn(*a))
    win, open_page, pending = _window_with_late_tabs()
    win._begin_opening_tabs = lambda: None
    win._capture_page = lambda page: (
        {'type': 'local'} if page.title == 'shell'
        else {'type': 'ssh', 'nickname': page.title, 'connection_id': page.title,
              'custom_title': None})
    win.welcome_view = types.SimpleNamespace(
        counts=[], set_pinned_tab_count=lambda n: win.welcome_view.counts.append(n))
    win.hold_pins([_pin(name) for name in names])
    return win, open_page, pending


def test_start_page_holds_the_pins_until_a_tab_opens(monkeypatch):
    win, open_page, pending = _start_page_window(monkeypatch, 'a', 'b')
    assert not pending and win.welcome_view.counts == [2]
    # Quitting from the Start page keeps them.
    assert win.session_for_next_start()['tabs'] == [_pin('a'), _pin('b')]

    shell = open_page('shell')
    win._open_held_pins_after(shell)
    assert win.welcome_view.counts[-1] == 0
    for name in 'ab':
        pending[name](open_page(name))
    assert [p.title for p in win.tab_view.pages] == ['a', 'b', 'shell']
    assert win.tab_view.get_selected_page() is shell
    # Once per start: a pin closed later stays closed.
    win.tab_view.pages.remove(win.tab_view.pages[0])
    pending.clear()
    win._open_held_pins_after(open_page('shell'))
    assert not pending


def test_a_pinned_server_the_user_opens_is_the_pinned_tab(monkeypatch):
    from sshpilot.tab_pinning import is_tab_pinned

    win, open_page, pending = _start_page_window(monkeypatch, 'a', 'b')
    mine = open_page('b')
    win._open_held_pins_after(mine)
    assert list(pending) == ['a']
    pending['a'](open_page('a'))
    assert [p.title for p in win.tab_view.pages] == ['a', 'b']
    assert is_tab_pinned(mine) and win.tab_view.get_selected_page() is mine


def test_pins_wait_for_the_users_connection(monkeypatch):
    """Two servers asking for passwords at once would be a muddle."""
    from sshpilot import window_session

    class Terminal:
        connection = types.SimpleNamespace(nickname='mine')
        is_connected = False

        def __init__(self):
            self.handlers = {}

        def connect(self, signal, callback):
            self.handlers[signal] = callback

    monkeypatch.setattr(window_session, 'TerminalWidget', Terminal)
    for ending in ('connection-established', 'connection-failed'):
        win, open_page, pending = _start_page_window(monkeypatch, 'a')
        page = open_page('mine')
        page._child = Terminal()
        win._open_held_pins_after(page)
        assert not pending
        page._child.handlers[ending](page._child)
        assert list(pending) == ['a']


def test_a_session_opened_from_the_start_page_brings_the_pins(monkeypatch):
    win, open_page, pending = _start_page_window(monkeypatch, 'a', 'b')
    win.restore_session({'tabs': [_pin('b'), _pin('c')]}, replace=True)
    assert sorted(pending) == ['a', 'b', 'c']
    assert win._held_pins == []
