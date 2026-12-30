"""Daemon-owned bounded one-shot SSH broadcast execution.

This module is deliberately GTK-free.  It accepts saved connection ids and
always delegates SSH construction/authentication to ConnectionLaunchProvider.
"""

from __future__ import annotations

import logging
import queue
import selectors
import sys
import os
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
from typing import Callable, Dict, Optional, Tuple

from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.models.broadcast import (
    HostCommandFailureCode,
    BroadcastCommandRequest,
    BroadcastCommandSummary,
    HostCommandResult,
    HostCommandState,
)
from sshpilot.api.models.common import ClientId, ConnectionId
from sshpilot.api.models.interactions import ExecutionInteractionMode
from sshpilot.api.models.operations import (
    OperationId,
    OperationKind,
    OperationState,
    ServiceFailure,
)
from sshpilot.daemon.operation_runtime import OperationCancelled, OperationHandle, OperationRuntime
from sshpilot.daemon.probe_channel import REMOTE_SHELL, ProbeChannels
from sshpilot.daemon.ssh_launch import (
    IO_CONVERSATION,
    RemoteCommandLaunch,
    SshLauncher,
)
from sshpilot.ssh_multiplex import multiplexing_available

logger = logging.getLogger(__name__)

_CHUNK_BYTES = 16_384
#: Kept of the log of one login check.
_LOGIN_LOG_BYTES = 65_536
_TERMINATION_GRACE = 1.0


def _pipes_need_threads() -> bool:
    """Windows selectors cannot wait on pipes (tests patch this, not ``sys``)."""
    return sys.platform == "win32"


class NativeSshCommandRunner:
    """Own a native child and drain both output pipes with bounded retention."""

    def run(
        self,
        argv,
        environment,
        policy,
        *,
        cancel_event,
        on_process=None,
        on_output=None,
        input_data=None,
    ):
        process = subprocess.Popen(
            tuple(argv),
            env=dict(environment),
            shell=False,
            stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE if policy.capture_stdout else subprocess.DEVNULL,
            stderr=subprocess.PIPE if policy.capture_stderr else subprocess.DEVNULL,
            bufsize=0,
        )
        if on_process:
            on_process(process)
        if input_data is not None and process.stdin is not None:
            try:
                process.stdin.write(bytes(input_data))
                process.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        if _pipes_need_threads():
            # selectors only wait on sockets on Windows: registering a pipe
            # fails, so read each pipe on its own thread instead.
            return self._run_threaded(process, policy, cancel_event, on_process, on_output)
        selector = selectors.DefaultSelector()
        retained = {"stdout": bytearray(), "stderr": bytearray()}
        truncated = False
        for name in ("stdout", "stderr"):
            pipe = getattr(process, name)
            if pipe is not None:
                selector.register(pipe, selectors.EVENT_READ, name)
        started = time.monotonic()
        timed_out = False
        try:
            # Wait for the Popen child to exit while draining ready output.
            # After exit, non-blocking-drain remaining buffered bytes, then
            # close any still-open pipes — do not wait for EOF.
            # ControlPersist's background [mux] master can inherit the capture
            # write ends (especially with -v), so EOF never arrives even though
            # the command child is done.
            while process.poll() is None:
                if cancel_event.is_set():
                    self._stop(process)
                    raise OperationCancelled()
                if policy.timeout_seconds is not None and time.monotonic() - started >= float(
                    policy.timeout_seconds
                ):
                    timed_out = True
                    self._stop(process)
                truncated = self._drain_ready(
                    selector,
                    retained,
                    truncated,
                    policy,
                    on_output,
                    timeout=0.05,
                )
            while selector.get_map():
                ready = selector.select(0)
                if not ready:
                    break
                truncated = self._consume_ready(
                    selector, retained, truncated, policy, on_output, ready
                )
            self._close_remaining_pipes(selector)
            exit_code = process.wait()
        finally:
            selector.close()
            if process.poll() is None:
                self._stop(process)
            process.wait()
            if on_process:
                on_process(None)
        return (
            exit_code,
            retained["stdout"].decode("utf-8", "replace"),
            retained["stderr"].decode("utf-8", "replace"),
            truncated,
            timed_out,
        )

    def _run_threaded(self, process, policy, cancel_event, on_process, on_output):
        """The Windows variant of :meth:`run`'s select loop."""
        chunks: "queue.Queue[Tuple[str, bytes]]" = queue.Queue()

        def _pump(name, pipe):
            try:
                while True:
                    chunk = pipe.read(_CHUNK_BYTES)
                    if not chunk:
                        break
                    chunks.put((name, chunk))
            except (OSError, ValueError):
                pass

        pipes = [(name, getattr(process, name)) for name in ("stdout", "stderr")]
        readers = [
            threading.Thread(target=_pump, args=(name, pipe), daemon=True,
                             name=f"sshpilot-broadcast-{name}")
            for name, pipe in pipes
            if pipe is not None
        ]
        for reader in readers:
            reader.start()
        retained = {"stdout": bytearray(), "stderr": bytearray()}
        truncated = False
        timed_out = False
        started = time.monotonic()

        def _take(chunk_name, chunk, truncated):
            room = policy.output_limit_bytes - sum(len(value) for value in retained.values())
            if on_output and room > 0:
                on_output(chunk_name, chunk[:room].decode("utf-8", "replace"))
            if room > 0:
                retained[chunk_name].extend(chunk[:room])
            return truncated or len(chunk) > max(room, 0)

        try:
            while process.poll() is None:
                if cancel_event.is_set():
                    self._stop(process)
                    raise OperationCancelled()
                if policy.timeout_seconds is not None and time.monotonic() - started >= float(
                    policy.timeout_seconds
                ):
                    timed_out = True
                    self._stop(process)
                try:
                    name, chunk = chunks.get(timeout=0.05)
                except queue.Empty:
                    continue
                truncated = _take(name, chunk, truncated)
            # After exit, collect what the readers still deliver, briefly: a
            # pipe inherited by a lingering grandchild may never reach EOF.
            for reader in readers:
                reader.join(timeout=0.5)
            while True:
                try:
                    name, chunk = chunks.get_nowait()
                except queue.Empty:
                    break
                truncated = _take(name, chunk, truncated)
            for _name, pipe in pipes:
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            exit_code = process.wait()
        finally:
            if process.poll() is None:
                self._stop(process)
            process.wait()
            if on_process:
                on_process(None)
        return (
            exit_code,
            retained["stdout"].decode("utf-8", "replace"),
            retained["stderr"].decode("utf-8", "replace"),
            truncated,
            timed_out,
        )

    @classmethod
    def _drain_ready(cls, selector, retained, truncated, policy, on_output, *, timeout):
        ready = selector.select(timeout)
        if not ready:
            return truncated
        return cls._consume_ready(
            selector, retained, truncated, policy, on_output, ready
        )

    @staticmethod
    def _consume_ready(selector, retained, truncated, policy, on_output, ready):
        for key, _ in ready:
            chunk = key.fileobj.read(_CHUNK_BYTES)
            if not chunk:
                selector.unregister(key.fileobj)
                key.fileobj.close()
                continue
            room = policy.output_limit_bytes - sum(
                len(value) for value in retained.values()
            )
            # Streamed only as far as it is kept: every chunk was broadcast to
            # every client, and a host flooding output overflowed their
            # queues and disconnected them all.
            if on_output and room > 0:
                on_output(key.data, chunk[:room].decode("utf-8", "replace"))
            if room > 0:
                retained[key.data].extend(chunk[:room])
            if len(chunk) > max(room, 0):
                truncated = True
        return truncated

    @staticmethod
    def _close_remaining_pipes(selector) -> None:
        for key in list(selector.get_map().values()):
            try:
                selector.unregister(key.fileobj)
            except KeyError:
                pass
            try:
                key.fileobj.close()
            except OSError:
                pass

    @staticmethod
    def _stop(process) -> None:
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=_TERMINATION_GRACE)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


class BroadcastCommandService:
    """Coordinate one parent operation and deterministic per-host results."""

    def __init__(
        self,
        operation_runtime: OperationRuntime,
        launch_provider,
        *,
        interaction_broker,
        runner=None,
        terminal_retention: int = 128,
        output_publisher: Optional[Callable[[OperationId, ConnectionId, str, str], None]] = None,
    ):
        if interaction_broker is None:
            raise ValueError("broadcast execution requires an interaction broker")
        if type(terminal_retention) is not int or terminal_retention < 0:
            raise ValueError("terminal_retention must be non-negative")
        self._operations = operation_runtime
        self._launch_provider = launch_provider
        self._interaction_broker = interaction_broker
        # Every OpenSSH child this service starts -- and therefore every Host
        # Info probe and every exec-mode backup transfer, which delegate here
        # -- goes through the one choke point.
        self._launcher = SshLauncher(launch_provider, interaction_broker)
        self._runner = runner or NativeSshCommandRunner()
        # Commands that ask for a shared login where OpenSSH cannot share one.
        self._channels = ProbeChannels()
        self._output_publisher = output_publisher
        self._lock = threading.RLock()
        self._targets: Dict[OperationId, list[HostCommandResult]] = {}
        self._cancels: Dict[OperationId, threading.Event] = {}
        self._processes: Dict[OperationId, set[object]] = {}
        self._entered: set[OperationId] = set()
        self._terminal_records: OrderedDict[OperationId, None] = OrderedDict()
        self._terminal_retention = terminal_retention

    def start(
        self,
        request: BroadcastCommandRequest,
        *,
        owner_client_id: ClientId,
        input_data=None,
    ) -> BroadcastCommandSummary:
        if type(request) is not BroadcastCommandRequest:
            raise SshPilotError(
                ErrorCode.INVALID_REQUEST, "A broadcast command request is required"
            )
        initial = [
            HostCommandResult(cid, HostCommandState.PENDING) for cid in request.connection_ids
        ]
        operation_id_box = []

        def body(handle: OperationHandle) -> str:
            operation_id_box.append(handle.operation_id)
            return self._execute(handle, request, input_data)

        summary = self._operations.start_operation(
            OperationKind.BROADCAST_COMMAND,
            body,
            owner_client_id=owner_client_id,
            message="Broadcast command queued",
        )
        with self._lock:
            self._targets[summary.operation_id] = initial
            self._cancels[summary.operation_id] = threading.Event()
            self._processes[summary.operation_id] = set()
        return BroadcastCommandSummary(summary, tuple(initial))

    def get(self, operation_id: OperationId, *, client_id: ClientId) -> BroadcastCommandSummary:
        operation = self._operations.get_operation(operation_id)
        if (
            operation.owner_client_id != client_id
            or operation.kind is not OperationKind.BROADCAST_COMMAND
        ):
            raise SshPilotError(
                ErrorCode.OPERATION_NOT_FOUND, "The requested broadcast does not exist"
            )
        with self._lock:
            targets = tuple(self._targets.get(operation_id, ()))
        return BroadcastCommandSummary(operation, targets)

    def cancel(self, operation_id: OperationId, *, client_id: ClientId) -> BroadcastCommandSummary:
        current = self.get(operation_id, client_id=client_id)
        with self._lock:
            event = self._cancels.get(operation_id)
            if event:
                event.set()
        # Target workers own terminate -> grace -> kill -> reap.  The request
        # dispatcher must never wait serially on every running SSH process.
        operation = self._operations.cancel_operation(operation_id)
        if operation.state is OperationState.CANCELLED:
            with self._lock:
                if operation_id not in self._entered:
                    self._targets[operation_id] = [
                        replace(target, state=HostCommandState.CANCELLED)
                        if target.state is HostCommandState.PENDING
                        else target
                        for target in self._targets.get(operation_id, ())
                    ]
                    self._remember_terminal_locked(operation_id)
                    current = BroadcastCommandSummary(
                        operation, tuple(self._targets.get(operation_id, ()))
                    )
        return BroadcastCommandSummary(operation, current.targets)

    def close_shared_logins(self, *, final: bool = False) -> None:
        """End the logins kept open where no multiplex master can be held.

        With ``final`` (shutdown) no new one is opened afterwards.
        """

        self._channels.close_all(final=final)

    def _execute(self, handle: OperationHandle, request: BroadcastCommandRequest, input_data=None) -> str:
        operation_id = handle.operation_id
        authenticated = False
        with self._lock:
            self._entered.add(operation_id)
        # start_operation can schedule immediately, before start() records the DTOs.
        while operation_id not in self._targets:
            time.sleep(0.001)
        cancel = self._cancels[operation_id]
        handle.set_cancel_hook(cancel.set)
        pending = iter(enumerate(request.connection_ids))
        futures = {}
        try:
            # One scope per operation, not per host: the frontend binds a
            # single interaction presenter to this operation id, and a prompt
            # from any target must reach it.
            with self._launcher.open(
                scope_id=operation_id
            ) as scope, ThreadPoolExecutor(
                max_workers=request.policy.concurrency_limit,
                thread_name_prefix="sshpilot-broadcast",
            ) as pool:
                while True:
                    while not cancel.is_set() and len(futures) < request.policy.concurrency_limit:
                        try:
                            index, connection_id = next(pending)
                        except StopIteration:
                            break
                        self._set(
                            operation_id,
                            index,
                            HostCommandResult(connection_id, HostCommandState.RUNNING),
                        )
                        futures[
                            pool.submit(
                                self._run_target,
                                operation_id,
                                connection_id,
                                request,
                                cancel,
                                input_data,
                                scope,
                            )
                        ] = index
                    if not futures:
                        break
                    done, _ = wait(futures, return_when=FIRST_COMPLETED, timeout=0.05)
                    for future in done:
                        index = futures.pop(future)
                        try:
                            result = future.result()
                        except OperationCancelled:
                            result = HostCommandResult(
                                request.connection_ids[index], HostCommandState.CANCELLED
                            )
                        self._set(operation_id, index, result)
                        terminal = sum(
                            item.state
                            in (
                                HostCommandState.SUCCEEDED,
                                HostCommandState.FAILED,
                                HostCommandState.CANCELLED,
                            )
                            for item in self._targets[operation_id]
                        )
                        handle.report(
                            "Broadcast command running",
                            terminal / len(request.connection_ids),
                        )
                    if cancel.is_set() and not futures:
                        break
                if cancel.is_set():
                    with self._lock:
                        for index, item in enumerate(self._targets[operation_id]):
                            if item.state in (
                                HostCommandState.PENDING,
                                HostCommandState.RUNNING,
                            ):
                                self._targets[operation_id][index] = replace(
                                    item, state=HostCommandState.CANCELLED
                                )
                    raise OperationCancelled()
                with self._lock:
                    results = tuple(self._targets[operation_id])
                    authenticated = any(
                        item.state is HostCommandState.SUCCEEDED for item in results
                    )
                if authenticated:
                    # The scope commits remembered credentials before tearing
                    # down; getting that order wrong discards them.
                    scope.authenticated()
        finally:
            self._remember_terminal(operation_id)
            if isinstance(input_data, bytearray):
                input_data[:] = b"\0" * len(input_data)
                input_data.clear()
        handle.set_result({"targets": [self._result_wire(item) for item in results]})
        if any(item.state is HostCommandState.FAILED for item in results):
            raise SshPilotError(
                ErrorCode.REMOTE_COMMAND_FAILED, "One or more broadcast targets failed"
            )
        return "Broadcast command completed"

    def _remote_identity(self, connection_id) -> tuple:
        """Best-effort ``(hostname, username, port)`` for prompt display."""

        resolve = getattr(self._launch_provider, "remote_identity", None)
        if callable(resolve):
            try:
                hostname, username, port = resolve(connection_id)
                return str(hostname or connection_id), str(username or ""), int(port)
            except Exception:
                logger.debug(
                    "Could not resolve broadcast target identity", exc_info=True
                )
        return str(connection_id), "", 22

    def _stored_secrets_may_prompt(self) -> bool:
        ask = getattr(self._launch_provider, "stored_secrets_may_prompt", None)
        return bool(ask()) if callable(ask) else False

    def _run_target(
        self, operation_id, connection_id, request, cancel, input_data, scope
    ):
        if request.policy.login_check is None:
            return self._run_command(
                operation_id, connection_id, request, cancel, input_data, scope
            )
        # Private (0700) and gone with the check.
        with tempfile.TemporaryDirectory(
            prefix="sshpilot-login-", ignore_cleanup_errors=True
        ) as folder:
            log = os.path.join(folder, "login")
            result = self._run_command(
                operation_id, connection_id, request, cancel, input_data, scope,
                login_log=log,
            )
            try:
                with open(log, "rb") as handle:
                    text = handle.read(_LOGIN_LOG_BYTES).decode("utf-8", "replace")
            except OSError:
                text = ""       # ssh did not get as far as opening it
        return replace(result, login_log=text)

    def _run_command(
        self, operation_id, connection_id, request, cancel, input_data, scope,
        *, login_log="",
    ):
        try:
            # The connection id is a nickname, not an address, and this argv
            # ends with the remote command rather than the target, so neither
            # the caller's id nor the broker's argv fallback yields a usable
            # identity. Ask the launch provider for the real one: an empty
            # username makes a prompt read "unknown@host" and makes the
            # stored-secret lookup miss, so the user is asked for a password
            # the keyring already holds.
            hostname, username, port = self._remote_identity(connection_id)
            # Host Info's background samples: never a prompt, so never a key
            # waiting for a touch or a password manager asking for its PIN.
            background = (
                request.policy.require_master
                and request.policy.interaction_mode
                is ExecutionInteractionMode.AUTOFILL_ONLY
            )

            def prepare(remote_command):
                options = {}
                if background and self._stored_secrets_may_prompt():
                    options["allow_stored_secrets"] = False
                if not request.policy.use_saved_password:
                    options["allow_stored_password"] = False
                return scope.prepare(
                    RemoteCommandLaunch(
                        remote_command=remote_command,
                        require_master=request.policy.require_master,
                        background=background,
                        login_check=(
                            request.policy.login_check.value
                            if request.policy.login_check is not None else ""
                        ),
                        login_log=login_log,
                    ),
                    connection_id=connection_id,
                    hostname=hostname,
                    username=username,
                    port=port,
                    interaction_mode=request.policy.interaction_mode,
                    **options,
                )

            if (
                request.policy.require_master
                and not request.policy.slow
                and input_data is None
                and not multiplexing_available()
            ):
                # The login outlives this operation; its prompts do not, as
                # they belong to the operation that opened it.
                outcome = self._channels.run(
                    connection_id,
                    (hostname, username, port),
                    request.command,
                    request.policy,
                    cancel_event=cancel,
                    background=background,
                    open_process=lambda: prepare(REMOTE_SHELL).spawn(IO_CONVERSATION),
                )
                outcome = self._apply_output_policy(request.policy, outcome)
                for stream, text in (("stdout", outcome[1]), ("stderr", outcome[2])):
                    if text and self._output_publisher:
                        self._output_publisher(operation_id, connection_id, stream, text)
                return self._target_result(connection_id, outcome)
            prepared = prepare(request.command)
            argv, environment = prepared.argv, prepared.environment
            owned_process = [None]

            def process_changed(process):
                with self._lock:
                    bucket = self._processes[operation_id]
                    if process is None:
                        if owned_process[0] is not None:
                            bucket.discard(owned_process[0])
                    else:
                        owned_process[0] = process
                        bucket.add(process)
                # The runner owns the select loop and therefore the Popen, but
                # ownership of the child belongs to the scope: this is the
                # record that survives a daemon that had to be killed.
                if process is not None:
                    scope.adopt(process)

            def output(stream, text):
                if self._output_publisher:
                    self._output_publisher(operation_id, connection_id, stream, text)

            runner_kwargs = {
                "cancel_event": cancel,
                "on_process": process_changed,
                "on_output": output,
            }
            if input_data is not None:
                runner_kwargs["input_data"] = input_data
            return self._target_result(
                connection_id,
                self._runner.run(argv, environment, request.policy, **runner_kwargs),
            )
        except OperationCancelled:
            raise
        except SshPilotError as exc:
            return HostCommandResult(
                connection_id,
                HostCommandState.FAILED,
                failure=ServiceFailure(
                    HostCommandFailureCode.PRE_CONNECT_FAILED.value
                    if (exc.details or {}).get("code")
                    == HostCommandFailureCode.PRE_CONNECT_FAILED.value
                    else exc.code.value,
                    exc.message,
                ),
            )
        except Exception:
            return HostCommandResult(
                connection_id,
                HostCommandState.FAILED,
                failure=ServiceFailure(
                    HostCommandFailureCode.LAUNCH_FAILED.value, "The remote command could not be started"
                ),
            )

    @staticmethod
    def _apply_output_policy(policy, outcome):
        """What the one-shot runner would keep of a kept login's answer.

        Uncaptured streams are dropped, and both streams share one limit.
        """

        code, stdout, stderr, truncated, timed_out = outcome
        stdout = stdout if policy.capture_stdout else ""
        stderr = stderr if policy.capture_stderr else ""
        room = policy.output_limit_bytes
        kept = []
        for text in (stdout, stderr):
            data = text.encode("utf-8")
            if len(data) > room:
                truncated = True
                data = data[:room]
            room -= len(data)
            kept.append(data.decode("utf-8", "ignore"))
        return code, kept[0], kept[1], truncated, timed_out

    @staticmethod
    def _target_result(connection_id, outcome) -> HostCommandResult:
        code, stdout, stderr, truncated, timed_out = outcome
        failure = None
        if timed_out:
            failure = ServiceFailure(HostCommandFailureCode.TIMED_OUT.value, "The remote command timed out")
        elif code != 0:
            failure = ServiceFailure(
                HostCommandFailureCode.NONZERO_EXIT.value, "The remote command exited unsuccessfully"
            )
        return HostCommandResult(
            connection_id,
            HostCommandState.SUCCEEDED if failure is None else HostCommandState.FAILED,
            code,
            stdout,
            stderr,
            truncated,
            failure,
        )

    def _set(self, operation_id, index, result):
        with self._lock:
            self._targets[operation_id][index] = result

    def _remember_terminal(self, operation_id: OperationId) -> None:
        """Bound retained target output alongside OperationRuntime retention."""
        with self._lock:
            self._remember_terminal_locked(operation_id)

    def _remember_terminal_locked(self, operation_id: OperationId) -> None:
        """Record terminal retention while ``self._lock`` is held."""
        self._terminal_records.pop(operation_id, None)
        self._terminal_records[operation_id] = None
        while len(self._terminal_records) > self._terminal_retention:
            expired, _ = self._terminal_records.popitem(last=False)
            self._targets.pop(expired, None)
            self._cancels.pop(expired, None)
            self._processes.pop(expired, None)
            self._entered.discard(expired)

    @staticmethod
    def _result_wire(result):
        return {
            "connection_id": result.connection_id,
            "state": result.state.value,
            "exit_code": result.exit_code,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "truncated": result.truncated,
            "failure": None
            if result.failure is None
            else {"code": result.failure.code, "message": result.failure.message},
        }
