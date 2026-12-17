"""A split view's tab keeps a title it was given (a group's, a plugin's lab,
or one the user typed); without one it counts its terminals."""
from __future__ import annotations

import types

from sshpilot.split_view import SplitViewTab


class _Page:
    def __init__(self, custom=None):
        self.custom_tab_title = custom
        self.title = None

    def set_title(self, title):
        self.title = title


def _split(page, terminals):
    panes = [types.SimpleNamespace(get_terminal_count=lambda n=n: n) for n in terminals]
    return types.SimpleNamespace(_tab_page=page, _panes=panes)


def test_without_a_given_title_the_tab_counts_its_terminals():
    page = _Page()
    SplitViewTab._update_tab_title(_split(page, [1, 1]))
    assert page.title == "Split View (2 terminals)"


def test_a_given_title_stays_as_terminals_are_added():
    page = _Page("testlab")
    SplitViewTab._update_tab_title(_split(page, [1, 2]))
    assert page.title == "testlab"


def test_opening_with_a_title_keeps_it(monkeypatch):
    from sshpilot.actions import WindowActions

    class _Svt:
        def __init__(self, _win):
            self.populated = None

        def populate(self, connections):
            self.populated = connections

    import sshpilot.split_view as split_view
    monkeypatch.setattr(split_view, "SplitViewTab", _Svt)
    pages = []

    class _TabPage(_Page):
        def set_icon(self, _icon):
            pass

    win = types.SimpleNamespace(
        tab_view=types.SimpleNamespace(append=lambda child: pages.append(_TabPage()) or pages[-1],
                                       set_selected_page=lambda _p: None),
        show_tab_view=lambda: None,
    )
    WindowActions._create_split_view_tab(win, ["a", "b"], "testlab")
    assert pages[0].custom_tab_title == "testlab" and pages[0].title == "testlab"
    WindowActions._create_split_view_tab(win, ["a"], None)
    assert pages[1].custom_tab_title is None


def test_clearing_a_rename_brings_the_count_back():
    from sshpilot.window_tabs import WindowTabsMixin

    page = _Page("renamed")
    child = _split(page, [1, 1])
    child._update_tab_title = lambda: SplitViewTab._update_tab_title(child)
    page.get_child = lambda: child
    WindowTabsMixin._apply_tab_title(None, page, "")
    assert page.custom_tab_title is None and page.title == "Split View (2 terminals)"


def test_an_unsaved_target_has_no_last_used_time_to_record():
    from sshpilot.terminal_manager import TerminalManager

    calls = []
    manager = types.SimpleNamespace(window=types.SimpleNamespace(
        client=types.SimpleNamespace(update_connection_metadata=lambda *a: calls.append(a)),
        welcome_view=None))
    TerminalManager.record_last_used(manager, types.SimpleNamespace(
        nickname="lab-control", transient_connection_id="adhoc-1"))
    assert calls == []
    TerminalManager.record_last_used(manager, types.SimpleNamespace(nickname="saved"))
    assert [c[0] for c in calls] == ["saved"]
