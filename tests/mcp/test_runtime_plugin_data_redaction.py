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


def test_file_revision_is_redacted_with_the_content():
    # ANT-2026-VC7ZT3L8: the unsalted SHA-256 revealed guessable contents.
    from sshpilot.api.models.operations import SftpFileTarget, SftpReadFileResult

    result = SftpReadFileResult(target=SftpFileTarget.REMOTE, path="/pin", content="1234",
                                exists=True, revision="sha256:" + "0" * 64, size=4)
    out = to_jsonable(result)
    assert out["content"] == REDACTED and out["revision"] == REDACTED
    assert to_jsonable(result, redact_sensitive=False)["revision"].startswith("sha256:")
