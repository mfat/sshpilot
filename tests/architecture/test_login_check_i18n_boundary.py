"""A login check that was not tried: the daemon sends codes, the frontend words them."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src" / "sshpilot"


def test_the_dialog_shows_no_sentence_of_the_daemon():
    text = (SOURCE / "connection_dialog_login_check.py").read_text(encoding="utf-8")
    assert "detail=failure.message" not in text
    assert "detail=error.message" not in text


def test_the_presenter_words_the_codes_and_is_extracted():
    from sshpilot.api.models.broadcast import HostCommandFailureCode
    from sshpilot.gtk.login_check_messages import test_result_text as result_text
    from sshpilot.ssh_login_check import LoginOutcome, LoginResult

    potfiles = (ROOT / "po" / "POTFILES").read_text(encoding="utf-8").splitlines()
    assert "src/sshpilot/gtk/login_check_messages.py" in potfiles
    generic = result_text(LoginResult(LoginOutcome.FAILED))
    for code in (HostCommandFailureCode.PRE_CONNECT_FAILED, HostCommandFailureCode.LAUNCH_FAILED):
        assert result_text(LoginResult(LoginOutcome.FAILED, code=code.value)) != generic
