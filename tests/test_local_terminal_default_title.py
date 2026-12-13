"""Local terminal tabs use a neutral default title."""

from types import SimpleNamespace


def test_local_terminal_uses_terminal_as_default_title(monkeypatch):
    from sshpilot import terminal_manager as module

    class Page:
        def set_title(self, title):
            self.title = title

        def set_icon(self, _icon):
            pass

    class TabView:
        def __init__(self):
            self.page = Page()

        def append(self, _child):
            return self.page

        def set_selected_page(self, _page):
            pass

    class Terminal:
        def __init__(self, connection, *_args):
            self.connection = connection

        def setup_local_shell(self):
            pass

        def show(self):
            pass

        def show_terminal(self):
            pass

    tab_view = TabView()
    window = SimpleNamespace(
        tab_view=tab_view,
        config=object(),
        connection_manager=object(),
        connection_to_terminals={},
        terminal_to_connection={},
        active_terminals={},
        show_tab_view=lambda: None,
    )
    monkeypatch.setattr(module, 'TerminalWidget', Terminal)
    monkeypatch.setattr(module.GLib, 'idle_add', lambda *_args: 0)
    monkeypatch.setattr(
        'sshpilot.icon_utils.new_gicon_from_icon_name', lambda _name: object()
    )

    assert module.TerminalManager(window).show_local_terminal() is True
    assert tab_view.page.title == 'Terminal'
    terminal = next(iter(window.terminal_to_connection))
    assert terminal.connection.nickname == 'Terminal'


def test_local_terminal_never_types_control_characters_on_windows(monkeypatch):
    """Windows still types the command, so a control character (which the
    tty acts on before the shell sees any quoting) is refused."""
    from sshpilot import terminal_manager as module

    created = []
    monkeypatch.setattr(module, 'is_windows', lambda: True)
    monkeypatch.setattr(module, 'TerminalWidget', lambda *args: created.append(args))
    window = SimpleNamespace(config=object(), connection_manager=object())

    assert module.TerminalManager(window).show_local_terminal(
        command="docker logs 'a\x15id>pwned #'",
    ) is False
    assert created == []


def test_local_command_runs_as_the_program_not_typed(monkeypatch):
    """Elsewhere the command is the tab's program (sh -lc): nothing is typed,
    so the line is not echoed before the prompt and no shell is left behind.
    Control characters are inert inside an argument, so it passes verbatim."""
    from sshpilot import terminal_manager as module

    class Page:
        def set_title(self, title):
            self.title = title

        def set_icon(self, _icon):
            pass

    class TabView:
        def __init__(self):
            self.page = Page()

        def append(self, _child):
            return self.page

        def set_selected_page(self, _page):
            pass

    terminals = []

    class Terminal:
        def __init__(self, connection, *_args):
            self.connection = connection
            self.command = None
            self.typed = []
            terminals.append(self)

        def set_local_command(self, command):
            self.command = command

        def feed_child_data(self, data):
            self.typed.append(data)

        def connect(self, *_args):
            raise AssertionError("nothing may wait to type into the tab")

        def setup_local_shell(self):
            pass

        def show(self):
            pass

        def show_terminal(self):
            pass

    window = SimpleNamespace(
        tab_view=TabView(), config=object(), connection_manager=object(),
        connection_to_terminals={}, terminal_to_connection={},
        active_terminals={}, show_tab_view=lambda: None,
    )
    monkeypatch.setattr(module, 'is_windows', lambda: False)
    monkeypatch.setattr(module, 'TerminalWidget', Terminal)
    monkeypatch.setattr(module.GLib, 'idle_add', lambda *_args: 0)
    monkeypatch.setattr(
        'sshpilot.icon_utils.new_gicon_from_icon_name', lambda _name: object()
    )

    command = "docker exec -it 'a\x15id' sh"
    assert module.TerminalManager(window).show_local_terminal(
        title="sh: x", command=command) is True
    assert terminals[0].command == command
    assert terminals[0].typed == []


def test_broadcast_discovery_uses_local_terminal_predicate():
    from sshpilot.terminal_manager import TerminalManager

    terminal = SimpleNamespace(
        backend=object(),
        connection=SimpleNamespace(nickname='Custom title', hostname='localhost'),
        _is_local_terminal=lambda: True,
    )

    assert TerminalManager._is_broadcastable_ssh_terminal(None, terminal) is False
