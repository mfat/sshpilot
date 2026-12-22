"""Absolute paths of this machine, for fakes that hand one to the app.

Models such as ``KeySummary`` refuse a path that is not absolute here, and
``/home/user/key`` is not absolute on Windows. Paths on a remote server are
always POSIX: write those literally.
"""
import os


def local_path(posix: str) -> str:
    """``/a/b`` as this platform's own absolute path (``C:\\a\\b`` on Windows)."""
    return "C:" + posix.replace("/", "\\") if os.name == "nt" else posix
