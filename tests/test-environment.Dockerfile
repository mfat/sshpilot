# Test environment for sshPilot's protocol plugins.
#
# Provides the real CLI tools the terminal-native protocol backends spawn
# (mosh, kubectl, kind, docker, socat — plus picocom/screen for serial and
# openssh-client/sshpass for ssh) so the pytest suite — including the
# `integration`-marked tests that actually run those binaries — can verify, on
# every PR, that argument parsing and the PTY launch keep working.
#
# The GTK stack is intentionally NOT installed: tests stub gi.repository
# (tests/conftest.py), so the image stays small. The repo is mounted at run
# time (-v "$PWD":/work), not COPYed, so code edits don't rebuild the image.
#
# Build context is the repo root, not this directory -- note the trailing dot.
# Build:  docker build -f tests/test-environment.Dockerfile -t sshpilot-test-env .
# Run:    docker run --rm -v "$PWD":/work -w /work \
#                 -v /var/run/docker.sock:/var/run/docker.sock \
#                 sshpilot-test-env pytest -ra
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_BREAK_SYSTEM_PACKAGES=1 \
    PIP_NO_CACHE_DIR=1

# System tools the protocol backends invoke, + python/test prerequisites.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git \
        python3 python3-pip gettext \
        openssh-client openssh-tests sshpass \
        fido2-tools \
        socat mosh picocom screen telnet \
        docker.io \
        dbus python3-dbus python3-gi gir1.2-secret-1 \
    && rm -rf /var/lib/apt/lists/*
# dbus + python3-dbus + libsecret GI: libsecret's mock Secret Service on a
# private bus (tests/secret_service), so the saved-secret autofill tests run
# the app's real libsecret store (tests/integration/test_stored_secret_autofill.py).

# kubectl + kind are not in the Ubuntu repos — install the release binaries.
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in amd64) k_arch=amd64 ;; arm64) k_arch=arm64 ;; *) k_arch=amd64 ;; esac; \
    kver="$(curl -fsSL https://dl.k8s.io/release/stable.txt)"; \
    curl -fsSL -o /usr/local/bin/kubectl \
        "https://dl.k8s.io/release/${kver}/bin/linux/${k_arch}/kubectl"; \
    curl -fsSL -o /usr/local/bin/kind \
        "https://kind.sigs.k8s.io/dl/v0.24.0/kind-linux-${k_arch}"; \
    chmod +x /usr/local/bin/kubectl /usr/local/bin/kind; \
    kubectl version --client; kind version

# Python test dependencies: the same requirements-dev.txt tests.yml installs,
# + pexpect for the PTY integration tests and wakeonlan so its xfail test
# passes. PyGObject is omitted on purpose — gi is stubbed by the test suite.
# --ignore-installed for the same reason as the mcp line below: openssh-tests
# pulls in Debian's python3-cryptography (41.x, no RECORD), and requirements.txt
# needs >= 42, so pip would otherwise try, and fail, to uninstall it.
COPY requirements.txt requirements-dev.txt /tmp/requirements/
RUN pip3 install --ignore-installed -r /tmp/requirements/requirements-dev.txt pexpect wakeonlan

# openssh-tests installs Debian Python packages (notably idna) without pip
# RECORD metadata. The MCP optional dependency's resolver otherwise attempts
# to uninstall those packages and fails; --ignore-installed leaves the apt
# environment intact while installing MCP and its declared transitive deps.
RUN pip3 install --ignore-installed mcp

# CI runs the suite as the runner's uid, not root. ssh and ssh-keygen refuse to
# run for a uid with no passwd entry ("No user exists for uid"), so give that uid
# an account. Its home matches the HOME the workflow sets on the exec tmpfs. An
# id the base image already has (1000 is "ubuntu") is left as it is.
ARG TEST_UID=1000
ARG TEST_GID=1000
RUN getent group "$TEST_GID" >/dev/null || groupadd -g "$TEST_GID" tester; \
    getent passwd "$TEST_UID" >/dev/null \
        || useradd -M -u "$TEST_UID" -g "$TEST_GID" -d /pytest-tmp/home -s /bin/sh tester

# This image is the canonical environment for the real-tool integration gate.
# Tests may still be run on arbitrary developer machines, where unsupported
# hardware/provider capabilities can be skipped deliberately.
ENV SSHPILOT_CANONICAL_TEST_ENV=1

WORKDIR /work
CMD ["pytest", "-ra"]
