"""The runtime MCP server does not hand a connection's free text to the model."""

from sshpilot.api.models.connections import ConnectionDetails
from sshpilot.mcp.runtime.jsonable import REDACTED, to_jsonable


def test_plugin_data_is_redacted():
    # ANT-2026-F5RVWVNK: a Docker command or FreeRDP arguments went out as is.
    details = ConnectionDetails(
        id="box", nickname="box", host="box", hostname="box", username="",
        port=22, protocol="docker", plugin_data={"command": "secret-cmd --token x"},
    )
    assert to_jsonable(details)["plugin_data"] == REDACTED
