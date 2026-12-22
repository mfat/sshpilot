"""Closing a dialog that may already be closed."""

from __future__ import annotations


def close_if_open(dialog) -> None:
    """Close an ``Adw.Dialog`` unless it is gone already.

    A dialog's own button closes it before its handler runs, and the user can
    close one while its work is still going on. libadwaita reports closing it
    again as an error.
    """
    if dialog.get_root() is not None:
        dialog.close()
