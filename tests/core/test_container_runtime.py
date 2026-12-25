"""Shared Docker/Podman CLI helpers (``sshpilot.core.container_runtime``)."""

import pytest

from sshpilot.core.container_runtime import (
    detected_runtime,
    normalize_docker_host,
    normalize_runtime,
    parse_json_rows,
    parse_published_ports,
    runtime_argv,
)


@pytest.mark.parametrize("value,expected", [
    ("docker", "docker"),
    ("podman", "podman"),
    ("", "docker"),
    (None, "docker"),
    ("Podman", "docker"),
    ("podman; rm -rf ~", "docker"),
])
def test_normalize_runtime_lets_only_known_names_through(value, expected):
    assert normalize_runtime(value) == expected


@pytest.mark.parametrize("output,expected", [
    ("docker\n", "docker"),
    ("podman\r\n", "podman"),
    ("Welcome to docker-host\npodman\n", "podman"),
    ("docker: not found", None),
    ("", None),
    (None, None),
])
def test_detected_runtime_reads_the_end_of_the_output(output, expected):
    assert detected_runtime(output) == expected


@pytest.mark.parametrize("value,expected", [
    (None, ""),
    ("  ", ""),
    (" /run/user/1000/podman/podman.sock ", "unix:///run/user/1000/podman/podman.sock"),
    ("ssh://me@host", "ssh://me@host"),
])
def test_normalize_docker_host(value, expected):
    assert normalize_docker_host(value) == expected


@pytest.mark.parametrize("runtime,host,expected", [
    ("docker", "", ["docker"]),
    ("podman", "", ["podman"]),
    ("docker", "tcp://10.0.0.5:2375", ["docker", "-H", "tcp://10.0.0.5:2375"]),
    # One argument, however odd: the caller quotes it, or runs it without a shell.
    ("podman", "unix:///run/my sock", ["podman", "--url", "unix:///run/my sock"]),
])
def test_runtime_argv(runtime, host, expected):
    assert runtime_argv(runtime, host) == expected


@pytest.mark.parametrize("text,expected", [
    (None, ([], [])),
    ("  \n", ([], [])),
    ('{"ID": "1"}\n\n{"ID": "2"}\n', ([{"ID": "1"}, {"ID": "2"}], [])),
    # One array, as some Podman versions print; anything but objects is dropped.
    ('[{"ID": "1"}, 2]', ([{"ID": "1"}], [])),
    ('[\n  {"ID": "1"}\n]', ([{"ID": "1"}], [])),
    # Lines that are not JSON come back to the caller.
    ('{"ID": "1"}\nWARNING: old\n', ([{"ID": "1"}], ["WARNING: old"])),
    ('[broken\n{"ID": "1"}', ([{"ID": "1"}], ["[broken"])),
    ('3\n{"ID": "1"}', ([{"ID": "1"}], [])),
])
def test_parse_json_rows(text, expected):
    assert parse_json_rows(text) == expected


@pytest.mark.parametrize("ports,expected", [
    # The loopback-only form a local container publishes.
    ("127.0.0.1:2222->22/tcp", [(2222, 22, "http")]),
    ("0.0.0.0:8080->80/tcp, [::]:8080->80/tcp", [(8080, 80, "http")]),
    ("9443->8443/tcp, 53->53/udp, 80/tcp", [(9443, 8443, "https")]),
    (None, []),
])
def test_parse_published_ports(ports, expected):
    assert parse_published_ports(ports) == expected
