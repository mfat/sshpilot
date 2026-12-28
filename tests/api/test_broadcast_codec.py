import pytest

from sshpilot.api.models.broadcast import (
    BroadcastCommandRequest,
    BroadcastExecutionPolicy,
    LoginCheck,
)
from sshpilot.api.models.common import ConnectionId
from sshpilot.api.models.interactions import ExecutionInteractionMode
from sshpilot.api.transport.codec import (
    broadcast_command_request_from_wire,
    broadcast_command_request_to_wire,
)


def _old_style_request_wire():
    return {
        "connection_ids": ["conn-1"],
        "command": "hostname",
        "policy": {
            "failure_policy": "continue",
            "concurrency_limit": 1,
            "timeout_seconds": None,
            "capture_stdout": True,
            "capture_stderr": True,
            "output_limit_bytes": 1024,
        },
    }


def test_old_style_broadcast_policy_defaults_to_interactive():
    request = broadcast_command_request_from_wire(_old_style_request_wire())

    assert request.policy.interaction_mode is ExecutionInteractionMode.INTERACTIVE


def test_old_style_broadcast_policy_defaults_to_no_master():
    request = broadcast_command_request_from_wire(_old_style_request_wire())

    assert request.policy.require_master is False


def test_interactive_broadcast_serialization_omits_interaction_mode():
    request = BroadcastCommandRequest(
        (ConnectionId("conn-1"),),
        "hostname",
        BroadcastExecutionPolicy(
            interaction_mode=ExecutionInteractionMode.INTERACTIVE,
        ),
    )

    wire = broadcast_command_request_to_wire(request)

    assert "interaction_mode" not in wire["policy"]


def test_autofill_only_broadcast_serialization_round_trips_mode():
    request = BroadcastCommandRequest(
        (ConnectionId("conn-1"),),
        "cat .bash_history",
        BroadcastExecutionPolicy(
            interaction_mode=ExecutionInteractionMode.AUTOFILL_ONLY,
        ),
    )

    wire = broadcast_command_request_to_wire(request)
    restored = broadcast_command_request_from_wire(wire)

    assert wire["policy"]["interaction_mode"] == "autofill_only"
    assert (
        restored.policy.interaction_mode
        is ExecutionInteractionMode.AUTOFILL_ONLY
    )


def test_default_broadcast_serialization_omits_require_master():
    request = BroadcastCommandRequest(
        (ConnectionId("conn-1"),),
        "hostname",
        BroadcastExecutionPolicy(),
    )

    wire = broadcast_command_request_to_wire(request)

    assert "require_master" not in wire["policy"]


def test_require_master_broadcast_serialization_round_trips():
    request = BroadcastCommandRequest(
        (ConnectionId("conn-1"),),
        "cat /proc/stat",
        BroadcastExecutionPolicy(
            interaction_mode=ExecutionInteractionMode.AUTOFILL_ONLY,
            require_master=True,
        ),
    )

    wire = broadcast_command_request_to_wire(request)
    restored = broadcast_command_request_from_wire(wire)

    assert wire["policy"]["require_master"] is True
    assert restored.policy.require_master is True


def test_login_check_round_trips_and_is_sent_only_when_set():
    def wire_of(**policy):
        return broadcast_command_request_to_wire(BroadcastCommandRequest(
            (ConnectionId("conn-1"),), "true", BroadcastExecutionPolicy(**policy)))

    assert "login_check" not in wire_of()["policy"]
    for kind in LoginCheck:
        wire = wire_of(login_check=kind)
        assert broadcast_command_request_from_wire(wire).policy.login_check is kind
    wire["policy"]["login_check"] = "other"
    with pytest.raises(ValueError):
        broadcast_command_request_from_wire(wire)
    with pytest.raises(ValueError):
        BroadcastExecutionPolicy(login_check=LoginCheck.LOGIN, require_master=True)


def test_a_barred_saved_password_round_trips():
    def wire_of(**policy):
        return broadcast_command_request_to_wire(BroadcastCommandRequest(
            (ConnectionId("conn-1"),), "true", BroadcastExecutionPolicy(**policy)))

    assert "use_saved_password" not in wire_of()["policy"]
    assert broadcast_command_request_from_wire(wire_of()).policy.use_saved_password is True
    wire = wire_of(use_saved_password=False)
    assert broadcast_command_request_from_wire(wire).policy.use_saved_password is False


def test_a_slow_command_round_trips():
    def wire_of(**policy):
        return broadcast_command_request_to_wire(BroadcastCommandRequest(
            (ConnectionId("conn-1"),), "true", BroadcastExecutionPolicy(**policy)))

    assert "slow" not in wire_of()["policy"]
    assert broadcast_command_request_from_wire(wire_of()).policy.slow is False
    wire = wire_of(slow=True)
    assert broadcast_command_request_from_wire(wire).policy.slow is True
    wire["policy"]["slow"] = "yes"
    with pytest.raises(ValueError):
        broadcast_command_request_from_wire(wire)


def test_non_boolean_require_master_is_rejected():
    wire = _old_style_request_wire()
    wire["policy"]["require_master"] = "yes"

    try:
        broadcast_command_request_from_wire(wire)
    except ValueError:
        return
    raise AssertionError("non-boolean require_master was accepted")
