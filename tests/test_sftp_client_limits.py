"""A server's SFTP replies cannot make the client hold unbounded memory."""

import io

import pytest

from sshpilot.sftp import client as sftp_client


def _client(stdout_bytes):
    return sftp_client.OpenSSHSFTPClient(io.BytesIO(), io.BytesIO(stdout_bytes))


def test_packet_length_is_bounded():
    # ANT-2026-7EM8ESUY: a 4 GiB length was read as told.
    huge = (sftp_client._MAX_PACKET + 1).to_bytes(4, "big")
    with pytest.raises(EOFError):
        _client(huge + b"x" * 16)._read_packet()


def test_listing_entry_limit_exists():
    # ANT-2026-YNMMKT67 / ANT-2026-NN9QVFOP: listings and "small" reads are capped.
    assert 0 < sftp_client.MAX_LISTING_ENTRIES <= 1_000_000
    assert sftp_client._MAX_SMALL_FILE_BYTES <= 256 * 1024 * 1024
