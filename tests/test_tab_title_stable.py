"""A connection tab keeps its sidebar name when the remote shell sets a title.

The shell's title used to be appended to the tab label as soon as it arrived,
so the tab jumped about a second after connecting. It now goes to the tooltip.
"""

from types import SimpleNamespace


class Page:
    custom_tab_title = None

    def __init__(self):
        self.title = None
        self.tooltip = None

    def set_title(self, title):
        self.title = title

    def set_tooltip(self, tooltip):
        self.tooltip = tooltip


def _manager_and_page():
    from sshpilot import terminal_manager as module

    page = Page()
    window = SimpleNamespace(_page_for_child=lambda _terminal: page)
    return module.TerminalManager(window), page


def _terminal(display_name, nickname="web01"):
    connection = SimpleNamespace(display_name=display_name, nickname=nickname)
    return SimpleNamespace(connection=connection)


def test_shell_title_does_not_change_the_tab_label():
    manager, page = _manager_and_page()
    terminal = _terminal("Production web")

    manager.on_terminal_title_changed(terminal, "pilot@web01: ~")

    assert page.title == "Production web"
    assert page.tooltip == "web01 - pilot@web01: ~"


def test_label_falls_back_to_alias_and_tooltip_is_escaped():
    manager, page = _manager_and_page()
    terminal = _terminal("", nickname="web01")

    manager.on_terminal_title_changed(terminal, "vim <a&b>")

    assert page.title == "web01"
    assert page.tooltip == "web01 - vim &lt;a&amp;b&gt;"


def test_custom_tab_title_is_left_alone():
    manager, page = _manager_and_page()
    page.custom_tab_title = "Mine"

    manager.on_terminal_title_changed(_terminal("Production web"), "pilot@web01: ~")

    assert page.title is None and page.tooltip is None
