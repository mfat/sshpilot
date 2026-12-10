"""Agent-key pinning failures: the daemon sends codes, the frontend words them."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src" / "sshpilot"


def test_identity_service_sends_no_display_text():
    text = (SOURCE / "daemon" / "identity_service.py").read_text(encoding="utf-8")
    assert "gettext" not in text
    assert "AGENT_KEY_NOT_LOADED" in text


def test_presenter_words_every_pin_failure_and_is_extracted():
    from sshpilot.api.errors import ErrorCode, SshPilotError
    from sshpilot.gtk.identity_failure_messages import agent_key_pin_error_text

    potfiles = (ROOT / "po" / "POTFILES").read_text(encoding="utf-8").splitlines()
    assert "src/sshpilot/gtk/identity_failure_messages.py" in potfiles
    texts = {
        agent_key_pin_error_text(
            SshPilotError(ErrorCode.KEY_NOT_FOUND, "x", details={"code": code})
        )
        for code in ("agent_key_not_loaded", "agent_unavailable", "other")
    }
    assert len(texts) == 3


def test_key_chooser_shows_pin_failures_through_the_presenter():
    text = (SOURCE / "key_sources.py").read_text(encoding="utf-8")
    assert "agent_key_pin_error_text(exc)" in text
