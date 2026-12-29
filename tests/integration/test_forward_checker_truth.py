"""The forward checker against what really happens to the forwards.

The app's real daemon and the real ``ssh``; what is true comes from traffic
through each forward and from the SSH server itself (``forward_truth.py``).
Fixed cases, then random sequences of what people do. "on" and "off" must be
right; "unknown" is allowed only where ``_World.may_be_unknown`` says why.

A sequence that fails prints its seed and its steps. To run one again, or
another: SSHPILOT_FORWARD_SEEDS=7,8 pytest -o addopts="" -m integration <this file>
"""

from __future__ import annotations

import os
import random
import shutil
import sys

import pytest

pytest.importorskip("paramiko")

from tests.integration.forward_truth import (  # noqa: E402
    LINUX,
    SHARING,
    SILENT,
    WINDOWS,
    Rule,
    Service,
    connect,
    free_ports,
    reaches,
    sandbox,
    sent_address,
)
from tests.waiting import wait_until  # noqa: E402

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not (shutil.which("ssh") and shutil.which("ssh-keygen")),
                       reason="needs OpenSSH"),
]

SEEDS = [int(seed) for seed in os.environ.get("SSHPILOT_FORWARD_SEEDS", "1,2,3").split(",")]
#: macOS has 127.0.0.1 only.
OTHER = "127.0.0.1" if sys.platform == "darwin" else "127.0.0.2"


@pytest.fixture
def app():
    with sandbox() as running:
        yield running


class _World:
    """One host, its terminals, and what is true about their forwards."""

    def __init__(self, app, service, persist=None, host="truth"):
        self.app, self.service, self.persist, self.host = app, service, persist, host
        self.rules: list[Rule] = []
        self.terminals: dict = {}     # session -> (rules it asked for, login, shell, how)
        self.closed: dict = {}
        self.listening = None         # the login that others can share
        self.held: list = []          # (row, socket, login it goes through)
        self.cancelled: set = set()   # rows cancelled, and not seen working since
        self.steps: list[str] = []
        self.asked: dict = {}         # session -> the login it asked first
        self.stuck: set = set()       # rules found so since the last step

    # -- what people do ------------------------------------------------------

    def configure(self, *rules):
        self.steps.append(f"rules {[rule.row for rule in rules]}")
        self.rules = list(rules)
        self.app.configure(self.host, rules, self.persist)

    def open(self):
        master = self.master()
        session, login, shell = self.app.open(self.host)
        # ssh logs in by itself when the shared login refuses it a forward.
        how = "joined" if login is master else "left" if master is not None else "opened"
        if how == "opened" and self.persist is not None:
            self.listening = login
        self.terminals[session] = (tuple(self.rules), login, shell, how)
        self.asked[session] = master if how == "left" else login
        self.steps.append(f"open {session} on {login.name[:4]} ({how})")
        return session

    def close(self, session):
        self.steps.append(f"close {session}")
        self.app.shut(session)
        self.settle()

    def drop(self, login):
        """The network, or the server, ends the connection."""
        self.steps.append(f"drop {login.name[:4]}")
        login.transport.close()
        self.settle()

    def hold(self, rule):
        end, answer = connect(rule, "held", 1 if rule.row in self.cancelled else 60)
        if end is not None and self._carrier(answer):
            self.steps.append(f"hold {rule.row}")
            self.held.append((rule.row, end, self._carrier(answer)))
        elif end is not None:
            end.close()

    def release(self, index=0):
        row, end, _login = self.held.pop(index)
        self.steps.append(f"release {row}")
        end.close()

    def cancel(self, rule):
        self.steps.append(f"cancel {rule.row}")
        host = rule.host or "localhost"
        flag = f"-{rule.kind}"
        spec = f"{host}:{rule.port}" + (f":{rule.target}" if rule.target else "")
        if self.app.control_command(self.host, "cancel", flag, spec) == 0:
            self.cancelled.add(rule.row)

    def settle(self):
        """Until the app and the server agree on who is still there."""
        def same():
            for login in self.app.server.alive(self.host):
                # With this server, a shared login that has served a forward
                # notices a closed terminal only at its next packet.
                login.transport.send_ignore()
            return all(self.app.running(session) != shell.closed
                       for session, (_rules, _login, shell, _how) in self.terminals.items())

        wait_until(same, self.describe)
        for session in [key for key, item in self.terminals.items() if item[2].closed]:
            self.closed[session] = self.terminals.pop(session)
        if not self.app.server.alive(self.host):
            self.cancelled.clear()

    # -- what is true --------------------------------------------------------

    def _carrier(self, answer):
        """The login of this host that a tunnel's answer came through."""
        name = answer.partition(" ")[0]
        return next((login for login in self.app.server.logins
                     if login.name == name and login.user == self.host), None)

    def master(self):
        return self.listening if self.listening is not None and self.listening.alive else None

    def truth(self, rule, logins):
        """(whether it is on for terminals on *logins*, connections it has).

        None for a port that takes connections and does not serve them."""
        if rule.kind == "R":
            for login in logins:
                if login.alive and (sent_address(rule), rule.port) in login.remote:
                    assert reaches(login, rule, self.service), f"{rule} is granted but dead"
                    return True, None
            return False, None
        if rule in self.stuck:                    # finding out takes seconds
            return None, None
        # One cancelled beside the ssh that opened the login takes connections
        # and serves none; elsewhere no answer would be a surprise.
        end, answer = connect(rule, "probe", 1 if rule.row in self.cancelled else 60)
        if end is not None:
            end.close()
        if answer == SILENT:
            self.stuck.add(rule)
            return None, None
        carrier = self._carrier(answer)
        if carrier is not None:
            self.cancelled.discard(rule.row)
        if carrier is not None and rule.target:
            assert answer.split()[1] == rule.target.partition(":")[0], f"{rule} leads to {answer}"
        wait_until(lambda: all("probe" not in login.tunnels.values()
                               for login in self.app.server.logins))
        held = sum(row == rule.row and login in logins for row, _end, login in self.held)
        return carrier in logins, held

    def may_be_unknown(self, rule, asked, logins):
        """Why the checker may not know, or ""."""
        if rule.kind == "R":
            if not LINUX:
                return "ssh's log is followed on Linux only"
            # A shared login writes to the log of the terminal that opened it,
            # which nobody reads after that terminal has closed, and it names
            # no address for a terminal that joined.
            if self.persist is None:
                return ""
            ports = {item.row for item in asked if item.kind == "R" and item.port == rule.port}
            if len(ports) > 1:
                return "one port on two addresses"
            if any(how == "left" and rule in rules
                   for rules, _login, _shell, how in [*self.terminals.values(), *self.closed.values()]):
                return "refused, perhaps only because the shared login had it"
            if not any(how == "opened" and login is self.master()
                       for _rules, login, _shell, how in self.terminals.values()):
                return "the log of the shared login is gone"
            return ""
        if rule.row in self.cancelled:
            return "cancelled beside the ssh that opened the login"
        if WINDOWS and sum(rule in rules for rules, *_ in self.terminals.values()) > 1:
            return "several terminals listen there, and one of them is served"
        master = self.master()
        if master is not None and any(login is not master for login in logins):
            return "held by a terminal's own login beside a shared one"
        return ""

    # -- the comparison ------------------------------------------------------

    def wrong(self, *sessions):
        """What the checker gets wrong when asked about *sessions*, or ""."""
        open_ = [self.terminals[session] for session in sessions]
        master = self.master()
        logins = {login for _rules, login, _shell, _how in open_} | ({master} - {None})
        left = [item for session, item in self.closed.items()
                if master is not None and self.asked[session] is master]
        # Only ssh's log says that a terminal left the one before: elsewhere
        # its forwards may be reported as well, and then rightly.
        others = [] if LINUX or master is None else [
            item for item in self.closed.values() if item[3] == "left"]
        asked = {rule for item in [*open_, *left, *self.terminals.values()] for rule in item[0]}
        must = {rule for item in open_ for rule in item[0]}
        may = {rule for item in left for rule in item[0]}
        perhaps = {rule for item in others for rule in item[0]}

        rows = self.app.check(self.host, *sessions)
        problems = []
        for rule in must | may | perhaps:
            true, connections = self.truth(rule, logins)
            row = rows.pop(rule.row, None)
            if row is None:
                if rule in must or (rule in may and true):
                    problems.append(f"{rule.row} is missing (really {true})")
                continue
            state = row.state.value
            if row.configured != (rule in self.rules):
                problems.append(f"{rule.row} configured {row.configured}")
            if state == "unknown":
                if true is not None and not self.may_be_unknown(rule, asked, logins):
                    problems.append(f"{rule.row} is unknown (really {true})")
                continue
            if (state == "on") != bool(true):
                problems.append(f"{rule.row} is said to be {state} (really {true})")
            elif rule.kind != "R" and true is not None and row.connections != connections:
                problems.append(f"{rule.row} has {row.connections} connections (really {connections})")
        problems += [f"{row} is unexpected" for row in rows]
        return "; ".join(problems)

    def agree(self, *sessions):
        """ssh's log is read, and its sockets close, a moment later: so the
        answer may take that long, but it must become right."""
        last = [""]

        def right():
            last[0] = self.wrong(*sessions)
            return not last[0]

        wait_until(right, lambda: f"{last[0]}\n{self.describe()}", seconds=15, interval=0.1)

    def agree_everywhere(self):
        self.stuck.clear()
        for sessions in {(), tuple(self.terminals), *((key,) for key in self.terminals)}:
            self.agree(*sessions)

    def describe(self):
        return "\n".join(["steps:", *self.steps])


@pytest.fixture
def service():
    running = Service()
    yield running
    running.close()


def _rules(service):
    """One of each kind, among them one port on two addresses."""
    here = free_ports(3)
    to = f"127.0.0.1:{service.port}"
    return [
        Rule("L", "127.0.0.1", here[0], "one:80"),
        *([Rule("L", OTHER, here[0], "two:80")] if OTHER != "127.0.0.1" else []),
        Rule("L", "", here[1], "three:80"),
        Rule("D", "127.0.0.1", here[2]),
        Rule("R", "127.0.0.1", 9001, to),
        Rule("R", "127.0.0.2", 9001, to),
        Rule("R", "", 9002, to),
        Rule("R", "127.0.0.1", 9003),              # a proxy on the server
    ]


modes = pytest.mark.parametrize(
    "persist", [None, *(["no", "yes"] if SHARING else [])],
    ids=lambda value: {None: "alone"}.get(value, f"shared-{value}"))


# -- fixed cases --------------------------------------------------------------


@modes
def test_every_kind_of_forward_is_told_and_forgotten(app, service, persist):
    world = _World(app, service, persist)
    rules = _rules(service)
    world.configure(*rules)
    first = world.open()
    world.agree_everywhere()
    rows = app.check(world.host, first)
    assert {row.state.value for row in rows.values()} <= {"on", "unknown"}
    second = world.open()
    world.agree_everywhere()
    world.configure(*rules[:2])                   # the others are still on
    world.agree_everywhere()
    world.close(first)
    world.agree_everywhere()
    if second in world.terminals:
        world.close(second)
    world.agree_everywhere()


def test_one_port_on_two_addresses_only_one_of_which_works(app, service):
    if OTHER == "127.0.0.1":
        pytest.skip("no second address here")
    for number, host in enumerate(("127.0.0.1", OTHER)):
        port = free_ports(1)[0]
        taken = Service(host, port)
        try:
            world = _World(app, service, host=f"two{number}")
            world.configure(Rule("L", "127.0.0.1", port, "one:80"), Rule("L", OTHER, port, "two:80"))
            session = world.open()
            world.agree(session)
            states = {row[1]: item.state.value for row, item in app.check(world.host, session).items()}
            assert states.pop(host) == "off" and set(states.values()) == {"on"}
        finally:
            taken.close()


def test_what_the_server_refuses_is_off_also_beside_what_it_grants(app, service):
    app.server.refused.add(9009)
    to = f"127.0.0.1:{service.port}"
    for number, persist in enumerate([None, *(["no", "yes"] if SHARING else [])]):
        world = _World(app, service, persist, host=f"refused{number}")
        world.configure(Rule("R", "", 9010 + number, to), Rule("R", "", 9009, to))
        world.open()
        world.agree_everywhere()
        world.open()                              # leaves a shared login that refuses it one
        world.agree_everywhere()


@modes
def test_connections_are_counted_exactly(app, service, persist):
    world = _World(app, service, persist)
    one, two, proxy = (Rule("L", "127.0.0.1", port, f"to{port}:80") if index < 2
                       else Rule("D", "127.0.0.1", port)
                       for index, port in enumerate(free_ports(3)))
    world.configure(one, two, proxy)
    session = world.open()
    for held in (1, 5, 50):
        while len(world.held) < held:
            world.hold([one, two, proxy][len(world.held) % 3])
        world.agree(session)
    while world.held:
        world.release()
        if len(world.held) in (20, 3, 0):
            world.agree(session)


@pytest.mark.skipif(not SHARING, reason="no shared connections here")
def test_a_forward_cancelled_by_hand(app, service):
    """A local one is off, though what goes through it goes on. For a remote
    one OpenSSH logs nothing, so the checker keeps the server's first answer:
    a known limit, which this pins."""
    world = _World(app, service, "no")
    local = Rule("L", "127.0.0.1", free_ports(1)[0], "one:80")
    remote = Rule("R", "127.0.0.1", 9001, f"127.0.0.1:{service.port}")
    world.configure(local, remote)
    session = world.open()
    world.hold(local)
    world.agree(session)
    world.cancel(local)
    world.agree(session)
    row = app.check(world.host, session)[local.row]
    assert (row.state.value, row.connections) == ("off", 1)

    world.cancel(remote)
    wait_until(lambda: not world.master().remote)
    assert app.check(world.host, session)[remote.row].state.value == ("on" if LINUX else "unknown")


@modes
def test_a_login_that_dies_takes_its_forwards_along(app, service, persist):
    world = _World(app, service, persist)
    world.configure(*_rules(service))
    world.open()
    world.open()
    world.agree_everywhere()
    while app.server.alive(world.host):
        world.drop(app.server.alive(world.host)[0])
    assert not world.terminals
    assert app.check(world.host) == {}
    world.open()                                  # and it all comes back
    world.agree_everywhere()


@pytest.mark.skipif(not SHARING, reason="no shared connections here")
def test_what_a_terminal_left_on_a_shared_login_it_could_not_use(app, service):
    """ssh asks for its forwards one by one, and logs in by itself at the
    first refusal: what it was given before stays with the shared login."""
    app.server.refused.add(9009)
    world = _World(app, service, "no")
    world.configure()
    world.open()
    local = Rule("L", "127.0.0.1", free_ports(1)[0], "one:80")
    remote = Rule("R", "127.0.0.1", 9001, f"127.0.0.1:{service.port}")
    world.configure(local, remote, Rule("R", "", 9009, remote.target))
    second = world.open()
    assert world.terminals[second][3] == "left"
    world.agree_everywhere()
    world.close(second)
    # That the third was refused is in ssh's log, which only Linux follows.
    assert app.check(world.host).keys() - {("R", "", 9009)} == {local.row, remote.row}
    world.agree_everywhere()


@pytest.mark.skipif(not SHARING, reason="no shared connections here")
def test_a_later_shared_login_is_not_the_one_a_terminal_asked(app, service):
    app.server.refused.add(9009)
    world = _World(app, service, "no")
    world.configure()
    first = world.open()
    local = Rule("L", "127.0.0.1", free_ports(1)[0], "one:80")
    world.configure(local, Rule("R", "", 9009, f"127.0.0.1:{service.port}"))
    second = world.open()                         # logs in by itself
    world.close(first)                            # and that shared login ends
    third = world.open()                          # another begins, and has them
    world.agree_everywhere()
    world.close(second)
    assert world.terminals[third][1] is world.master()
    if LINUX:
        assert app.check(world.host) == {}        # asked about no open terminal
    world.agree_everywhere()


def test_a_changed_destination_is_not_what_is_configured(app, service):
    """The open forward still leads to the old one."""
    world = _World(app, service)
    port = free_ports(1)[0]
    world.configure(Rule("L", "127.0.0.1", port, "old:80"))
    session = world.open()
    world.agree(session)
    world.configure(Rule("L", "127.0.0.1", port, "new:80"))
    world.agree(session)                          # traffic went to "old"
    (row,) = app.check(world.host, session).values()
    assert (row.state.value, row.configured) == ("on", False)


# -- random sequences ---------------------------------------------------------


@modes
@pytest.mark.parametrize("seed", SEEDS)
def test_random_sequences(app, service, persist, seed):
    chance = random.Random(f"{seed}-{persist}")
    world = _World(app, service, persist)
    world.steps.append(f"seed {seed}, sharing {persist}")
    app.server.refused.add(9009)
    to = f"127.0.0.1:{service.port}"
    taken = Service()
    rules = [*_rules(service), Rule("L", "127.0.0.1", taken.port, "nobody:80"), Rule("R", "", 9009, to)]
    try:
        world.configure(*chance.sample(rules, 5))
        for _step in range(18):
            logins = app.server.alive(world.host)
            local = [rule for rule in world.rules if rule.kind != "R"]
            steps = {"edit": 2, "open": 4 if len(world.terminals) < 4 else 0,
                     "close": 3 if world.terminals else 0, "drop": 1 if logins else 0,
                     "hold": 3 if logins and local else 0, "release": 2 if world.held else 0,
                     "cancel": 1 if world.master() and local else 0}
            step = chance.choices(list(steps), list(steps.values()))[0]
            if step == "edit":
                world.configure(*chance.sample(rules, chance.randint(1, len(rules))))
            elif step == "open":
                world.open()
            elif step == "close":
                world.close(chance.choice(sorted(world.terminals)))
            elif step == "drop":
                world.drop(chance.choice(logins))
            elif step == "release":
                world.release(chance.randrange(len(world.held)))
            else:
                getattr(world, step)(chance.choice(local))
            world.held = [item for item in world.held if not _over(item[1])]
            world.agree_everywhere()
    finally:
        taken.close()
        for _row, end, _login in world.held:
            end.close()


def _over(end) -> bool:
    """Whether the other side has closed this connection."""
    end.setblocking(False)
    try:
        return end.recv(1) == b""
    except (BlockingIOError, InterruptedError):
        return False
    except OSError:
        return True
