"""Property-based tests for OpenSSH known_hosts tokenizer parity.

Verifies that sshpilot's known_hosts parsers and backup-merge guards
(core.known_hosts.service.KnownHostEntry, core.known_hosts.document,
backup_manager._split_known_hosts_fields, _KnownHostNames, and
BackupManager._merge_known_hosts) match OpenSSH's space-and-tab-only
field splitting, comment detection, lossless document editing, and
pinned-host protection invariants.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import random
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import sshpilot.backup_manager as bm
from sshpilot.core.known_hosts.document import (
    parse_known_hosts_document,
    remove_known_hosts_document_entries,
)
from sshpilot.core.known_hosts.service import KnownHostEntry

try:
    from hypothesis import HealthCheck, given, settings
    from hypothesis import strategies as st

    _HAS_HYPOTHESIS = True
except ImportError:  # pragma: no cover - optional in minimal test envs
    _HAS_HYPOTHESIS = False


# Characters that Python's str.split() / str.strip() treat as whitespace,
# but OpenSSH's known_hosts parser does NOT treat as field delimiters.
NON_OPENSSH_WHITESPACE: tuple[str, ...] = (
    "\x0b",  # vertical tab
    "\x0c",  # form feed
    "\x1c",  # file separator
    "\x1d",  # group separator
    "\x1e",  # record separator
    "\x1f",  # unit separator
    "\x85",  # NEL
    "\xa0",  # NBSP
    "\u1680",  # OGHAM SPACE MARK
    "\u2000",  # EN QUAD
    "\u2001",  # EM QUAD
    "\u2002",  # EN SPACE
    "\u2003",  # EM SPACE
    "\u2004",  # THREE-PER-EM SPACE
    "\u2005",  # FOUR-PER-EM SPACE
    "\u2006",  # SIX-PER-EM SPACE
    "\u2007",  # FIGURE SPACE
    "\u2008",  # PUNCTUATION SPACE
    "\u2009",  # THIN SPACE
    "\u200a",  # HAIR SPACE
    "\u2028",  # LINE SEPARATOR
    "\u2029",  # PARAGRAPH SEPARATOR
    "\u202f",  # NARROW NO-BREAK SPACE
    "\u205f",  # MEDIUM MATHEMATICAL SPACE
    "\u3000",  # IDEOGRAPHIC SPACE
)

SAMPLE_KEY_TYPE = "ssh-ed25519"
PINNED_KEY_DATA = "AAAAC3NzaC1lZDI1NTE5AAAAIPINNEDKEYDATA0000000000000000000000000001"
OTHER_KEY_DATA = "AAAAC3NzaC1lZDI1NTE5AAAAIOTHERKEYDATA00000000000000000000000000002"
INJECTED_KEY_DATA = "AAAAC3NzaC1lZDI1NTE5AAAAIINJECTEDKEY00000000000000000000000000003"
NEW_KEY_DATA = "AAAAC3NzaC1lZDI1NTE5AAAAINEWHOSTKEY000000000000000000000000000004"


def _openssh_reference_fields(line: str) -> list[str]:
    """Reference OpenSSH field splitter: ASCII space and tab only."""
    return [part for part in re.split(r"[ \t]+", line) if part]


def _make_hashed_host(hostname: str, salt: bytes) -> str:
    digest = hmac.new(salt, hostname.lower().encode("utf-8"), hashlib.sha1).digest()
    return (
        "|1|"
        + base64.b64encode(salt).decode("ascii")
        + "|"
        + base64.b64encode(digest).decode("ascii")
    )


class _DummyConfig:
    def get_setting(self, key, default=None):
        return default

    def get_default_config(self):
        return {}


class _DummyConnMgr:
    def __init__(self, ssh_config_path: Path):
        self.ssh_config_path = str(ssh_config_path)
        self.connections = []


def _make_backup_manager(tmp_path: Path) -> bm.BackupManager:
    return bm.BackupManager(_DummyConfig(), _DummyConnMgr(tmp_path / "ssh_config"))


# ---------------------------------------------------------------------------
# 1. Exhaustive non-OpenSSH whitespace parity across all parser layers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ws", NON_OPENSSH_WHITESPACE)
def test_non_openssh_whitespace_never_splits_fields(ws: str):
    host_token = f"decoy.example{ws},prod.example"
    key_token = f"AAAAkey{ws}tail"
    line = f" \t{host_token} \t {SAMPLE_KEY_TYPE}\t {key_token}"

    expected = [host_token, SAMPLE_KEY_TYPE, key_token]
    assert bm._split_known_hosts_fields(line) == expected

    entry = KnownHostEntry.parse(line)
    assert entry.hostname == host_token
    assert entry.key_type == SAMPLE_KEY_TYPE
    assert entry.key_data == key_token

    doc = parse_known_hosts_document((line + "\n").encode("utf-8"))
    assert len(doc.entries) == 1
    assert doc.entries[0].parsed == entry

    known = bm._KnownHostNames([line])
    assert known.covers("prod.example")
    assert known.covers(f"decoy.example{ws}")


@pytest.mark.parametrize("ws", NON_OPENSSH_WHITESPACE)
def test_comment_detection_ignores_only_space_and_tab(ws: str):
    # OpenSSH skips only SP and TAB before '#'. Any other whitespace makes '#'
    # part of the host field, not a comment leader.
    not_a_comment = f"{ws}#prod.example {SAMPLE_KEY_TYPE} {PINNED_KEY_DATA}"
    doc = parse_known_hosts_document((not_a_comment + "\n").encode("utf-8"))
    assert len(doc.entries) == 1
    assert doc.entries[0].parsed.hostname == f"{ws}#prod.example"

    known = bm._KnownHostNames([not_a_comment])
    assert f"{ws}#prod.example".lower() in known.plain

    # Conversely, SP and TAB before '#' MUST be treated as a comment.
    real_comment = f" \t #prod.example {SAMPLE_KEY_TYPE} {PINNED_KEY_DATA}"
    doc_comment = parse_known_hosts_document((real_comment + "\n").encode("utf-8"))
    assert doc_comment.entries == ()
    assert bm._KnownHostNames([real_comment]).plain == set()


def test_vt_and_ff_only_tokens_preserved_as_entry():
    # OpenSSH treats only space and tab as blank/delimiters; lines whose tokens
    # consist solely of VT/FF must not be dropped as blank lines.
    raw = b"\x0b \x0c \x0b\n"
    line = "\x0b \x0c \x0b"
    entry = KnownHostEntry.parse(line)
    assert entry.hostname == "\x0b"
    assert entry.key_type == "\x0c"
    assert entry.key_data == "\x0b"

    doc = parse_known_hosts_document(raw)
    assert len(doc.entries) == 1
    assert doc.entries[0].parsed == entry


# ---------------------------------------------------------------------------
# 2. Seeded randomized cross-layer agreement properties
# ---------------------------------------------------------------------------


def _generate_random_known_hosts_line(rng: random.Random) -> tuple[str, str]:
    """Generate a synthetic known_hosts line and its expected host field."""
    marker = rng.choice(["", "@revoked", "@cert-authority"])
    sep_choices = [" ", "\t", "  ", "\t ", " \t\t "]
    lead = rng.choice(["", " ", "\t", " \t"])

    host_pieces: list[str] = []
    for _ in range(rng.randint(1, 3)):
        kind = rng.choice(["plain", "port", "hashed", "ws_embedded"])
        label = f"h{rng.randint(0, 99)}.example"
        if kind == "plain":
            host_pieces.append(label)
        elif kind == "port":
            host_pieces.append(f"[{label}]:{rng.choice([22, 2222, 2200])}")
        elif kind == "hashed":
            salt = bytes(rng.randrange(0, 256) for _ in range(20))
            host_pieces.append(_make_hashed_host(label, salt))
        else:
            ws = rng.choice(NON_OPENSSH_WHITESPACE)
            host_pieces.append(f"{label}{ws}alias")
    host_field = ",".join(host_pieces)

    key_type = rng.choice(["ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256"])
    key_data = f"AAAA{rng.randint(1000, 9999)}"
    if rng.random() < 0.35:
        key_data += rng.choice(NON_OPENSSH_WHITESPACE) + "ext"

    fields = ([marker] if marker else []) + [host_field, key_type, key_data]
    if rng.random() < 0.3:
        fields.append(f"comment-{rng.randint(0, 99)}")

    line = lead + fields[0]
    for fld in fields[1:]:
        line += rng.choice(sep_choices) + fld
    return line, host_field


def test_cross_layer_tokenizer_agreement_seeded_corpus():
    rng = random.Random(20261231)
    for _ in range(250):
        line, expected_host_field = _generate_random_known_hosts_line(rng)
        ending = rng.choice(["\n", "\r\n"])
        raw_bytes = (line + ending).encode("utf-8")

        ref_fields = _openssh_reference_fields(line)
        assert bm._split_known_hosts_fields(line) == ref_fields

        entry = KnownHostEntry.parse(line)
        assert entry.hostname == ref_fields[0]
        assert entry.key_type == ref_fields[1]
        assert entry.key_data == ref_fields[2]

        doc = parse_known_hosts_document(raw_bytes)
        assert len(doc.entries) == 1
        assert doc.entries[0].parsed == entry

        # Marker-stripped host field matches expected_host_field
        actual_host = ref_fields[1] if ref_fields[0].startswith("@") else ref_fields[0]
        assert actual_host == expected_host_field

        # Every non-hashed host token is covered by _KnownHostNames
        known = bm._KnownHostNames([line])
        for token in expected_host_field.split(","):
            if token and not token.startswith("|1|"):
                assert known.covers(token)


# ---------------------------------------------------------------------------
# 3. Lossless KnownHostsDocument round-trip and subset-removal invariants
# ---------------------------------------------------------------------------


def test_known_hosts_document_lossless_removal_properties():
    rng = random.Random(20261232)
    for _ in range(100):
        physical_lines: list[bytes] = []
        n_lines = rng.randint(1, 14)
        for idx in range(n_lines):
            kind = rng.choice(["entry", "entry", "comment", "blank", "ws_hash"])
            eol = rng.choice([b"\n", b"\r\n"])
            if idx == n_lines - 1 and rng.random() < 0.35:
                eol = b""
            if kind == "entry":
                line, _ = _generate_random_known_hosts_line(rng)
                physical_lines.append(line.encode("utf-8") + eol)
            elif kind == "comment":
                prefix = rng.choice([b"", b" ", b"\t", b" \t"])
                physical_lines.append(prefix + f"# comment {idx}".encode() + eol)
            elif kind == "blank":
                physical_lines.append(rng.choice([b"", b" ", b"\t", b"  \t"]) + eol)
            else:
                ws = rng.choice(NON_OPENSSH_WHITESPACE)
                physical_lines.append(
                    f"{ws}#entry{idx}.test {SAMPLE_KEY_TYPE} AAAA{idx}".encode() + eol
                )

        content = b"".join(physical_lines)
        doc = parse_known_hosts_document(content)
        assert doc.original == content
        assert remove_known_hosts_document_entries(doc, ()) == content

        # Pick a random subset of entries to delete; verify exact physical bytes remain.
        if doc.entries:
            k = rng.randint(1, len(doc.entries))
            chosen = rng.sample(list(doc.entries), k)
            chosen_ids = tuple(e.entry_id for e in chosen)
            removed_indices = {e.line_index for e in chosen}
            expected = b"".join(
                raw for i, raw in enumerate(physical_lines) if i not in removed_indices
            )
            assert remove_known_hosts_document_entries(doc, chosen_ids) == expected


# ---------------------------------------------------------------------------
# 4. Differential parity against OpenSSH ssh-keygen -F on _merge_known_hosts
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen not installed")
def test_merge_known_hosts_whitespace_smuggling_differential_openssh(tmp_path: Path):
    mgr = _make_backup_manager(tmp_path)
    kh = tmp_path / "known_hosts"

    hashed_seed = tmp_path / "hashed_seed"
    hashed_seed.write_text(f"hashed.example {SAMPLE_KEY_TYPE} {OTHER_KEY_DATA}\n", encoding="utf-8")
    subprocess.run(["ssh-keygen", "-q", "-H", "-f", str(hashed_seed)], check=True, capture_output=True)
    hashed_line = hashed_seed.read_text(encoding="utf-8").strip()

    existing_lines = [
        f"pinned.example {SAMPLE_KEY_TYPE} {PINNED_KEY_DATA}",
        f"[port.example]:2222 {SAMPLE_KEY_TYPE} {PINNED_KEY_DATA}",
        f"*.corp.example,!lab.corp.example {SAMPLE_KEY_TYPE} {PINNED_KEY_DATA}",
        hashed_line,
    ]
    kh.write_text("\n".join(existing_lines) + "\n", encoding="utf-8")

    # Build smuggling attempts for every non-OpenSSH whitespace char.
    imported: list[str] = []
    for ws in NON_OPENSSH_WHITESPACE:
        imported.extend(
            [
                f"decoy.example{ws},pinned.example {SAMPLE_KEY_TYPE} {INJECTED_KEY_DATA}",
                f"decoy.example{ws},* {SAMPLE_KEY_TYPE} {INJECTED_KEY_DATA}",
                f"decoy.example{ws},pinned.exampl? {SAMPLE_KEY_TYPE} {INJECTED_KEY_DATA}",
                f"decoy.example{ws},db.corp.example {SAMPLE_KEY_TYPE} {INJECTED_KEY_DATA}",
                f"decoy.example{ws},[port.example]:2222 {SAMPLE_KEY_TYPE} {INJECTED_KEY_DATA}",
                f"decoy.example{ws},hashed.example {SAMPLE_KEY_TYPE} {INJECTED_KEY_DATA}",
                f"@cert-authority{ws}* {SAMPLE_KEY_TYPE} {INJECTED_KEY_DATA}",
            ]
        )

    # Also test NUL and CR smuggling + legitimate unpinned additions with mixed SP/TAB + CRLF.
    imported.extend(
        [
            f"pinned.example\x00 {SAMPLE_KEY_TYPE} {INJECTED_KEY_DATA}",
            f"decoy.example\rpinned.example {SAMPLE_KEY_TYPE} {INJECTED_KEY_DATA}",
            f" \tnew-plain.example\t {SAMPLE_KEY_TYPE}  {NEW_KEY_DATA}\r",
            f"lab.corp.example\t{SAMPLE_KEY_TYPE}\t{NEW_KEY_DATA}",
        ]
    )

    mgr._merge_known_hosts(str(kh), "\n".join(imported) + "\n")
    merged_text = kh.read_text(encoding="utf-8")
    assert INJECTED_KEY_DATA not in merged_text
    assert "new-plain.example" in merged_text
    assert "lab.corp.example" in merged_text

    # Differential check with OpenSSH ssh-keygen -F:
    for pinned_host, expected_key in [
        ("pinned.example", PINNED_KEY_DATA),
        ("[port.example]:2222", PINNED_KEY_DATA),
        ("db.corp.example", PINNED_KEY_DATA),
        ("hashed.example", OTHER_KEY_DATA),
    ]:
        res = subprocess.run(
            ["ssh-keygen", "-F", pinned_host, "-f", str(kh)],
            check=True,
            capture_output=True,
            text=True,
        )
        assert expected_key in res.stdout
        assert INJECTED_KEY_DATA not in res.stdout

    for new_host in ("new-plain.example", "lab.corp.example"):
        res = subprocess.run(
            ["ssh-keygen", "-F", new_host, "-f", str(kh)],
            check=True,
            capture_output=True,
            text=True,
        )
        assert NEW_KEY_DATA in res.stdout


# ---------------------------------------------------------------------------
# 5. Opt-in Hypothesis search (runs with: pytest -m property)
# ---------------------------------------------------------------------------


if _HAS_HYPOTHESIS:
    _token_alphabet = st.characters(
        blacklist_characters=" \t\n\r\x00",
        min_codepoint=0x01,
        max_codepoint=0x3005,
    )
    _token_strategy = st.text(_token_alphabet, min_size=1, max_size=24)
    _sep_strategy = st.text(" \t", min_size=1, max_size=4)

    @pytest.mark.property
    @settings(
        max_examples=200,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow],
    )
    @given(
        lead=st.text(" \t", max_size=3),
        host=_token_strategy.filter(lambda s: not s.startswith("#")),
        sep1=_sep_strategy,
        key_type=_token_strategy,
        sep2=_sep_strategy,
        key_data=_token_strategy,
        eol=st.sampled_from(["\n", "\r\n"]),
    )
    def test_hypothesis_known_hosts_tokenizer_parity(
        lead: str,
        host: str,
        sep1: str,
        key_type: str,
        sep2: str,
        key_data: str,
        eol: str,
    ):
        line = f"{lead}{host}{sep1}{key_type}{sep2}{key_data}"
        assert bm._split_known_hosts_fields(line) == [host, key_type, key_data]

        entry = KnownHostEntry.parse(line)
        assert entry.hostname == host
        assert entry.key_type == key_type
        assert entry.key_data == key_data

        doc = parse_known_hosts_document((line + eol).encode("utf-8", errors="surrogatepass"))
        # Decode normalization only affects lone surrogates; valid UTF-8 matches verbatim.
        if all(not (0xD800 <= ord(ch) <= 0xDFFF) for ch in line):
            assert len(doc.entries) == 1
            assert doc.entries[0].parsed == entry
