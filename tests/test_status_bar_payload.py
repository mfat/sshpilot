"""The status bar's readings agree with the Dashboard's arithmetic."""

from __future__ import annotations

from sshpilot.api.models.host_info import (
    CpuInfo,
    CpuTimes,
    FilesystemUsage,
    HostInfoSnapshot,
    InterfaceCounters,
    LiveSample,
    LoadAverage,
    MemoryInfo,
    NetworkInterface,
    NetworkInterfaceKind,
)
from sshpilot.host_info_payload import status_bar_payload

GIB = 1024 ** 3


def _snapshot(**overrides) -> HostInfoSnapshot:
    values = dict(
        hostname="web",
        uptime_seconds=41 * 86400 + 3600,
        cpu=CpuInfo(logical_processors=4),
        memory=MemoryInfo(total_bytes=16 * GIB, available_bytes=6 * GIB),
        load_average=LoadAverage(0.42, 0.38, 0.31),
        filesystems=(
            FilesystemUsage("/dev/sdb1", "/data", size_bytes=100 * GIB,
                            used_bytes=99 * GIB, use_percent=99),
            FilesystemUsage("/dev/sda1", "/", size_bytes=48 * GIB,
                            used_bytes=41 * GIB, use_percent=86),
        ),
        cpu_times=(CpuTimes("cpu", user=100, system=0, idle=900),),
    )
    values.update(overrides)
    return HostInfoSnapshot(**values)


def _sample(user, idle, counters=()) -> LiveSample:
    return LiveSample(
        counters=tuple(counters),
        cpu_times=(CpuTimes("cpu", user=user, system=0, idle=idle),),
        memory=MemoryInfo(total_bytes=16 * GIB, available_bytes=6 * GIB),
        load_average=LoadAverage(0.42, 0.38, 0.31),
    )


def test_cpu_waits_for_a_second_reading_instead_of_guessing():
    payload = status_bar_payload(_snapshot(), None, None, 0.0)
    assert payload["cpu"] is None
    assert payload["network"] is None
    # Instantaneous readings are usable from the gather alone.
    assert payload["memory"]["text"] == "62%"
    assert payload["load"]["text"] == "0.42"


def test_cpu_is_the_share_of_busy_time_between_two_readings():
    payload = status_bar_payload(
        _snapshot(), _sample(100, 900), _sample(150, 950), 2.0
    )
    assert payload["cpu"]["text"] == "50%"
    assert payload["cpu"]["severity"] == "careful"


def test_the_disk_shown_is_root_not_the_fullest_mount():
    disk = status_bar_payload(_snapshot(), None, None, 0.0)["disk"]
    assert disk["mount"] == "/"
    assert disk["text"] == "85%"
    assert disk["severity"] == "warn"


def test_without_root_the_fullest_mount_stands_in():
    snapshot = _snapshot(filesystems=(
        FilesystemUsage("tank", "/tank", size_bytes=10, used_bytes=7, use_percent=70),
        FilesystemUsage("boot", "/boot", size_bytes=10, used_bytes=2, use_percent=20),
    ))
    assert status_bar_payload(snapshot, None, None, 0.0)["disk"]["mount"] == "/tank"


def test_network_follows_the_default_route_not_container_veths():
    snapshot = _snapshot(
        default_gateway_interface="eth0",
        interfaces=(NetworkInterface("lo", kind=NetworkInterfaceKind.LOOPBACK),),
    )
    before = [InterfaceCounters("eth0", 0, 0), InterfaceCounters("veth1", 0, 0)]
    after = [InterfaceCounters("eth0", 2048, 1024),
             InterfaceCounters("veth1", 999999, 999999)]
    payload = status_bar_payload(
        snapshot, _sample(1, 1, before), _sample(2, 2, after), 1.0
    )
    assert payload["network"] == {"rx": "2.0 KiB/s", "tx": "1.0 KiB/s"}


def test_uptime_keeps_counting_between_gathers():
    snapshot = _snapshot(uptime_seconds=86400 - 60)
    assert status_bar_payload(snapshot, None, None, 0.0)["uptime"] == "up 23 hours"
    assert status_bar_payload(
        snapshot, None, None, 0.0, uptime_offset=120
    )["uptime"] == "up 1 day"


def test_a_host_that_reports_nothing_hides_every_reading():
    payload = status_bar_payload(None, None, None, 0.0)
    assert payload == {
        "cpu": None, "memory": None, "disk": None,
        "load": None, "network": None, "uptime": "",
    }


def test_openwrt_shows_the_writable_overlay_like_the_dashboard():
    snapshot = _snapshot(filesystems=(
        FilesystemUsage("rom", "/", size_bytes=10, used_bytes=10, use_percent=100),
        FilesystemUsage("overlay", "/overlay", size_bytes=100, used_bytes=12,
                        use_percent=12),
    ))
    disk = status_bar_payload(snapshot, None, None, 0.0)["disk"]
    assert disk["mount"] == "/overlay"
    assert disk["text"] == "12%"


def test_disk_usage_is_measured_like_the_dashboard():
    # Bytes win over the rounded Use% column, as in FilesystemUsage.used_fraction.
    snapshot = _snapshot(filesystems=(
        FilesystemUsage("sda1", "/", size_bytes=100, used_bytes=89, use_percent=90),
    ))
    disk = status_bar_payload(snapshot, None, None, 0.0)["disk"]
    assert disk["text"] == "89%"
    assert disk["severity"] == "warn"
