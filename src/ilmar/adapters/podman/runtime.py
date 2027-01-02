# SPDX-License-Identifier: Apache-2.0
"""Rootless Podman as an Ilmar ``ContainerRuntime``.

This adapter maps the provider-neutral sandbox profile of ADR-0011 onto
``podman`` command-line options. ADR-0014 records the mapping decisions. In
short, every sandbox:

* runs on **rootless** Podman (checked; rootful Podman is refused), as a
  non-root user (``--userns=keep-id:uid=…`` plus ``--user``), with all
  capabilities dropped, ``no-new-privileges`` and the default seccomp profile;
* has a read-only root filesystem (``--read-only --read-only-tmpfs=false``)
  with tmpfs only at ``/tmp`` and the home directory;
* has process, memory and CPU limits;
* mounts exactly one host directory, the workspace, and only after
  :func:`ilmar.core.mounts.authorize_mount` has confirmed it is the recorded
  directory. After the start, the identity of the mounted directory is checked
  again from the host through ``/proc/<pid>/root``. On a mismatch the
  container is removed;
* gets an environment built only from ``ContainerSpec.env`` and ``HOME``. Host
  and proxy variables are never inherited (``--env-host=false``,
  ``--http-proxy=false``), and values travel in a private ``--env-file``, not
  on the command line;
* has network ``none`` (only loopback, no routes, no Podman-managed
  ``/etc/hosts``). Under ``ALLOWLIST`` (ADR-0015) it sits alone on its own
  ``--internal`` network without DNS, IPv6 or hosts entries, whose only other
  member is an egress proxy sidecar (:mod:`egress_proxy`) that allows
  ``CONNECT <listed-host>:443`` only; ``HTTPS_PROXY`` points at it.
  Under ``GATEWAY`` (ADR-0037) the same private network holds a model
  gateway sidecar (:mod:`model_gateway`) instead: the sandbox reaches the
  model only through it, with a per-sandbox throwaway token, and never holds
  the real key, which goes to the sidecar alone.
  ``UNRESTRICTED`` is refused unless the runtime was constructed with
  ``allow_unrestricted_network=True`` (a trusted or development deployment),
  and is then logged as a warning.
  ``ALLOWLIST`` arrives with the filtering proxy (ADR-0011 §5).

The ``podman`` process itself runs with a minimal environment
(:data:`PODMAN_ENVIRONMENT`), so no coordinator secret is visible to it.

Operations act on the full 64-hex container ID, never on a name. Replacing or
removing a container first checks its ownership labels (ADR-0012).

Removal is confirmed by inspecting the ID afterwards. If a container that had
to go (after a command timeout, or to be replaced) cannot be confirmed gone,
``ContainmentError`` is raised and its workspace is *quarantined*: no later
``start`` mounts that workspace until removal is confirmed (ADR-0014).
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO, Any, Protocol

from ilmar.adapters.podman import egress_proxy, gateway_admission, model_gateway
from ilmar.core.layout import WorkspaceLayout
from ilmar.core.mounts import authorize_mount
from ilmar.domain.budget import ModelSpend
from ilmar.domain.errors import (
    ContainmentError,
    OwnershipConflictError,
    PolicyViolationError,
    ProviderError,
)
from ilmar.domain.workspace import (
    STANDARDS_MOUNT,
    STOP_POLL_SECONDS,
    CommandResult,
    ContainerHandle,
    ContainerInfo,
    ContainerSpec,
    DirectoryIdentity,
    ModelAccess,
    NetworkPolicy,
    ResourceLimits,
    ResourceOwner,
    SandboxPart,
    StopSignal,
    StreamVerdict,
)
from ilmar.ports.container_runtime import StreamConsumer

_LOG = logging.getLogger(__name__)

_CONTAINER_ID = re.compile(r"^[0-9a-f]{64}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
_UNSAFE_IN_MOUNT = re.compile(r"[,=\s]")

LABEL_MANAGED = "io.ilmar.managed"
LABEL_INSTANCE = "io.ilmar.owner.instance"
LABEL_EXECUTION = "io.ilmar.owner.execution"
LABEL_ATTEMPT = "io.ilmar.owner.attempt"
LABEL_TOKEN = "io.ilmar.owner.token"  # noqa: S105 - a label key, not a secret
LABEL_ROLE = "io.ilmar.role"
LABEL_GATEWAY = "io.ilmar.model-gateway"
"""Marks an egress sidecar that is a model gateway, whose log is its spend record."""
ROLE_SANDBOX = "sandbox"
ROLE_EGRESS_PROXY = "egress-proxy"
ROLE_EGRESS_NETWORK = "egress-network"
EGRESS_PROXY_SUFFIX = "-egress"
EGRESS_NETWORK_SUFFIX = "-net"
_PROXY_SCRIPT = "/ilmar-egress-proxy.py"
_GATEWAY_SCRIPT = "/ilmar-model-gateway.py"
_GATEWAY_ADMISSION = "/ilmar-gateway-admission.py"
_GATEWAY_RUN = "/run/ilmar-gateway"
_GATEWAY_KEY_FIFO = _GATEWAY_RUN + "/key"
_KEY_WRITER = (
    "import os, sys\n"
    "fd = os.open(sys.argv[1], os.O_WRONLY | os.O_NOFOLLOW)\n"
    "data = sys.stdin.buffer.read()\n"
    "while data:\n"
    "    data = data[os.write(fd, data):]\n"
    "os.close(fd)\n"
)
"""Copies standard input into the gateway's FIFO; the key passes only through pipes."""
_MAX_ALLOWLIST_NAME = 120

PODMAN_ENVIRONMENT = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "DBUS_SESSION_BUS_ADDRESS",
    "CONTAINERS_CONF",
    "CONTAINERS_STORAGE_CONF",
    "CONTAINERS_REGISTRIES_CONF",
)
"""The only variables of the coordinator's environment the ``podman`` process sees."""

TIMED_OUT_EXIT_CODE = -9
_DEFAULT_HOME = PurePosixPath("/home/ilmar")
_CONTAINER_TMP = "/tmp"  # noqa: S108 - a path inside the sandbox, not on the host
_CONTROL_TIMEOUT = 120.0
_STOP_CONFIRM = 10.0
"""How long a killed agent container may take to be seen stopped (ADR-0039)."""


@dataclass(frozen=True, slots=True)
class Completed:
    """The outcome of one ``podman`` invocation."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    cancelled: bool = False  # a stop signal killed it (ADR-0025 §2)
    stalled: bool = False  # no progress for the idle timeout (ADR-0035 §3)
    rejected: bool = False  # the stdout consumer found a violation (ADR-0035 §4)


ENV_LOADER = (
    'while IFS= read -r line && [ -n "$line" ]; do export "$line" || exit 125; done; exec "$@"'
)
"""Reads ``NAME=value`` lines from stdin up to an empty line, exports each, then runs
the command. Values are expanded, never re-parsed: no quoting or eval is involved."""


def env_stream(env: Mapping[str, str]) -> bytes:
    """The loader's input. Names and single-line values are checked by the caller."""
    return ("".join(f"{key}={value}\n" for key, value in env.items()) + "\n").encode()


class Executor(Protocol):
    """Runs ``argv`` with exactly ``env`` and a timeout in seconds.

    ``pass_fds`` are inherited by the child under the same numbers: how values
    reach ``--env-file /dev/fd/N`` without a file on disk. ``stdin`` is written
    to the child's standard input, which is then closed (``None``: no input).
    A ``stop`` signal, once set, ends the command exactly as its timeout does
    and reports ``cancelled``. A ``stdout_consumer`` takes standard output
    instead of the capture, and ``idle_timeout`` applies to its progress
    verdicts (ADR-0035): see :func:`subprocess_executor`.
    """

    def __call__(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        timeout: float,
        *,
        pass_fds: Sequence[int] = (),
        stdin: bytes | None = None,
        stop: StopSignal | None = None,
        stdout_consumer: StreamConsumer | None = None,
        idle_timeout: float | None = None,
    ) -> Completed: ...


MountProbe = Callable[[int, PurePosixPath], DirectoryIdentity]
"""Identity of ``path`` as seen inside the mount namespace of process ``pid``."""


OUTPUT_LIMIT_BYTES = 8 * 1024 * 1024
"""Bytes kept per stream of one ``podman`` invocation; the rest is drained and dropped.

Sandboxed commands control their output. Without a bound, a command that
prints without end within its timeout would exhaust the coordinator's memory.
"""


STREAM_HEAD_BYTES = 256 * 1024
STREAM_TAIL_BYTES = 64 * 1024
"""Standard error kept beside a stdout consumer: its first and last bytes only
(ADR-0035 §4), for a one-line diagnostic."""


class _Capture:
    """Reads one pipe to its end, keeping at most ``limit`` bytes from its start
    and, with ``tail``, the last ``tail`` bytes too."""

    def __init__(self, stream: IO[bytes], limit: int, tail: int = 0) -> None:
        self.kept = bytearray()
        self.last = bytearray()
        self.dropped = 0
        self._stream = stream
        self._limit = limit
        self._tail = tail
        self.thread = threading.Thread(target=self._drain, daemon=True)
        self.thread.start()

    def _drain(self) -> None:
        read = getattr(self._stream, "read1", self._stream.read)
        while chunk := read(65536):
            room = max(0, self._limit - len(self.kept))
            self.kept += chunk[:room]
            rest = chunk[room:]
            if self._tail and rest:
                self.last += rest
                excess = len(self.last) - self._tail
                if excess > 0:
                    del self.last[:excess]
                    self.dropped += excess
            else:
                self.dropped += len(rest)

    def text(self) -> str:
        note = (
            f"\n[ilmar: {self.dropped} further bytes of output discarded]\n" if self.dropped else ""
        )
        if self.last:
            return _decode(bytes(self.kept)) + note + _decode(bytes(self.last))
        return _decode(bytes(self.kept)) + note


class _Consumed:
    """Reads standard output to its end into a stream consumer (ADR-0035 §4).

    Keeps no output. Records when the consumer last saw progress and whether it
    found a violation; the waiting thread reads both. After a violation the rest
    is drained and dropped, so the command never blocks on a full pipe.
    """

    def __init__(self, stream: IO[bytes], consumer: StreamConsumer) -> None:
        self._stream = stream
        self._consumer = consumer
        self.last_progress = time.monotonic()
        self.violation = False
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._drain, daemon=True)
        self.thread.start()

    def _drain(self) -> None:
        read = getattr(self._stream, "read1", self._stream.read)
        try:
            while chunk := read(65536):
                if not self.violation:
                    self._note(self._consumer.feed(chunk))
            if not self.violation:
                self._note(self._consumer.close())
        except BaseException as error:  # noqa: BLE001 - kept: reported when the command ends
            self.error = error
            self.violation = True
            with contextlib.suppress(OSError, ValueError):
                while read(65536):
                    pass

    def _note(self, verdict: StreamVerdict) -> None:
        if verdict is StreamVerdict.PROGRESS:
            self.last_progress = time.monotonic()
        elif verdict is StreamVerdict.VIOLATION:
            self.violation = True

    def text(self) -> str:
        return ""


def subprocess_executor(
    argv: Sequence[str],
    env: Mapping[str, str],
    timeout: float,
    *,
    pass_fds: Sequence[int] = (),
    stdin: bytes | None = None,
    stop: StopSignal | None = None,
    stdout_consumer: StreamConsumer | None = None,
    idle_timeout: float | None = None,
    output_limit: int = OUTPUT_LIMIT_BYTES,
) -> Completed:
    """Run a command in its own process group; on timeout, once ``stop`` is set, on
    a consumer's violation or after ``idle_timeout`` without progress, kill the
    whole group, and only that group (ADR-0025 §2, ADR-0035).

    Each output stream keeps at most ``output_limit`` bytes. Output is still
    read to the end, so the command never blocks on a full pipe. With a
    ``stdout_consumer``, standard output goes to it and none is kept, and
    standard error keeps only its first and last bytes. ``stop``, the consumer's
    verdicts and the idle timer are looked at every ``STOP_POLL_SECONDS``.
    """
    if idle_timeout is not None and stdout_consumer is None:
        raise ValueError("an idle timeout needs a stdout consumer")
    process = _spawn(argv, env, stdin, pass_fds)
    out_reader, err_reader = _start_readers(process, argv, output_limit, stdout_consumer)
    captures = (out_reader, err_reader)
    _write_stdin(process, stdin)
    ended = _wait(process, captures, time.monotonic() + timeout, stop, idle_timeout)
    if ended == "done" and isinstance(out_reader, _Consumed) and out_reader.violation:
        ended = "rejected"  # found at the stream's end; the command already exited
    if ended != "done":
        _end_group(process, captures)
    _close_streams(process)
    out, err = (capture.text() for capture in captures)
    _raise_if_consumer_failed(argv, out_reader)
    return _completed_for(ended, out, err, process.returncode)


def _spawn(
    argv: Sequence[str],
    env: Mapping[str, str],
    stdin: bytes | None,
    pass_fds: Sequence[int],
) -> subprocess.Popen[bytes]:
    try:
        return subprocess.Popen(  # noqa: S603 - argv is built by this adapter
            list(argv),
            env=dict(env),
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            pass_fds=tuple(pass_fds),
        )
    except OSError as error:
        raise ProviderError(f"cannot run {argv[0]}: {error.strerror}") from None


def _start_readers(
    process: subprocess.Popen[bytes],
    argv: Sequence[str],
    output_limit: int,
    stdout_consumer: StreamConsumer | None,
) -> tuple[_Capture | _Consumed, _Capture]:
    """Start reading both output streams; the readers run until the streams end."""
    if process.stdout is None or process.stderr is None:  # pragma: no cover - PIPE was requested
        raise ProviderError(f"cannot read the output of {argv[0]}")
    out_reader: _Capture | _Consumed = (
        _Capture(process.stdout, output_limit)
        if stdout_consumer is None
        else _Consumed(process.stdout, stdout_consumer)
    )
    err_reader = (
        _Capture(process.stderr, output_limit)
        if stdout_consumer is None
        else _Capture(process.stderr, STREAM_HEAD_BYTES, tail=STREAM_TAIL_BYTES)
    )
    return out_reader, err_reader


def _write_stdin(process: subprocess.Popen[bytes], stdin: bytes | None) -> None:
    if stdin is not None and process.stdin is not None:
        with contextlib.suppress(BrokenPipeError):  # the command may not read it all
            process.stdin.write(stdin)
        with contextlib.suppress(BrokenPipeError):
            process.stdin.close()


def _end_group(
    process: subprocess.Popen[bytes],
    captures: tuple[_Capture | _Consumed, _Capture],
) -> None:
    """Kill the command's process group and wait for its readers to finish."""
    # The process group is this executor's own (start_new_session): its
    # leader's pid is the group id, so no other process is ever signalled.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=10)
    for capture in captures:
        capture.thread.join(10)


def _close_streams(process: subprocess.Popen[bytes]) -> None:
    for stream in (process.stdout, process.stderr):
        if stream is not None:  # always set: both were requested as pipes
            with contextlib.suppress(OSError):
                stream.close()


def _raise_if_consumer_failed(argv: Sequence[str], out_reader: _Capture | _Consumed) -> None:
    if isinstance(out_reader, _Consumed) and out_reader.error is not None:
        raise ProviderError(  # the consumer failed: fail closed, never as a result
            f"the output consumer of {argv[0]} failed: {type(out_reader.error).__name__}"
        ) from None


def _completed_for(ended: str, out: str, err: str, returncode: int) -> Completed:
    """Turn the way the command ended into the executor's result."""
    if ended == "stopped":
        return Completed(TIMED_OUT_EXIT_CODE, out, err, cancelled=True)
    if ended == "timed-out":
        return Completed(TIMED_OUT_EXIT_CODE, out, err, timed_out=True)
    if ended == "stalled":
        return Completed(TIMED_OUT_EXIT_CODE, out, err, stalled=True)
    if ended == "rejected":
        return Completed(TIMED_OUT_EXIT_CODE, out, err, rejected=True)
    return Completed(returncode, out, err)


def _check_run_arguments(
    argv: Sequence[str],
    timeout_seconds: float,
    idle_timeout_seconds: float | None,
    stdout_consumer: StreamConsumer | None,
) -> None:
    if not argv:
        raise ValueError("argv must not be empty")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if idle_timeout_seconds is not None and (stdout_consumer is None or idle_timeout_seconds <= 0):
        raise ValueError("idle_timeout_seconds must be positive and needs a stdout consumer")


def _check_name_fits_policy(name: str, policy: str) -> None:
    if len(name) > _MAX_ALLOWLIST_NAME:
        raise ValueError(f"container name too long for {policy}: {name}")


def _streaming_arguments(
    stdout_consumer: StreamConsumer | None,
    idle_timeout_seconds: float | None,
) -> dict[str, Any]:
    # Only passed when used, so executors that predate ADR-0035 keep working.
    if stdout_consumer is None:
        return {}
    return {"stdout_consumer": stdout_consumer, "idle_timeout": idle_timeout_seconds}


def _wait(
    process: subprocess.Popen[bytes],
    captures: tuple[_Capture | _Consumed, _Capture],
    deadline: float,
    stop: StopSignal | None,
    idle_timeout: float | None = None,
) -> str:
    """Wait until the command ended and released its pipes ("done"), the deadline
    passed ("timed-out"), ``stop`` was set ("stopped"), the stdout consumer found
    a violation ("rejected") or saw no progress for ``idle_timeout`` ("stalled").
    A leftover process that still holds a pipe keeps the command running."""
    consumed = captures[0] if isinstance(captures[0], _Consumed) else None
    while True:
        if stop is not None and stop.is_set():
            return "stopped"
        if consumed is not None and consumed.violation and consumed.thread.is_alive():
            return "rejected"
        now = time.monotonic()
        if (
            consumed is not None
            and idle_timeout is not None
            and now - consumed.last_progress >= idle_timeout
        ):
            return "stalled"
        remaining = deadline - now
        if remaining <= 0:
            return "timed-out"
        polled = stop is not None or consumed is not None
        step = min(remaining, STOP_POLL_SECONDS) if polled else remaining
        if process.poll() is None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=step)
            continue
        alive = [capture for capture in captures if capture.thread.is_alive()]
        if not alive:
            return "done"
        alive[0].thread.join(step)


def proc_root_identity(pid: int, path: PurePosixPath) -> DirectoryIdentity:
    """Stat ``path`` inside the container through ``/proc/<pid>/root`` without following it."""
    info = os.lstat(f"/proc/{pid}/root{path}")
    if not stat.S_ISDIR(info.st_mode):
        raise OwnershipConflictError(f"{path} in the container is not a directory")
    return DirectoryIdentity(info.st_dev, info.st_ino)


@dataclass(frozen=True, slots=True)
class _Cleanup:
    """One removal still owed before a workspace may be mounted again."""

    kind: str  # "container" (ref is its ID) or "egress" (ref is the sandbox name)
    ref: str
    name: str
    owner: ResourceOwner | None = None

    @classmethod
    def egress(cls, spec: ContainerSpec) -> _Cleanup:
        return cls("egress", spec.name, spec.name, spec.owner)


@dataclass(frozen=True, slots=True)
class EgressSettings:
    """How ``ALLOWLIST`` sandboxes reach their listed hosts (ADR-0015).

    ``proxy_image`` must provide ``python3`` (3.11 or later); the proxy code is
    mounted read-only from this package. ``egress_network`` is the Podman
    network the proxy uses to reach the outside. ``extra_hosts`` pins hostnames
    to addresses in the proxy's ``/etc/hosts`` (for example a private LLM
    gateway); it never widens the allow-list.
    """

    proxy_image: str
    egress_network: str = "podman"
    proxy_port: int = 3128
    ready_timeout: float = 20.0
    extra_hosts: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _IMAGE.match(self.proxy_image):
            raise ValueError(f"invalid proxy image reference: {self.proxy_image!r}")
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", self.egress_network):
            raise ValueError(f"invalid network name: {self.egress_network!r}")
        if not 1024 <= self.proxy_port <= 65535:
            raise ValueError("proxy_port must be an unprivileged port")
        pinned = {}
        for host, address in self.extra_hosts.items():
            name = egress_proxy.hostname(host)
            if name is None:
                raise ValueError(f"extra_hosts: not a hostname: {host!r}")
            pinned[name] = str(ipaddress.ip_address(address))
        object.__setattr__(self, "extra_hosts", pinned)


@dataclass(frozen=True, slots=True)
class GatewaySettings:
    """How ``GATEWAY`` sandboxes reach the model (ADR-0037 §1).

    ``image`` must provide ``python3`` (3.11 or later); the gateway code is
    mounted read-only from this package. ``key`` is the real model credential:
    it reaches only the sidecar, on the standard input of a ``podman exec`` into
    a FIFO in the sidecar's tmpfs, and never exists in a file, a command line,
    an environment, a log or ``repr``. ``upstream`` is the provider;
    ``allow_plain_http_upstream`` exists for tests with a stand-in provider.
    ``extra_hosts`` pins hostnames in the sidecar's ``/etc/hosts``.

    ``policy`` (JSON) is the spending policy the sidecar enforces
    (``gateway_admission``, ADR-0037 §2): there is no gateway without it. Each
    attempt's budget comes with its ``ContainerSpec`` (P5 part 2b).
    ``drain_seconds`` is how long a closing gateway waits for requests in
    flight; ``settle_timeout``, longer, bounds how long ``model_spend`` waits
    for the gateway's final record (ADR-0039).
    """

    image: str
    key: str = field(repr=False)
    policy: str
    upstream: str = "https://api.anthropic.com"
    egress_network: str = "podman"
    port: int = 8080
    max_request_bytes: int = 4 * 1024 * 1024
    max_in_flight: int = 4
    ready_timeout: float = 20.0
    drain_seconds: float = 20.0
    settle_timeout: float = 30.0
    allow_plain_http_upstream: bool = False
    extra_hosts: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._check_image_key_and_upstream()
        self._check_network_port_and_limits()
        gateway_admission.policy_from_json(self.policy)  # refuse a bad policy here
        object.__setattr__(self, "extra_hosts", self._pinned_extra_hosts())

    def _check_image_key_and_upstream(self) -> None:
        if not _IMAGE.match(self.image):
            raise ValueError(f"invalid gateway image reference: {self.image!r}")
        if not self.key or any(c in self.key for c in "\r\n\0"):
            raise ValueError("the gateway key must be one non-empty line")
        model_gateway.Upstream.parse(self.upstream, allow_plain_http=self.allow_plain_http_upstream)

    def _check_network_port_and_limits(self) -> None:
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", self.egress_network):
            raise ValueError(f"invalid network name: {self.egress_network!r}")
        if not 1024 <= self.port <= 65535:
            raise ValueError("port must be an unprivileged port")
        if self.max_request_bytes < 1 or self.max_in_flight < 1:
            raise ValueError("gateway limits must be positive")
        if not 0 < self.drain_seconds < self.settle_timeout:
            raise ValueError("drain_seconds must be positive and shorter than settle_timeout")

    def _pinned_extra_hosts(self) -> dict[str, str]:
        pinned: dict[str, str] = {}
        for host, address in self.extra_hosts.items():
            name = egress_proxy.hostname(host)
            if name is None:
                raise ValueError(f"extra_hosts: not a hostname: {host!r}")
            pinned[name] = str(ipaddress.ip_address(address))
        return pinned


def _check_standards_folder(folder: Path | None) -> None:
    """Refuse a standards folder that cannot be mounted, before anything is started
    (ADR-0056 §4). Its path is checked the same way as the other mounts."""
    if folder is None:
        return
    if _UNSAFE_IN_MOUNT.search(str(folder)):
        raise ProviderError(f"standards folder path not usable in a mount option: {folder}")
    if not folder.is_dir():
        raise ProviderError(f"standards folder is not an existing folder: {folder}")


def _standards_arguments(spec: ContainerSpec) -> list[str]:
    """``--mount`` for the standards folder, always read-only: the sandbox reads Ilmar's
    rules and cannot change them (ADR-0056 §4)."""
    if spec.standards_folder is None:
        return []
    mount = f"type=bind,source={spec.standards_folder},destination={STANDARDS_MOUNT},ro=true"
    return ["--mount", mount]


def _lifetime_arguments(spec: ContainerSpec) -> list[str]:
    """``--timeout``: conmon, the per-container monitor, kills the container this
    many seconds after it starts, whether or not Ilmar is still running
    (ADR-0029 §1, [R21]). Rounded up to whole seconds."""
    if spec.lifetime_seconds is None:
        return []
    return [f"--timeout={math.ceil(spec.lifetime_seconds)}"]


@dataclass(frozen=True, slots=True)
class SandboxProfile:
    """Deployment settings of the ADR-0011 profile that ``ContainerSpec`` leaves open."""

    uid: int = 1000
    gid: int = 1000
    home: PurePosixPath = _DEFAULT_HOME
    tmpfs_mb: int = 1024
    default_limits: ResourceLimits = field(
        default_factory=lambda: ResourceLimits(cpus=2.0, memory_mb=4096, max_processes=1024)
    )
    init: bool = True
    keepalive: tuple[str, ...] = ("sleep", "1000000000")

    def __post_init__(self) -> None:
        if self.uid < 1 or self.gid < 1:
            raise ValueError("the sandbox user must not be root (uid and gid >= 1)")
        if not self.home.is_absolute() or str(self.home) in {"/", _CONTAINER_TMP}:
            raise ValueError("home must be an absolute directory other than / and /tmp")
        if self.tmpfs_mb < 1:
            raise ValueError("tmpfs_mb must be positive")
        if not self.keepalive:
            raise ValueError("keepalive must name a long-running command")


class PodmanRuntime:
    """``ContainerRuntime`` backed by the rootless ``podman`` command line."""

    def __init__(
        self,
        *,
        layout: WorkspaceLayout,
        podman: str = "podman",
        name: str = "podman",
        profile: SandboxProfile | None = None,
        environ: Mapping[str, str] | None = None,
        executor: Executor = subprocess_executor,
        mount_probe: MountProbe = proc_root_identity,
        clock: Callable[[], float] = time.monotonic,
        allow_unrestricted_network: bool = False,
        egress: EgressSettings | None = None,
        gateway: GatewaySettings | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._layout = layout
        self._podman = podman
        self._name = name
        self._profile = profile or SandboxProfile()
        source = os.environ if environ is None else environ
        self._environ = {key: source[key] for key in PODMAN_ENVIRONMENT if key in source}
        self._executor = executor
        self._mount_probe = mount_probe
        self._clock = clock
        self._rootless_checked = False
        self._gateway = gateway
        self._routes: dict[str, ModelAccess] = {}  # GATEWAY sandboxes, by container id
        self._allow_unrestricted = allow_unrestricted_network
        self._egress = egress
        self._sleep = sleep
        # Workspace identity -> resources that must be confirmed gone before the
        # workspace may be mounted again (ADR-0014, ADR-0015).
        self._obligations: dict[DirectoryIdentity, set[_Cleanup]] = {}
        self._mounted: dict[str, DirectoryIdentity] = {}

    @property
    def name(self) -> str:
        return self._name

    # -- ContainerRuntime ------------------------------------------------

    def start(self, spec: ContainerSpec) -> ContainerHandle:
        self._require_rootless()
        self._check_network(spec)
        env = self._container_env(spec.env)
        self._check_image_and_workspace(spec)
        _check_standards_folder(spec.standards_folder)
        self._release_quarantine(spec.workspace_identity, spec.name)
        self._remove_previous_sandbox(spec)
        network_args = self._network_arguments(spec.network, spec.name)
        route, proxy_env = self._start_network(spec)
        env |= proxy_env
        container_id = self._run_sandbox(spec, env, network_args)
        try:
            self._verify_mount(container_id, spec)
        except BaseException:
            self._remove_sandbox(container_id, spec.name)
            raise
        if route is not None:
            self._routes[container_id] = route
        return ContainerHandle(runtime=self._name, id=container_id, name=spec.name)

    def _check_image_and_workspace(self, spec: ContainerSpec) -> None:
        if not _IMAGE.match(spec.image):
            raise ValueError(f"invalid image reference: {spec.image!r}")
        if _UNSAFE_IN_MOUNT.search(str(spec.host_workspace)):
            raise ValueError(f"workspace path not usable in a mount option: {spec.host_workspace}")

    def _remove_previous_sandbox(self, spec: ContainerSpec) -> None:
        existing = self.find(spec.name)
        if existing is not None:
            if existing.owner != spec.owner:
                raise OwnershipConflictError(f"container {spec.name} is owned by someone else")
            self._remove_sandbox(existing.handle.id, spec.name)
        else:  # leftovers of a crashed start
            self._discharge(spec.workspace_identity, [_Cleanup.egress(spec)], spec.name)

    def _start_network(self, spec: ContainerSpec) -> tuple[ModelAccess | None, dict[str, str]]:
        """Start the sidecar for the network policy; return its route and proxy variables."""
        if spec.network is NetworkPolicy.ALLOWLIST:
            try:
                proxy_url = self._start_egress(spec)
            except BaseException:
                self._discharge(spec.workspace_identity, [_Cleanup.egress(spec)], spec.name)
                raise
            return None, {"HTTPS_PROXY": proxy_url, "https_proxy": proxy_url}
        if spec.network is NetworkPolicy.GATEWAY:
            try:
                return self._start_gateway(spec), {}
            except BaseException:
                self._discharge(spec.workspace_identity, [_Cleanup.egress(spec)], spec.name)
                raise
        return None, {}

    def _run_sandbox(
        self, spec: ContainerSpec, env: Mapping[str, str], network_args: list[str]
    ) -> str:
        try:
            # Immediately before the mount: the actual directory, not just the path.
            authorize_mount(self._layout, spec.host_workspace, spec.workspace_identity)
            with self._env_file(env) as (env_file, fds):
                started = self._podman_call(
                    self._run_arguments(spec, env_file, network_args), pass_fds=fds
                )
            self._expect_success(started, "run")
        except BaseException:
            self._discharge(spec.workspace_identity, [_Cleanup.egress(spec)], spec.name)
            raise
        container_id = started.stdout.strip().splitlines()[-1] if started.stdout.strip() else ""
        if not _CONTAINER_ID.match(container_id):
            self._discharge(spec.workspace_identity, [_Cleanup.egress(spec)], spec.name)
            raise ProviderError("podman run did not report a container ID")
        self._mounted[container_id] = spec.workspace_identity
        return container_id

    def model_access(self, handle: ContainerHandle) -> ModelAccess | None:
        return self._routes.get(handle.id)

    def _gateway_of(self, name: str, owner: ResourceOwner) -> ContainerInfo | None:
        """The gateway sidecar of sandbox ``name``, checked: owned by ``owner`` and
        labelled as a gateway. ``None`` if there is none."""
        info = self.find(name + EGRESS_PROXY_SUFFIX)
        if info is None:
            return None
        details = self._inspect(info.handle.id)
        labels = ((details or {}).get("Config") or {}).get("Labels") or {}
        if details is None:
            return None
        if info.owner != owner:
            raise OwnershipConflictError(f"{info.handle.name} is not owned by the recorded attempt")
        if labels.get(LABEL_GATEWAY) != "true":
            raise ProviderError(f"{info.handle.name} is not a model gateway")
        return info

    def _agent_stopped(self, name: str, owner: ResourceOwner) -> bool:
        """Whether sandbox ``name``'s own container is gone or not running."""
        info = self.find(name)
        if info is None:
            return True
        if info.owner != owner:
            raise OwnershipConflictError(f"container {name} is not owned by the recorded attempt")
        return not self._running(info.handle.id)

    def close_model_gateway(self, name: str, *, owner: ResourceOwner) -> bool:
        """See the port. Works from durable data, like ``remove_owned``."""
        agent = self.find(name)
        gateway = self._gateway_of(name, owner)
        if agent is not None:
            if agent.owner != owner:
                raise OwnershipConflictError(
                    f"container {name} is not owned by the recorded attempt"
                )
            # Killed, not removed: the agent can send nothing more, and its sandbox
            # (with the gateway's record) stays until the spend is settled.
            self._podman_call(["kill", agent.handle.id])
            deadline = self._clock() + _STOP_CONFIRM
            while self._running(agent.handle.id):
                if self._clock() >= deadline:
                    raise ContainmentError(
                        f"container {name} could not be confirmed stopped",
                        container_id=agent.handle.id, name=name,
                    )  # fmt: skip
                self._sleep(0.2)
        if gateway is None:
            return False
        if self._running(gateway.handle.id):
            done = self._podman_call(["kill", "--signal", "USR1", gateway.handle.id])
            if done.returncode != 0 and self._running(gateway.handle.id):
                self._expect_success(done, "kill --signal USR1 (model gateway)")
        return True

    def model_spend(self, name: str, *, owner: ResourceOwner) -> ModelSpend:
        if self._gateway is None:
            raise ProviderError("this runtime has no model gateway")
        if not self._agent_stopped(name, owner):
            raise ProviderError(f"the agent of {name} is still running")
        info = self._gateway_of(name, owner)
        if info is None:
            raise ProviderError(f"no model gateway of this sandbox to read: {name}")
        deadline = self._clock() + self._gateway.settle_timeout
        while True:
            done = self._podman_call(["logs", info.handle.id])
            self._expect_success(done, "logs")
            lines = (done.stdout + "\n" + done.stderr).splitlines()
            try:
                found = model_gateway.parse_spend([line.strip() for line in lines])
            except ValueError as error:
                raise ProviderError(f"the gateway's record is not trusted: {error}") from error
            if found["closed"]:
                break
            if self._clock() >= deadline or not self._running(info.handle.id):
                raise ProviderError("the gateway wrote no final record: it may be incomplete")
            self._sleep(0.5)
        return ModelSpend(
            requests=found["requests"], charged_micros=found["charged"],
            unsettled_micros=found["unsettled"], overrun_micros=found["overrun"],
            uncertain=found["uncertain"], from_bill=found["from_bill"],
            smallest_margin=found["smallest_margin"],
        )  # fmt: skip

    def find(self, name: str) -> ContainerInfo | None:
        listed = self._podman_call(
            [
                "ps",
                "--all",
                "--no-trunc",
                "--filter",
                f"name=^{re.escape(name)}$",
                "--format",
                "json",
            ]
        )
        self._expect_success(listed, "ps")
        matches = [
            entry for entry in _json_list(listed.stdout, "ps") if name in (entry.get("Names") or [])
        ]
        if not matches:
            return None
        if len(matches) > 1:
            raise ProviderError(f"more than one container is named {name}")
        container_id = str(matches[0].get("Id", ""))
        details = self._inspect(container_id) if _CONTAINER_ID.match(container_id) else None
        if details is None:
            return None  # removed in between
        handle = ContainerHandle(runtime=self._name, id=container_id, name=name)
        return ContainerInfo(
            handle=handle,
            owner=_owner(details),
            running=bool(details.get("State", {}).get("Running")),
        )

    def run(
        self,
        handle: ContainerHandle,
        argv: Sequence[str],
        *,
        timeout_seconds: float,
        env: Mapping[str, str] | None = None,
        stop: StopSignal | None = None,
        idle_timeout_seconds: float | None = None,
        stdout_consumer: StreamConsumer | None = None,
    ) -> CommandResult:
        container_id = self._container_id(handle)
        _check_run_arguments(argv, timeout_seconds, idle_timeout_seconds, stdout_consumer)
        command_env = self._container_env(env or {}, with_home=False)
        if not self._running(container_id):
            raise ProviderError(f"container is not running: {handle.name}")
        if stop is not None and stop.is_set():
            # Stopped before it started: nothing runs, the sandbox goes as on a stop.
            self._remove_ended_sandbox(container_id, handle.name)
            return CommandResult(TIMED_OUT_EXIT_CODE, "", "", 0.0, cancelled=True)

        began = self._clock()
        done = self._exec_command(
            container_id,
            argv,
            command_env,
            timeout_seconds,
            stop,
            _streaming_arguments(stdout_consumer, idle_timeout_seconds),
        )
        duration = max(0.0, self._clock() - began)
        if done.timed_out or done.cancelled or done.stalled or done.rejected:
            return self._finish_ended_command(handle, container_id, done, duration)
        if done.returncode == 125 and not self._running(container_id):
            raise ProviderError(f"container stopped while running a command: {handle.name}")
        return CommandResult(done.returncode, done.stdout, done.stderr, duration)

    def _exec_command(
        self,
        container_id: str,
        argv: Sequence[str],
        command_env: Mapping[str, str],
        timeout_seconds: float,
        stop: StopSignal | None,
        streaming: dict[str, Any],
    ) -> Completed:
        if command_env:
            # Never `podman exec --env`/`--env-file`: Podman records an exec
            # session's environment in its state database on disk (found on real
            # Podman, review of PR #50). The values go through the command's
            # stdin instead, which Podman streams and never records, and a POSIX
            # sh loader exports them before exec-ing the command.
            return self._executor(
                [self._podman, "exec", "--interactive", container_id,
                 "/bin/sh", "-c", ENV_LOADER, "ilmar-env", *argv],
                self._environ,
                timeout_seconds,
                stdin=env_stream(command_env),
                stop=stop,
                **streaming,
            )  # fmt: skip
        return self._executor(
            [self._podman, "exec", container_id, *argv],
            self._environ,
            timeout_seconds,
            stop=stop,
            **streaming,
        )

    def _finish_ended_command(
        self,
        handle: ContainerHandle,
        container_id: str,
        done: Completed,
        duration: float,
    ) -> CommandResult:
        # Processes the command started may still run; nothing may keep
        # writing to the workspace, so the whole container goes (ADR-0014).
        # A stop, a stall and a rejected stream are handled exactly as a
        # timeout (ADR-0025 §2, ADR-0035). If removal cannot be confirmed,
        # ContainmentError propagates.
        self._remove_ended_sandbox(container_id, handle.name)
        return CommandResult(
            TIMED_OUT_EXIT_CODE,
            done.stdout,
            done.stderr,
            duration,
            timed_out=done.timed_out,
            cancelled=done.cancelled,
            stalled=done.stalled,
            rejected=done.rejected,
        )

    def is_running(self, handle: ContainerHandle) -> bool:
        return self._running(self._container_id(handle))

    def stop(self, handle: ContainerHandle, *, owner: ResourceOwner) -> None:
        container_id = self._container_id(handle)
        details = self._inspect(container_id)
        if details is None:
            return
        if _owner(details) != owner:
            raise OwnershipConflictError(f"container {handle.name} is owned by someone else")
        self._remove_sandbox(container_id, handle.name)

    def sandbox_parts(self, name: str) -> tuple[SandboxPart, ...]:
        """See the port: read from labels, so a restarted process can tell."""
        parts: list[SandboxPart] = []
        for kind, part in (("container", name), ("sidecar", name + EGRESS_PROXY_SUFFIX)):
            found = self.find(part)
            if found is not None:
                parts.append(SandboxPart(kind, part, found.owner))
        network = name + EGRESS_NETWORK_SUFFIX
        if self._podman_call(["network", "exists", network]).returncode == 0:
            labels = self._network(network).get("labels") or {}
            parts.append(SandboxPart("network", network, _owner({"Config": {"Labels": labels}})))
        return tuple(parts)

    def remove_owned(self, name: str, *, owner: ResourceOwner) -> bool:
        """See the port. Needs no in-memory state: labels identify the owner."""
        container, proxy = self._find_sandbox_parts(name)
        network = name + EGRESS_NETWORK_SUFFIX
        record = self._existing_network(network)
        # Ownership is checked for everything before anything is removed.
        self._check_owners(name, owner, container, proxy, record)
        if container is not None:
            self._remove(container.handle.id, name)
            self._mounted.pop(container.handle.id, None)
            self._routes.pop(container.handle.id, None)
        if proxy is not None:
            self._remove(proxy.handle.id, proxy.handle.name)
        if record is not None:
            self._remove_network(network, record[1], name, container)
        self._forget_obligations(name)
        return container is not None or proxy is not None or record is not None

    def _find_sandbox_parts(self, name: str) -> tuple[ContainerInfo | None, ContainerInfo | None]:
        try:
            container = self.find(name)
            proxy = self.find(name + EGRESS_PROXY_SUFFIX)
        except ProviderError as error:
            if "more than one" in str(error):
                raise OwnershipConflictError(f"{name} is ambiguous: {error}") from None
            raise
        return container, proxy

    def _existing_network(self, network: str) -> tuple[ResourceOwner | None, str] | None:
        """Return the owner and ID of the network, or None when it does not exist."""
        if self._podman_call(["network", "exists", network]).returncode != 0:
            return None
        details = self._network(network)
        labels = details.get("labels") or {}
        owner = _owner({"Config": {"Labels": labels}})
        # Removed by the ID read together with its labels, never by name: a
        # network replaced in between is someone else's and is left alone.
        network_id = str(details.get("id") or "")
        if not _CONTAINER_ID.match(network_id):
            raise OwnershipConflictError(f"{network} has no verifiable ID")
        return owner, network_id

    def _check_owners(
        self,
        name: str,
        owner: ResourceOwner,
        container: ContainerInfo | None,
        proxy: ContainerInfo | None,
        record: tuple[ResourceOwner | None, str] | None,
    ) -> None:
        for found, what in ((container, name), (proxy, name + EGRESS_PROXY_SUFFIX)):
            if found is not None and found.owner != owner:
                raise OwnershipConflictError(f"{what} is not owned by the recorded execution")
        if record is not None and record[0] != owner:
            network = name + EGRESS_NETWORK_SUFFIX
            raise OwnershipConflictError(f"{network} is not owned by the recorded execution")

    def _remove_network(
        self, network: str, network_id: str, name: str, container: ContainerInfo | None
    ) -> None:
        removed = self._podman_call(["network", "rm", network_id])
        if self._podman_call(["network", "exists", network_id]).returncode == 0:
            detail = removed.stderr.strip().splitlines()[-1:] or [f"exit {removed.returncode}"]
            raise ContainmentError(
                f"network {network} could not be confirmed removed: {detail[0][:200]}",
                container_id=container.handle.id if container else "",
                name=name,
            )

    def _forget_obligations(self, name: str) -> None:
        for workspace, owed in list(self._obligations.items()):  # nothing is owed any more
            owed.difference_update({c for c in owed if c.name == name})
            if not owed:
                self._obligations.pop(workspace, None)

    # -- podman arguments --------------------------------------------------

    def _run_arguments(
        self, spec: ContainerSpec, env_file: str | None, network_args: Sequence[str]
    ) -> list[str]:
        profile = self._profile
        limits = _merge_limits(spec.limits, profile.default_limits)
        workdir = spec.container_workdir
        args = [
            "run",
            "--detach",
            "--name",
            spec.name,
            "--pull=never",
            f"--userns=keep-id:uid={profile.uid},gid={profile.gid}",
            "--user",
            f"{profile.uid}:{profile.gid}",
            "--cap-drop=all",
            "--security-opt=no-new-privileges",
            "--read-only",
            "--read-only-tmpfs=false",
            "--tmpfs",
            f"{_CONTAINER_TMP}:rw,nosuid,nodev,mode=1777,size={profile.tmpfs_mb}m",
            "--tmpfs",
            f"{profile.home}:rw,nosuid,nodev,mode=1777,size={profile.tmpfs_mb}m",
            "--env-host=false",
            "--http-proxy=false",
            "--workdir",
            str(workdir),
            "--mount",
            f"type=bind,source={spec.host_workspace},destination={workdir}",
            "--log-driver=none",
            "--hostname=sandbox",
        ]
        if env_file:
            args += ["--env-file", env_file]
        args += network_args
        if limits.max_processes is not None:
            args += ["--pids-limit", str(limits.max_processes)]
        if limits.memory_mb is not None:
            args += ["--memory", f"{limits.memory_mb}m"]
        if limits.cpus is not None:
            args += ["--cpus", f"{limits.cpus:g}"]
        if profile.init:
            args.append("--init")
        args += self._sealed_arguments(spec, workdir)
        args += _lifetime_arguments(spec)
        args += _standards_arguments(spec)
        for key, value in (_owner_labels(spec.owner) | {LABEL_ROLE: ROLE_SANDBOX}).items():
            args += ["--label", f"{key}={value}"]
        return [*args, spec.image, *profile.keepalive]

    @staticmethod
    def _network_arguments(network: NetworkPolicy, name: str) -> list[str]:
        # Podman's default containers.conf allows unprivileged ICMP sockets for
        # group 0 (ping_group_range "0 0"); disable them entirely.
        no_icmp = ["--sysctl", "net.ipv4.ping_group_range=1 0"]
        if network is NetworkPolicy.NONE:
            return ["--network=none", "--no-hosts", *no_icmp]
        if network in (NetworkPolicy.ALLOWLIST, NetworkPolicy.GATEWAY):
            return [
                "--network",
                name + EGRESS_NETWORK_SUFFIX,
                "--dns=none",
                "--no-hosts",
                "--sysctl",
                "net.ipv6.conf.all.disable_ipv6=1",
                "--sysctl",
                "net.ipv6.conf.default.disable_ipv6=1",
                *no_icmp,
            ]
        return []  # UNRESTRICTED: Podman's default network (opted in)

    def _sealed_arguments(self, spec: ContainerSpec, workdir: PurePosixPath) -> list[str]:
        """ADR-0036: one tmpfs mount per sealed path. A mount point can be neither
        removed nor renamed from inside, and a read-only one cannot be written;
        the user has no capability to unmount it. Whatever was at the path stays
        on the host, hidden."""
        args: list[str] = []
        for sealed in spec.sealed_paths:
            target = self._sealed_target(sealed.path, workdir)
            # notmpcopyup: Podman would otherwise copy what is at the path (for
            # example the repository's .claude/settings.json) into the tmpfs.
            options = (
                f"rw,nosuid,nodev,notmpcopyup,mode=1777,size={self._profile.tmpfs_mb}m"
                if sealed.writable
                else "ro,nosuid,nodev,noexec,notmpcopyup,mode=0555,size=64k"
            )
            args += ["--tmpfs", f"{target}:{options}"]
        return args

    def _sealed_target(self, path: str, workdir: PurePosixPath) -> PurePosixPath:
        if path.startswith("~/"):
            target = self._profile.home / path[2:]
        elif path.startswith("/"):
            target = PurePosixPath(path)
        else:
            target = workdir / path
        if target in {
            PurePosixPath("/"),
            workdir,
            self._profile.home,
            PurePosixPath(_CONTAINER_TMP),
        }:
            raise ProviderError(f"cannot seal {path!r}: it is a directory the sandbox needs")
        return target

    def _container_env(self, env: Mapping[str, str], *, with_home: bool = True) -> dict[str, str]:
        result = {"HOME": str(self._profile.home)} if with_home else {}
        for key, value in env.items():
            if not _ENV_NAME.match(key):
                raise ValueError(f"invalid environment variable name: {key!r}")
            if "\n" in value or "\r" in value or "\0" in value:
                raise ValueError(f"environment variable {key} must be a single line")
            result[key] = value
        return result

    def _check_network(self, spec: ContainerSpec) -> None:
        network = spec.network
        if network is NetworkPolicy.ALLOWLIST:
            if self._egress is None:
                raise ProviderError("ALLOWLIST needs EgressSettings for this runtime")
            _check_name_fits_policy(spec.name, "ALLOWLIST")
        elif network is NetworkPolicy.GATEWAY:
            if self._gateway is None:
                raise ProviderError("GATEWAY needs GatewaySettings for this runtime")
            _check_name_fits_policy(spec.name, "GATEWAY")
        elif network is NetworkPolicy.UNRESTRICTED:
            self._check_unrestricted_allowed()
        elif network is not NetworkPolicy.NONE:
            raise ProviderError(f"network policy {network.value} is not supported yet")

    def _check_unrestricted_allowed(self) -> None:
        if not self._allow_unrestricted:
            raise PolicyViolationError(
                "unrestricted network access is not permitted by this deployment "
                "(PodmanRuntime(allow_unrestricted_network=True) is a trusted opt-in)"
            )
        _LOG.warning("starting a sandbox with UNRESTRICTED network access (ADR-0011)")

    # -- podman calls ------------------------------------------------------

    def _podman_call(self, args: Sequence[str], *, pass_fds: Sequence[int] = ()) -> Completed:
        done = self._executor(
            [self._podman, *args], self._environ, _CONTROL_TIMEOUT, pass_fds=pass_fds
        )
        if done.timed_out:
            raise ProviderError(f"podman {args[0]} timed out")
        return done

    def _require_rootless(self) -> None:
        if self._rootless_checked:
            return
        info = self._podman_call(["info", "--format", "{{.Host.Security.Rootless}}"])
        self._expect_success(info, "info")
        if info.stdout.strip() != "true":
            raise ProviderError("Ilmar requires rootless Podman (ADR-0011)")
        self._rootless_checked = True

    def _inspect(self, container_id: str) -> dict[str, Any] | None:
        done = self._podman_call(["container", "inspect", container_id])
        if done.returncode != 0:
            if "no such" in done.stderr.lower():
                return None
            self._expect_success(done, "container inspect")
        entries = _json_list(done.stdout, "container inspect")
        if not entries or entries[0].get("Id") != container_id:
            return None
        return entries[0]

    def _running(self, container_id: str) -> bool:
        details = self._inspect(container_id)
        return details is not None and bool(details.get("State", {}).get("Running"))

    def _remove(self, container_id: str, name: str) -> None:
        """Remove ``container_id`` and confirm it is gone; ``ContainmentError`` otherwise."""
        try:
            done = self._executor(
                [self._podman, "rm", "--force", "--time", "0", container_id],
                self._environ,
                _CONTROL_TIMEOUT,
            )
            gone = self._inspect(container_id) is None
        except ProviderError:
            done, gone = None, False
        if gone:
            return
        reason = "timed out" if done is None or done.timed_out else f"exit {done.returncode}"
        _LOG.error("could not confirm removal of %s (%s): %s", name, container_id, reason)
        raise ContainmentError(
            f"container {name} could not be confirmed removed ({reason}); its workspace "
            "must not be reused until removal is confirmed",
            container_id=container_id,
            name=name,
        )

    def _remove_ended_sandbox(self, container_id: str, name: str) -> None:
        """Remove what a timeout, stop, stall or rejected stream leaves (ADR-0014):
        nothing may keep running in the sandbox. A ``GATEWAY`` sandbox keeps its
        gateway and network, because the gateway's log is the only record of its
        spend. ``remove_owned`` takes them once the spend is settled (ADR-0039)."""
        if container_id not in self._routes:
            self._remove_sandbox(container_id, name)
            return
        agent = _Cleanup("container", container_id, name)
        self._discharge(self._mounted.get(container_id), [agent], name)

    def _remove_sandbox(self, container_id: str, name: str) -> None:
        """Remove a sandbox and its egress sidecar; quarantine the workspace until all are gone."""
        details = self._inspect(container_id)
        owner = _owner(details) if details is not None else None
        cleanups = [_Cleanup("container", container_id, name)]
        if owner is not None:
            cleanups.append(_Cleanup("egress", name, name, owner))
        self._discharge(self._mounted.get(container_id), cleanups, name)

    def _discharge(
        self, workspace: DirectoryIdentity | None, cleanups: Sequence[_Cleanup], name: str
    ) -> None:
        """Carry out ``cleanups`` in order; any that fail keep ``workspace`` quarantined.

        Each obligation is recorded *before* it is attempted and dropped only once
        its resources are confirmed gone. The first failure raises
        ``ContainmentError``; the remaining obligations stay recorded.
        """
        pending = self._obligations.setdefault(workspace, set()) if workspace else set()
        pending.update(cleanups)
        try:
            for cleanup in sorted(cleanups, key=lambda c: c.kind != "container"):
                try:
                    if cleanup.kind == "container":
                        self._remove(cleanup.ref, cleanup.name)
                        self._mounted.pop(cleanup.ref, None)
                        self._routes.pop(cleanup.ref, None)
                    elif cleanup.owner is not None:
                        self._remove_sidecars(cleanup.ref, cleanup.owner)
                except ContainmentError:
                    raise
                except ProviderError as error:
                    raise ContainmentError(
                        f"egress resources of {cleanup.ref} could not be confirmed removed "
                        f"({error}); its workspace must not be reused until they are",
                        container_id=cleanup.ref,
                        name=name,
                    ) from error
                pending.discard(cleanup)
        finally:
            if workspace is not None and not pending:
                self._obligations.pop(workspace, None)

    # -- ALLOWLIST egress sidecar (ADR-0015) ---------------------------------

    def _start_egress(self, spec: ContainerSpec) -> str:
        """Create the internal network and the proxy; return the proxy URL."""
        settings = self._egress
        if settings is None:
            raise ProviderError("ALLOWLIST needs EgressSettings for this runtime")
        network = spec.name + EGRESS_NETWORK_SUFFIX
        proxy_name = spec.name + EGRESS_PROXY_SUFFIX
        labels = _owner_labels(spec.owner)

        subnets = self._create_private_network(network, labels)

        script = Path(egress_proxy.__file__).resolve()
        if _UNSAFE_IN_MOUNT.search(str(script)):
            raise ProviderError(f"proxy script path not usable in a mount option: {script}")
        args = [
            "run",
            "--detach",
            "--name",
            proxy_name,
            "--pull=never",
            "--user",
            "65534:65534",
            "--cap-drop=all",
            "--security-opt=no-new-privileges",
            "--read-only",
            "--read-only-tmpfs=false",
            "--env-host=false",
            "--http-proxy=false",
            "--network",
            network,
            "--network",
            settings.egress_network,
            "--mount",
            f"type=bind,source={script},destination={_PROXY_SCRIPT},ro=true",
            "--pids-limit",
            "256",
            "--memory",
            "256m",
            "--log-driver=k8s-file",
            "--init",
            *_lifetime_arguments(spec),  # the proxy never outlives its sandbox
        ]
        for host, address in sorted(settings.extra_hosts.items()):
            args += ["--add-host", f"{host}:{address}"]
        for key, value in (labels | {LABEL_ROLE: ROLE_EGRESS_PROXY}).items():
            args += ["--label", f"{key}={value}"]
        args += [
            settings.proxy_image,
            "python3",
            "-I",
            _PROXY_SCRIPT,
            "--listen",
            f"0.0.0.0:{settings.proxy_port}",
            "--allow",
            ",".join(spec.allowed_hosts),
            "--clients",
            ",".join(subnets),
        ]
        started = self._podman_call(args)
        self._expect_success(started, "run (egress proxy)")
        proxy_id = started.stdout.strip().splitlines()[-1] if started.stdout.strip() else ""
        if not _CONTAINER_ID.match(proxy_id):
            raise ProviderError("podman run did not report the egress proxy's ID")
        address = self._wait_for_proxy(proxy_id, network, settings.ready_timeout)
        return f"http://{address}:{settings.proxy_port}"

    def _create_private_network(self, network: str, labels: Mapping[str, str]) -> list[str]:
        """An ``--internal`` network without DNS; returns its IPv4 subnets."""
        create = ["network", "create", "--internal", "--disable-dns"]
        for key, value in (dict(labels) | {LABEL_ROLE: ROLE_EGRESS_NETWORK}).items():
            create += ["--label", f"{key}={value}"]
        self._expect_success(self._podman_call([*create, network]), "network create")
        subnets = [
            str(entry.get("subnet", ""))
            for entry in self._network(network).get("subnets") or []
            if ":" not in str(entry.get("subnet", ""))
        ]
        if not subnets or not all(subnets):
            raise ProviderError(f"network {network} has no IPv4 subnet")
        return subnets

    # -- GATEWAY sidecar (ADR-0037) ---------------------------------------------

    def _start_gateway(self, spec: ContainerSpec) -> ModelAccess:
        """Create the private network and the model gateway; return the route.

        The real key never exists in a file, on the host or in a container, at
        any moment, so no crash can leave it behind. The gateway makes a FIFO in
        its own tmpfs and announces it; the key is then written into it by a
        ``podman exec`` in the sidecar alone, on standard input, and the
        gateway removes the FIFO once it has read the key. The sidecar is given
        the SHA-256 digest of the throwaway token, never the token, which only
        ``model_access`` returns.
        """
        settings = self._gateway
        if settings is None:
            raise ProviderError("GATEWAY needs GatewaySettings for this runtime")
        network = spec.name + EGRESS_NETWORK_SUFFIX
        subnets = self._create_private_network(network, _owner_labels(spec.owner))
        script, admission = self._gateway_files()
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        args = self._gateway_run_arguments(spec, settings, subnets, digest, script, admission)
        sidecar_id = self._run_gateway_sidecar(args, network, settings)
        self._hand_over_key(sidecar_id, settings)
        address = self._wait_for_proxy(
            sidecar_id, network, settings.ready_timeout, marker="ilmar-gateway READY"
        )
        return ModelAccess(f"http://{address}:{settings.port}", token)

    def _gateway_files(self) -> tuple[Path, Path]:
        script = Path(model_gateway.__file__).resolve()
        admission = Path(gateway_admission.__file__).resolve()
        for path in (script, admission):
            if _UNSAFE_IN_MOUNT.search(str(path)):
                raise ProviderError(f"path not usable in a mount option: {path}")
        return script, admission

    def _gateway_run_arguments(
        self,
        spec: ContainerSpec,
        settings: GatewaySettings,
        subnets: list[str],
        digest: str,
        script: Path,
        admission: Path,
    ) -> list[str]:
        network = spec.name + EGRESS_NETWORK_SUFFIX
        sidecar = spec.name + EGRESS_PROXY_SUFFIX
        labels = _owner_labels(spec.owner)
        args = [
            "run", "--detach", "--name", sidecar, "--pull=never",
            "--user", "65534:65534", "--cap-drop=all",
            "--security-opt=no-new-privileges", "--read-only",
            "--read-only-tmpfs=false", "--env-host=false", "--http-proxy=false",
            "--network", network, "--network", settings.egress_network,
            "--mount", f"type=bind,source={script},destination={_GATEWAY_SCRIPT},ro=true",
            "--mount", f"type=bind,source={admission},destination={_GATEWAY_ADMISSION},ro=true",
            # Memory only, for the handoff FIFO; the key itself never lands here.
            "--tmpfs", f"{_GATEWAY_RUN}:rw,noexec,nosuid,nodev,size=64k,mode=1777",
            "--pids-limit", "256", "--memory", "256m",
            "--log-driver=k8s-file", "--init",
            *_lifetime_arguments(spec),  # the gateway never outlives its sandbox
        ]  # fmt: skip
        for host, address in sorted(settings.extra_hosts.items()):
            args += ["--add-host", f"{host}:{address}"]
        gateway_labels = labels | {LABEL_ROLE: ROLE_EGRESS_PROXY, LABEL_GATEWAY: "true"}
        for key, value in gateway_labels.items():
            args += ["--label", f"{key}={value}"]
        args += [
            settings.image, "python3", "-I", _GATEWAY_SCRIPT,
            "--listen", f"0.0.0.0:{settings.port}",
            "--token-sha256", digest,
            "--key-fifo", _GATEWAY_KEY_FIFO,
            "--upstream", settings.upstream,
            "--clients", ",".join(subnets),
            "--max-request-bytes", str(settings.max_request_bytes),
            "--max-in-flight", str(settings.max_in_flight),
            "--admission-module", _GATEWAY_ADMISSION,
            "--policy", settings.policy,
            "--budget", str(spec.model_budget_micros),
            "--drain-seconds", str(settings.drain_seconds),
        ]  # fmt: skip
        if settings.allow_plain_http_upstream:
            args.append("--allow-plain-http-upstream")
        return args

    def _run_gateway_sidecar(self, args: list[str], network: str, settings: GatewaySettings) -> str:
        started = self._podman_call(args)
        self._expect_success(started, "run (model gateway)")
        sidecar_id = started.stdout.strip().splitlines()[-1] if started.stdout.strip() else ""
        if not _CONTAINER_ID.match(sidecar_id):
            raise ProviderError("podman run did not report the model gateway's ID")
        self._wait_for_proxy(
            sidecar_id, network, settings.ready_timeout, marker=model_gateway.AWAITING_KEY
        )
        return sidecar_id

    def _hand_over_key(self, sidecar_id: str, settings: GatewaySettings) -> None:
        handed = self._executor(
            [self._podman, "exec", "--interactive", "--user", "65534:65534", sidecar_id,
             "python3", "-I", "-c", _KEY_WRITER, _GATEWAY_KEY_FIFO],
            self._environ, _CONTROL_TIMEOUT, stdin=settings.key.encode(),
        )  # fmt: skip
        if handed.timed_out or handed.returncode != 0:
            raise ProviderError("the model gateway did not take its key")  # no output: no echo

    def _wait_for_proxy(
        self, proxy_id: str, network: str, timeout: float, *, marker: str = "ilmar-egress READY"
    ) -> str:
        deadline = self._clock() + timeout
        while True:
            logs = self._podman_call(["logs", proxy_id])
            ready = marker in logs.stdout + logs.stderr
            details = self._inspect(proxy_id)
            if details is None or not details.get("State", {}).get("Running"):
                raise ProviderError("the egress proxy exited during start")
            if ready:
                networks = (details.get("NetworkSettings") or {}).get("Networks") or {}
                address = str((networks.get(network) or {}).get("IPAddress") or "")
                if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", address):
                    raise ProviderError("the egress proxy has no IPv4 address on its network")
                return address
            if self._clock() >= deadline:
                raise ProviderError("the egress proxy did not become ready")
            self._sleep(0.2)

    def _network(self, name: str) -> dict[str, Any]:
        done = self._podman_call(["network", "inspect", name])
        self._expect_success(done, "network inspect")
        entries = _json_list(done.stdout, "network inspect")
        if len(entries) != 1:
            raise ProviderError(f"network {name} not found")
        return entries[0]

    def _remove_sidecars(self, name: str, owner: ResourceOwner) -> None:
        """Remove the egress proxy and network of sandbox ``name`` if ``owner`` owns them."""
        proxy = self.find(name + EGRESS_PROXY_SUFFIX)
        if proxy is not None:
            if proxy.owner != owner:
                _LOG.warning("not removing %s: owned by someone else", proxy.handle.name)
            else:
                self._remove(proxy.handle.id, proxy.handle.name)
        network = name + EGRESS_NETWORK_SUFFIX
        if self._podman_call(["network", "exists", network]).returncode != 0:
            return
        labels = self._network(network).get("labels") or {}
        if _owner({"Config": {"Labels": labels}}) != owner:
            _LOG.warning("not removing network %s: owned by someone else", network)
            return
        removed = self._podman_call(["network", "rm", network])
        if self._podman_call(["network", "exists", network]).returncode == 0:
            detail = removed.stderr.strip().splitlines()[-1:] or [f"exit {removed.returncode}"]
            raise ProviderError(f"network {network} could not be removed: {detail[0][:200]}")

    def _release_quarantine(self, workspace: DirectoryIdentity, name: str) -> None:
        """Retry every cleanup still owed for ``workspace``; refuse it if any remain."""
        owed = list(self._obligations.get(workspace, ()))
        if owed:
            self._discharge(workspace, owed, name)

    def _verify_mount(self, container_id: str, spec: ContainerSpec) -> None:
        details = self._inspect(container_id)
        state = (details or {}).get("State", {})
        pid = state.get("Pid")
        if not state.get("Running") or not isinstance(pid, int) or pid <= 0:
            raise ProviderError(f"container {spec.name} did not stay running")
        try:
            mounted = self._mount_probe(pid, spec.container_workdir)
        except OSError as error:
            raise ProviderError(f"cannot check the mounted workspace: {error.strerror}") from None
        if mounted != spec.workspace_identity:
            raise OwnershipConflictError(
                f"the directory mounted in {spec.name} is not the recorded workspace"
            )

    def _container_id(self, handle: ContainerHandle) -> str:
        if handle.runtime != self._name or not _CONTAINER_ID.match(handle.id):
            raise ProviderError(f"not a {self._name} container handle: {handle.id!r}")
        return handle.id

    @staticmethod
    def _expect_success(done: Completed, what: str) -> None:
        if done.returncode != 0:
            detail = done.stderr.strip().splitlines()[-1:] or ["no error output"]
            raise ProviderError(f"podman {what} failed: {detail[0][:300]}")

    @contextlib.contextmanager
    def _env_file(self, env: Mapping[str, str]) -> Iterator[tuple[str | None, tuple[int, ...]]]:
        """Pass values as ``--env-file /dev/fd/N`` backed by memory, never by a file.

        Not on a command line others can read, and never on disk: a memfd has
        no path, and the kernel frees it when the last descriptor closes, also
        when the coordinator is killed mid-command (review for #11d; before,
        a crash left the model key in ``$TMPDIR``). Yields the path and the
        descriptor podman must inherit.
        """
        if not env:
            yield None, ()
            return
        fd = os.memfd_create("ilmar-env", os.MFD_CLOEXEC)  # CLOEXEC: only podman gets it
        try:
            os.write(fd, "".join(f"{key}={value}\n" for key, value in env.items()).encode())
            os.lseek(fd, 0, os.SEEK_SET)
            yield f"/dev/fd/{fd}", (fd,)
        finally:
            os.close(fd)


def _merge_limits(requested: ResourceLimits, defaults: ResourceLimits) -> ResourceLimits:
    return ResourceLimits(
        cpus=requested.cpus if requested.cpus is not None else defaults.cpus,
        memory_mb=requested.memory_mb if requested.memory_mb is not None else defaults.memory_mb,
        max_processes=(
            requested.max_processes
            if requested.max_processes is not None
            else defaults.max_processes
        ),
    )


def _owner_labels(owner: ResourceOwner) -> dict[str, str]:
    return {
        LABEL_MANAGED: "true",
        LABEL_INSTANCE: owner.instance_id,
        LABEL_EXECUTION: owner.execution_id,
        LABEL_ATTEMPT: str(owner.attempt),
        LABEL_TOKEN: owner.token,
    }


def _owner(details: Mapping[str, Any]) -> ResourceOwner | None:
    labels = (details.get("Config") or {}).get("Labels") or {}
    try:
        return ResourceOwner(
            instance_id=str(labels[LABEL_INSTANCE]),
            execution_id=str(labels[LABEL_EXECUTION]),
            attempt=int(labels[LABEL_ATTEMPT]),
            token=str(labels[LABEL_TOKEN]),
        )
    except (KeyError, ValueError, TypeError):
        return None


def _json_list(text: str, what: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(text or "[]")
    except json.JSONDecodeError:
        raise ProviderError(f"podman {what} returned invalid JSON") from None
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ProviderError(f"podman {what} returned unexpected JSON")
    return data


def _decode(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", errors="replace")
