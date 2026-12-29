#!/usr/bin/env python3
"""Build ``ghostty-vt.dll`` (libghostty-vt) for the built-in terminal on Windows.

libghostty-vt is Ghostty's terminal core, MIT-licensed, with a stable C ABI
since 1.0. ``sshpilot.ghostty_terminal_model`` loads it through ctypes.

The build needs no C compiler: it downloads the Zig toolchain the release
requires and builds the official release tarball offline against its
dependency tarball, as upstream's PACKAGING-LIBGHOSTTY.md describes. Every
download is pinned by SHA-256 (the release's SHA256SUMS is minisign-signed
by Ghostty; the hashes below were taken from it after checking that
signature). Zig cross-compiles, so the Windows DLL builds on Linux too.

    python packaging/windows/libghostty-vt/build.py            # Windows x64 DLL
    python packaging/windows/libghostty-vt/build.py --target native   # this host (tests)
    python packaging/windows/libghostty-vt/build.py --target native --prefix DIR

With ``--prefix`` the whole install (library, headers, pkg-config file) goes
to DIR instead, for building the gtkghostty widget against it (meson option
``gtkghostty``); the Linux packages do this. On macOS no Zig is needed: it
installs the static library from Ghostty's official XCFramework (universal
arm64/x86_64) with a pkg-config file for it (``--xcframework`` forces that
path elsewhere, for testing). With ``--prebuilt`` on Linux it installs the
archive gtkghostty's CI builds instead (glibc 2.31 and newer, x86_64 and
aarch64), so the deb, rpm and AppImage builds need no Zig either; Arch and
the Flatpak keep building from source.

Output: ``vendor/libghostty-vt/<arch>/``, where the model finds it, with the
library's LICENSE and third-party manifest beside it. Downloads are kept in
``vendor/.cache/libghostty-vt`` and reused.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

VERSION = "1.1.0"
RELEASE = f"https://release.files.ghostty.org/libghostty-vt/{VERSION}"
SOURCE = (f"{RELEASE}/libghostty-vt-{VERSION}.tar.gz",
          "e6bc7f1299b57c74c61fbf8d8a05cc102974d0a848731dae568bb7a362eee570")
DEPS = (f"{RELEASE}/libghostty-vt-{VERSION}-deps.tar.gz",
        "a4165a3ad16193a0740eb77d1b1379d43cfd90f42d42a89bf74ce21794eb5ac8")

#: Ghostty's official macOS build: static libraries, Apple Silicon and Intel.
#: The SHA-256 is the release's SHA256SUMS line, whose minisign signature was
#: checked against Ghostty's public key.
XCFRAMEWORK = (f"{RELEASE}/ghostty-vt-{VERSION}.xcframework.zip",
               "b5f38b438b152a9814ecb17b97b8303e61a56533613034f4486af4395def236a")
#: libghostty-vt for Linux, built and tested by gtkghostty's CI
#: (packaging/linux/package-libghostty-vt.sh) and attached to its release:
#: glibc 2.31, baseline CPU, relocatable pkg-config file.
PREBUILT_RELEASE = "https://github.com/mfat/gtkghostty/releases/download/v0.13.0"
PREBUILT_LINUX = {
    "x86_64": (f"{PREBUILT_RELEASE}/libghostty-vt-{VERSION}-linux-x86_64.tar.gz",
               "dc6c29fef85c8fa61af49891698bcd48e0090d8850b548e61d9b32778541d4a7"),
    "aarch64": (f"{PREBUILT_RELEASE}/libghostty-vt-{VERSION}-linux-aarch64.tar.gz",
                "4d7215ed8562c2a1b5bffc98ec54a720fd4fb50785a24bde68fa09fe93f284a4"),
}
#: The same two archives, committed to the source tree, so that the distro
#: builds without network access (COPR, Launchpad) bundle gtkghostty too.
#: Replace them whenever PREBUILT_LINUX changes; tests/test_libghostty_vt_pin.py
#: fails until they match.
PREBUILT_DIR = Path(__file__).resolve().parents[2] / "libghostty-vt"
ZIG_VERSION = "0.17.1"  # libghostty-vt 1.1.0 needs Zig 0.17.x
ZIG = {
    "x86_64-windows": ("zip", "b03f477a1943673e02aca0f570e8030dffd536ce1f45cbc4d3326ec31159562e"),
    "aarch64-windows": ("zip", "4789895bdb1e312a2ea73b2a7c0a0cc8d2ab62ba6976e834a7c54cf443377c15"),
    "x86_64-linux": ("tar.xz", "3581863e3cbcfd0fce0efc682ce7e9e93da96668a977791d356a26d2a7e9b17a"),
    "aarch64-linux": ("tar.xz", "a1546d5646eb184437918d6635ca6b762a0e889eac09cef720ee7a1ed3fe7795"),
}

#: --arch -> Zig target for the Windows DLL.
WINDOWS_TARGETS = {"x64": "x86_64-windows-gnu", "arm64": "aarch64-windows-gnu"}

ROOT = Path(__file__).resolve().parents[3]


def _run(command, **kwargs) -> None:
    print("+", " ".join(str(part) for part in command), flush=True)
    subprocess.run(command, check=True, **kwargs)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(url: str, sha256: str, cache: Path) -> Path:
    """``url`` in ``cache``, downloaded once and checked against ``sha256``."""

    cache.mkdir(parents=True, exist_ok=True)
    path = cache / url.rsplit("/", 1)[1]
    if not path.exists() or _sha256(path) != sha256:
        print(f"downloading {url}", flush=True)
        partial = path.with_suffix(path.suffix + ".part")
        # release.files.ghostty.org answers 403 to Python's default User-Agent.
        request = urllib.request.Request(url, headers={"User-Agent": "sshpilot-build"})
        with urllib.request.urlopen(request, timeout=120) as response, partial.open("wb") as out:
            shutil.copyfileobj(response, out)
        actual = _sha256(partial)
        if actual != sha256:
            partial.unlink()
            raise SystemExit(f"{url}: SHA-256 {actual}, expected {sha256}")
        partial.replace(path)
    return path


def unpack(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    if archive.suffix == ".zip":
        root = destination.resolve()
        with zipfile.ZipFile(archive) as bundle:
            for member in bundle.namelist():
                if not (destination / member).resolve().is_relative_to(root):
                    raise SystemExit(f"{archive.name}: unsafe path {member}")
            bundle.extractall(destination)
        return
    with tarfile.open(archive) as bundle:
        bundle.extractall(destination, filter="data")


def zig_host() -> str:
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(machine)
    system = {"Windows": "windows", "Linux": "linux"}.get(platform.system())
    host = f"{arch}-{system}"
    if host not in ZIG:
        raise SystemExit(f"no pinned Zig {ZIG_VERSION} download for {host}; add it to ZIG")
    return host


def fetch_zig(cache: Path, work: Path) -> Path:
    host = zig_host()
    kind, sha256 = ZIG[host]
    name = f"zig-{host}-{ZIG_VERSION}"
    archive = download(f"https://ziglang.org/download/{ZIG_VERSION}/{name}.{kind}", sha256, cache)
    unpack(archive, work)
    executable = work / name / ("zig.exe" if host.endswith("windows") else "zig")
    if not executable.exists():
        raise SystemExit(f"{executable} missing after unpacking {archive.name}")
    return executable


def install_prebuilt_linux(prefix: Path, cache: Path) -> None:
    """gtkghostty's tested Linux archive for this CPU into ``prefix``."""
    machine = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64",
               "aarch64": "aarch64"}.get(platform.machine().lower())
    if machine not in PREBUILT_LINUX:
        raise SystemExit(f"no prebuilt libghostty-vt for {platform.machine()}")
    url, sha256 = PREBUILT_LINUX[machine]
    archive = PREBUILT_DIR / url.rsplit("/", 1)[1]
    if archive.exists():
        # The copy in the source tree: what COPR, Launchpad and any other
        # build without network access use. Same pin as the download.
        if _sha256(archive) != sha256:
            raise SystemExit(f"{archive}: SHA-256 does not match the pin in {Path(__file__).name}")
    else:
        archive = download(url, sha256, cache)
    top = f"libghostty-vt-{VERSION}-linux-{machine}/"
    prefix.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as bundle:
        members = []
        for member in bundle.getmembers():
            if member.name == top.rstrip("/"):
                continue
            if not member.name.startswith(top):
                raise SystemExit(f"{archive.name}: unexpected path {member.name}")
            member.name = member.name[len(top):]
            if member.name:
                members.append(member)
        bundle.extractall(prefix, members=members, filter="data")
    print(prefix / "lib" / "libghostty-vt.so.1")


def install_xcframework(prefix: Path, cache: Path) -> None:
    """The official static macOS library into ``prefix``, with a .pc file."""
    with tempfile.TemporaryDirectory(prefix="libghostty-vt-xcf-") as work:
        work_path = Path(work)
        unpack(download(*XCFRAMEWORK, cache), work_path)
        slice_dir = work_path / "ghostty-vt.xcframework" / "macos-arm64_x86_64"
        if not (slice_dir / "libghostty-vt.a").exists():
            raise SystemExit("no macos-arm64_x86_64/libghostty-vt.a in the XCFramework")
        (prefix / "lib" / "pkgconfig").mkdir(parents=True, exist_ok=True)
        shutil.copy2(slice_dir / "libghostty-vt.a", prefix / "lib" / "libghostty-vt.a")
        shutil.rmtree(prefix / "include" / "ghostty", ignore_errors=True)
        shutil.copytree(slice_dir / "Headers" / "ghostty", prefix / "include" / "ghostty")
        (prefix / "lib" / "pkgconfig" / "libghostty-vt.pc").write_text(
            f"prefix={prefix}\n"
            "includedir=${prefix}/include\n"
            "libdir=${prefix}/lib\n\n"
            "Name: libghostty-vt\n"
            "Description: Ghostty terminal core (static, official XCFramework)\n"
            f"Version: {VERSION}\n"
            "Cflags: -I${includedir}\n"
            "Libs: ${libdir}/libghostty-vt.a\n",
            encoding="utf-8",
        )
    licences = prefix / "share" / "licenses" / "libghostty-vt"
    licences.mkdir(parents=True, exist_ok=True)
    # The XCFramework carries no licence; take it from the pinned source tarball.
    with tarfile.open(download(*SOURCE, cache)) as bundle:
        for member, name in ((f"libghostty-vt-{VERSION}/LICENSE", "LICENSE"),
                             (f"libghostty-vt-{VERSION}/deps/libghostty-vt-third-party.json",
                              "third-party.json")):
            (licences / name).write_bytes(bundle.extractfile(member).read())
    (licences / "SOURCE").write_text(
        f"libghostty-vt {VERSION}, official XCFramework ({XCFRAMEWORK[0]}, sha256 {XCFRAMEWORK[1]})\n",
        encoding="utf-8",
    )
    print(prefix / "lib" / "libghostty-vt.a")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--arch", default="x64", choices=sorted(WINDOWS_TARGETS))
    parser.add_argument("--target", default=None,
                        help="Zig target triple, or 'native' for this host (default: the Windows DLL)")
    parser.add_argument("--dest", type=Path, default=None, help="default: vendor/libghostty-vt/<arch>")
    parser.add_argument("--cache", type=Path, default=ROOT / "vendor" / ".cache" / "libghostty-vt")
    parser.add_argument("--prefix", type=Path, default=None,
                        help="install the whole library (headers, pkg-config) here instead")
    parser.add_argument("--prebuilt", action="store_true",
                        help="with --prefix on Linux: install gtkghostty's tested archive, no Zig")
    parser.add_argument("--xcframework", action="store_true",
                        help="with --prefix: use the official macOS XCFramework (default on macOS)")
    args = parser.parse_args(argv)
    if args.prefix is not None and args.prebuilt and platform.system() == "Linux":
        install_prebuilt_linux(args.prefix.resolve(), args.cache)
        return 0
    if args.prefix is not None and (args.xcframework or platform.system() == "Darwin"):
        install_xcframework(args.prefix.resolve(), args.cache)
        return 0
    target = args.target or WINDOWS_TARGETS[args.arch]
    dest = args.dest or ROOT / "vendor" / "libghostty-vt" / args.arch
    if args.prefix is not None:
        dest = args.prefix.resolve() / "share" / "licenses" / "libghostty-vt"
    dest.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="libghostty-vt-build-") as work:
        # Real path: on macOS the temp dir is under /var, a symlink to
        # /private/var, and Zig builds broken relative paths across it.
        work_path = Path(work).resolve()
        zig = fetch_zig(args.cache, work_path / "zig")
        unpack(download(*SOURCE, args.cache), work_path)
        unpack(download(*DEPS, args.cache), work_path)
        source = work_path / f"libghostty-vt-{VERSION}"
        if (source / "LIB_VERSION").read_text(encoding="utf-8").strip() != VERSION:
            raise SystemExit("unexpected LIB_VERSION in the source tarball")
        prefix = args.prefix.resolve() if args.prefix is not None else work_path / "out"
        # Upstream: the global cache must be new and empty with Zig 0.17, or a
        # cached package archive can crash the build ("reached unreachable").
        environment = dict(os.environ, ZIG_GLOBAL_CACHE_DIR=str(work_path / "zig-cache"))
        command = [
            str(zig), "build", "--prefix", str(prefix),
            "--system", str(work_path / f"libghostty-vt-{VERSION}-deps"),
            "-Doptimize=ReleaseFast", "-Dcpu=baseline", "-Dstrip=true",
        ]
        if target != "native":
            command.append(f"-Dtarget={target}")
        _run(command, cwd=source, env=environment)

        if args.prefix is not None:
            name = "LICENSE"  # the library stays where zig installed it
        elif target == "native" and platform.system() != "Windows":
            built = prefix / "lib" / f"libghostty-vt.so.{VERSION}"
            name = "libghostty-vt.so.1"
        else:
            built = prefix / "bin" / "ghostty-vt.dll"
            name = "ghostty-vt.dll"
        if args.prefix is None:
            shutil.copy2(built, dest / name)
        shutil.copy2(source / "LICENSE", dest / "LICENSE")
        shutil.copy2(source / "deps" / "libghostty-vt-third-party.json", dest / "third-party.json")
        (dest / "SOURCE").write_text(
            f"libghostty-vt {VERSION} ({SOURCE[0]}, sha256 {SOURCE[1]}), "
            f"built with Zig {ZIG_VERSION} for {target}\n",
            encoding="utf-8",
        )
    print(dest / name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
