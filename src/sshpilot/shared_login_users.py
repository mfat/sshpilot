"""What in this window keeps using a host's shared connection.

The daemon sees every ``ssh`` that is connected (``get_shared_login``). The
Dashboard, the status bar and the Docker Console ask the host something every
few seconds and are not connected in between; that they are open, only the
window knows.
"""

from __future__ import annotations

from typing import FrozenSet

DASHBOARD = "dashboard"
STATUS_BAR = "status_bar"
DOCKER_CONSOLE = "docker_console"


def features_using_login(window, connection, login) -> FrozenSet[str]:
    """Which of them are using *login*, *connection*'s ``SharedLogin``."""

    if not login.open or not login.background:
        return frozenset()

    from .host_status_monitor import sampled_by

    found = set(sampled_by(window, connection))
    nickname = getattr(connection, "nickname", None)
    tabs = getattr(window, "tab_view", None)
    for index in range(tabs.get_n_pages() if tabs is not None else 0):
        for page in _docker_pages(tabs.get_nth_page(index).get_child()):
            # Its timer and its event stream stop while it is not on screen.
            if page.get_mapped() and page._current_nickname() == nickname:
                found.add(DOCKER_CONSOLE)
    return frozenset(found)


def _docker_pages(widget):
    try:
        from .plugins.builtin.docker_manager.page import DockerConsolePage
    except ImportError:
        return
    waiting = [widget]
    while waiting:
        current = waiting.pop()
        if current is None:
            continue
        if isinstance(current, DockerConsolePage):
            yield current
            continue
        waiting.append(current.get_next_sibling() if current is not widget else None)
        waiting.append(current.get_first_child())
