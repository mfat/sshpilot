"""The Start tab leaves before the tab bar is revealed.

Revealing the bar first showed the Start tab playing its close animation
beside the new tab for a moment whenever the first tab opened.
"""

from types import SimpleNamespace


def test_start_tab_is_removed_before_the_tab_bar_is_shown():
    from sshpilot.window_tabs import WindowTabsMixin

    calls = []
    window = SimpleNamespace(
        _is_start_tab_page=lambda _page: False,
        _remove_start_tab=lambda: calls.append("remove_start"),
        _end_opening_tabs=lambda: None,
        _open_held_pins_after=lambda _page: None,
        _update_tab_button_visibility=lambda: calls.append("show_tab_bar"),
        _update_command_snippets_button_visibility=lambda: None,
        _update_layout_toggle_state=lambda: None,
        _sidebar_on_terminal_open=lambda: "none",
    )
    page = SimpleNamespace(get_child=lambda: object())

    WindowTabsMixin.on_tab_attached(window, None, page, 0)

    assert calls.index("remove_start") < calls.index("show_tab_bar")


def test_start_page_attaching_does_not_remove_itself():
    from sshpilot.welcome_page import WelcomePage
    from sshpilot.window_tabs import WindowTabsMixin

    calls = []
    window = SimpleNamespace(
        _is_start_tab_page=lambda _page: True,
        _remove_start_tab=lambda: calls.append("remove_start"),
        _update_tab_button_visibility=lambda: calls.append("show_tab_bar"),
        _update_command_snippets_button_visibility=lambda: None,
        _update_layout_toggle_state=lambda: None,
        _sidebar_on_terminal_open=lambda: "none",
    )
    page = SimpleNamespace(get_child=lambda: WelcomePage.__new__(WelcomePage))

    WindowTabsMixin.on_tab_attached(window, None, page, 0)

    assert calls == ["show_tab_bar"]


def test_start_tab_detach_during_removal_leaves_the_tab_bar_alone():
    from sshpilot.window_tabs import WindowTabsMixin

    calls = []
    window = SimpleNamespace(
        _is_start_tab_page=lambda _page: True,
        _closing_start_tab=True,
        _update_tab_button_visibility=lambda: calls.append("show_tab_bar"),
    )

    WindowTabsMixin.on_tab_detached(window, None, object(), 0)

    assert calls == []
