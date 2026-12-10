"""Import payload validation limits."""


def test_errors_reported_are_bounded():
    # ANT-2026-GR6GWNBH: one error per invalid entry let a few KB of backup
    # allocate gigabytes; only the first is ever read.
    from sshpilot.core.import_export.validation import validate_connection_export_payload

    report = validate_connection_export_payload({"connections": [1] * 100_000})
    assert not report.ok
    assert 1 <= len(report.errors) <= 100
