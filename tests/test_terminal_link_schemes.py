"""Only web links from the terminal are opened."""

from sshpilot.terminal import web_link_or_none


def test_only_web_schemes_are_opened():
    # ANT-2026-N1MZ3CX1: an OSC 8 link reading as https could target any
    # URI handler.
    for uri in ("https://example.org/x", "http://a", "FTP://b/c"):
        assert web_link_or_none(uri) == uri
    for uri in ("vnc://h", "file:///etc/passwd", "apt:evil", "smb://x", "javascript:x", "", None):
        assert web_link_or_none(uri) is None
