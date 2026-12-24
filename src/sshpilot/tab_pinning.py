"""Keep pinned tabs first while retaining ordinary AdwTabPage close semantics."""

from gi.repository import GLib

from . import icon_utils


def is_tab_pinned(page):
    return getattr(page, '_sshpilot_pinned', False) is True


def set_tab_pinned(view, page, pinned, *, position=None):
    """Move to the group boundary, or retain a replaced split tab's position."""
    if is_tab_pinned(page) == pinned:
        return
    pages = list(view.get_pages())
    if page not in pages:
        return
    boundary = sum(is_tab_pinned(p) for p in pages if p is not page)
    # Native Adw pins hide the title and close button and skip bulk closes.
    if pinned:
        page._unpinned_icon = page.get_icon()
        page.set_icon(icon_utils.new_gicon_from_icon_name('view-pin-symbolic'))
    else:
        page.set_icon(page._unpinned_icon)
        del page._unpinned_icon
    page._sshpilot_pinned = pinned
    target = boundary if position is None else min(position, boundary)
    if view.get_page_position(page) != target:
        view.reorder_page(page, target)


def keep_tab_group(view, page, position):
    """Clamp drags, keyboard moves and transferred pages to their own group."""
    if position > 0 and is_tab_pinned(page):
        if not is_tab_pinned(view.get_nth_page(position - 1)):
            GLib.idle_add(_regroup, view)
    elif not is_tab_pinned(page) and position + 1 < view.get_n_pages():
        if is_tab_pinned(view.get_nth_page(position + 1)):
            GLib.idle_add(_regroup, view)


def _regroup(view):
    # Wait for AdwTabBar to finish processing the original reorder signal.
    pins = [page for page in view.get_pages() if is_tab_pinned(page)]
    for index, page in enumerate(pins):
        if view.get_page_position(page) != index:
            view.reorder_page(page, index)
    return False
