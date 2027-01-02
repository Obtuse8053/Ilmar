# SPDX-License-Identifier: Apache-2.0
"""ADR-0053 §3: install the new ``main``, and put the previous version back if it
does not start. How to set it up: docs/operations/install.md.

Run by a timer, it replaces the version of a **running** Ilmar and nothing else. So
the kill switch, a suspension, a rollback or a person who stopped Ilmar also stops
installs, until the maintainer has started Ilmar again. One run:

1. Fetch ``main``. Stop here if it is installed already, was rolled back before, or
   Ilmar has not run for ``MIN_UPTIME`` yet.
2. Unpack it beside the installed version. Stop here if it changes the database
   format: that waits for the maintainer.
3. Let Ilmar finish its current work and stop.
4. Switch ``current`` to the new version, run the start-up checks, start Ilmar and
   watch it for ``WATCH``.
5. If any of that fails, switch back and suspend Ilmar. It stays stopped.

An ``unfinished`` file covers steps 4 and 5. If the machine stops in between, the
next run finds it and rolls back.

``--by-hand`` is for the maintainer: the first install, a database change, or a
version that was rolled back. Ilmar must be stopped, and it is not started.

The maintainer copies this file out of the repository, so a new version of Ilmar
never brings its own installer. It uses the standard library only. Exit codes: 0
installed or nothing to do, 1 needs a person.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

# At most 8 installs a day. Ilmar's start log and its unit's StartLimitBurst both
# allow that with room for a crash, so an install never looks like a restart loop
# (tests/unit/test_ilmar_install.py checks it).
MIN_UPTIME = 3 * 3600.0
# Longer than one pass may take (execution_wall_seconds, then verification).
STOP_WAIT = 3 * 3600.0
WATCH = 120.0
POLL = 5.0
COMMAND_TIMEOUT = 300

UV = Path.home() / ".local/bin/uv"
_KEPT = ("src", "pyproject.toml", "uv.lock")
_DATABASE = Path("src/ilmar/adapters/sqlite.py")
_FORMAT = re.compile(r"^SCHEMA_VERSION = (\d+)$", re.MULTILINE)
_LAUNCHER = """#!{python} -IB
import sys
from pathlib import Path

release = Path(__file__).resolve().parent
sys.path[:0] = [str(release / "src"), str(release / "packages")]
from ilmar.cli import main

sys.exit(main())
"""


class InstallError(Exception):
    """Something a person must look at."""


def _run(argv: Sequence[str], *, text: str) -> bytes:
    """The command's output, or an error that says ``text`` failed."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed programs, no shell
            list(argv),
            capture_output=True,
            check=False,
            timeout=COMMAND_TIMEOUT,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise InstallError(f"{text} failed: {type(error).__name__}") from error
    if done.returncode != 0:
        lines = (done.stderr or done.stdout).decode(errors="replace").strip().splitlines()
        raise InstallError(f"{text} failed ({done.returncode}): {''.join(lines[-1:])[:300]}")
    return done.stdout


@dataclass(frozen=True)
class State:
    active: str  # systemd's ActiveState
    result: str
    pid: int
    uptime: float  # seconds; meaningful only while active


class Unit:
    """Ilmar's systemd user unit."""

    def __init__(self, name: str) -> None:
        self.name = name

    def _systemctl(self, *args: str) -> str:
        argv = ["systemctl", "--user", *args, self.name]
        return _run(argv, text=f"systemctl {args[0]}").decode()

    def state(self) -> State:
        wanted = "ActiveState,Result,MainPID,ActiveEnterTimestampMonotonic"
        shown = dict(
            line.split("=", 1) for line in self._systemctl("show", "-p", wanted).splitlines()
        )
        since = int(shown["ActiveEnterTimestampMonotonic"]) / 1e6
        return State(
            shown["ActiveState"], shown["Result"], int(shown["MainPID"]), time.monotonic() - since
        )

    def ask_to_stop(self) -> None:
        """SIGTERM only: Ilmar ends after its current pass. ``stop`` would kill it
        after systemd's own timeout, in the middle of paid work."""
        self._systemctl("kill", "--kill-whom=main", "--signal=SIGTERM")

    def start(self) -> None:
        self._systemctl("start")

    def stop(self) -> None:
        self._systemctl("stop")


class Installer:
    def __init__(
        self,
        root: Path,
        repository: str,
        config: Path,
        unit: Unit,
        *,
        uv: Path = UV,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.root, self.repository, self.config, self.unit = root, repository, config, unit
        self.uv, self.sleep, self.clock = uv, sleep, clock
        self.releases = root / "releases"
        self.current = root / "current"
        self.unfinished = root / "unfinished"
        self.rejected = root / "rejected"

    # -- the two ways to run it ----------------------------------------------------

    def automatic(self) -> str:
        self._recover()
        old = self._installed()
        if old is None:
            raise InstallError("nothing is installed yet: the first install is --by-hand")
        state = self.unit.state()
        if state.active != "active":
            return f"Ilmar is not running ({state.active}): nothing installed"
        new = self._fetch()
        if new == old:
            return f"up to date: {new[:12]}"
        if self.rejected.exists() and self.rejected.read_text().strip() == new:
            raise InstallError(f"{new[:12]} was rolled back before: it waits for a fix on main")
        if state.uptime < MIN_UPTIME:
            return f"{new[:12]} waits: Ilmar started less than {MIN_UPTIME / 3600:g} hours ago"
        self._unpack(new)
        if self._format(new) != self._format(old):
            raise InstallError(f"{new[:12]} changes the database format: it waits for you")
        self._finish_work(state.pid)
        _write(self.unfinished, f"{old} {new}\n")
        self._switch(new)
        problem = self._start_up_problem(watch=True)
        if problem is not None:
            self._roll_back(old, new, problem)
        self.unfinished.unlink()
        self._prune(old, new)
        return f"installed {new[:12]} (before: {old[:12]})"

    def by_hand(self) -> str:
        self._recover()
        if (active := self.unit.state().active) not in ("inactive", "failed"):
            raise InstallError(f"stop Ilmar first (it is {active})")
        old, new = self._installed(), self._fetch()
        self._unpack(new)
        self._switch(new)
        problem = self._start_up_problem(watch=False)
        if problem is not None:
            if old is None:
                self.current.unlink()
            else:
                self._switch(old)
            raise InstallError(f"{new[:12]} was not installed: {problem}")
        self.rejected.unlink(missing_ok=True)
        self._prune(old or new, new)
        return f"installed {new[:12]}; Ilmar was not started"

    # -- steps ---------------------------------------------------------------------

    def _installed(self) -> str | None:
        if not self.current.is_symlink():
            return None
        return self.current.readlink().name

    def _fetch(self) -> str:
        """The commit of ``main``. No ``+``: a rewritten ``main`` is refused."""
        store = self.root / "repository.git"
        if not store.exists():
            _run(["git", "init", "--quiet", "--bare", str(store)], text="git init")
        git = ["git", "-C", str(store)]
        refs = "refs/heads/main:refs/heads/main"
        _run([*git, "fetch", "--quiet", "--no-tags", self.repository, refs], text="git fetch")
        sha = _run([*git, "rev-parse", "refs/heads/main"], text="git rev-parse").decode().strip()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
            raise InstallError("main has no commit")
        return sha

    def _unpack(self, sha: str) -> None:
        """``releases/<sha>``, complete or absent: Ilmar's source and its packages."""
        release = self.releases / sha
        if release.exists():
            return
        self.releases.mkdir(exist_ok=True)
        git = ["git", "-C", str(self.root / "repository.git")]
        kept = _run([*git, "ls-tree", "--name-only", sha, *_KEPT], text="git ls-tree")
        parts = kept.decode().split()
        archive = _run([*git, "archive", "--format=tar", sha, *parts], text="git archive")
        with tempfile.TemporaryDirectory(dir=self.root, prefix="unpack-") as name:
            fresh = Path(name) / sha
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                tar.extractall(fresh, filter="data")
            launcher = fresh / "ilmar"
            launcher.write_text(_LAUNCHER.format(python=sys.executable))
            launcher.chmod(0o755)
            self._add_packages(fresh)
            os.sync()  # its files must be on disk before anything points at them
            fresh.rename(release)

    def _add_packages(self, release: Path) -> None:
        """ADR-0057 §3: ``packages`` holds what ``uv.lock`` names for the execution store.
        uv refuses a package whose checksum is not in the lock file, and runs no package's
        own build code."""
        if not (release / "uv.lock").exists():
            return
        wanted = release / "packages.txt"
        _run([str(self.uv), "export", "--no-config", "--quiet", "--frozen",
              "--project", str(release), "--extra", "sqlite", "--no-emit-project",
              "--output-file", str(wanted)],
             text="reading uv.lock")  # fmt: skip
        _run([str(self.uv), "pip", "install", "--no-config", "--quiet", "--python", sys.executable,
              "--target", str(release / "packages"), "--require-hashes", "--no-deps",
              "--only-binary", ":all:", "--compile-bytecode", "--requirements", str(wanted)],
             text="installing the packages of uv.lock")  # fmt: skip

    def _format(self, sha: str) -> str:
        found = _FORMAT.findall((self.releases / sha / _DATABASE).read_text())
        if len(found) != 1:
            raise InstallError(f"{sha[:12]}: its database format is unknown, so it waits for you")
        return str(found[0])

    def _finish_work(self, pid: int) -> None:
        self.unit.ask_to_stop()
        deadline = self.clock() + STOP_WAIT
        while True:
            state = self.unit.state()
            if state.active == "inactive" and state.result == "success":
                return
            if state.active in ("inactive", "failed") or state.pid not in (0, pid):
                raise InstallError("Ilmar did not stop cleanly by itself: nothing installed")
            if self.clock() > deadline:
                raise InstallError("Ilmar's current work takes too long: nothing installed")
            self.sleep(POLL)

    def _switch(self, sha: str) -> None:
        fresh = self.root / "current.new"
        fresh.unlink(missing_ok=True)
        fresh.symlink_to(Path("releases") / sha)
        fresh.replace(self.current)
        _sync(self.root)

    def _ilmar(self, *args: str) -> None:
        _run([str(self.current / "ilmar"), *args], text=f"`ilmar {args[0]}`")

    def _start_up_problem(self, *, watch: bool) -> str | None:
        """Why the installed version does not work, or ``None``."""
        try:
            self._ilmar("--version")
            self._ilmar("config", "validate", str(self.config))
            self._ilmar("budget", "--config", str(self.config))  # reads the database
            if watch:
                self.unit.start()
                pid = self.unit.state().pid
                deadline = self.clock() + WATCH
                while self.clock() < deadline:
                    self.sleep(POLL)
                    state = self.unit.state()
                    if state.active != "active" or state.pid != pid:
                        return f"it did not stay up for {WATCH:g} seconds"
        except InstallError as error:
            return str(error)
        return None

    def _roll_back(self, old: str, new: str, problem: str) -> None:
        """Always ends in an error. ``unfinished`` goes last: until Ilmar is suspended
        on the previous version, the next run tries again."""
        self.unit.stop()
        self._switch(old)
        _write(self.rejected, f"{new}\n")
        note = f"{new[:12]} was rolled back"
        self._ilmar(
            "suspend", "--config", str(self.config), "--as", "installer", "--note", note
        )  # fmt: skip
        self.unfinished.unlink()
        raise InstallError(
            f"{new[:12]} was rolled back to {old[:12]}: {problem}. Ilmar is stopped and "
            "suspended: run `ilmar resume`, then start it"
        )

    def _recover(self) -> None:
        if self.unfinished.exists():
            old, new = self.unfinished.read_text().split()
            self._roll_back(old, new, "its installation was interrupted")

    def _prune(self, *keep: str) -> None:
        for release in self.releases.iterdir():
            if release.name not in keep:
                shutil.rmtree(release)


def _write(path: Path, text: str) -> None:
    fresh = path.with_name(path.name + ".new")
    with fresh.open("w", encoding="utf-8") as out:
        out.write(text)
        out.flush()
        os.fsync(out.fileno())
    fresh.replace(path)
    _sync(path.parent)


def _sync(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _alone(root: Path) -> Iterator[None]:
    with (root / "lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise InstallError("another install is running") from error
        yield


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install Ilmar's new main (ADR-0053).")
    parser.add_argument("--repository", required=True, help="the Git URL to install from")
    parser.add_argument("--config", required=True, type=Path, help="Ilmar's configuration file")
    parser.add_argument("--root", type=Path, default=Path.home() / ".local/share/ilmar")
    parser.add_argument("--unit", default="ilmar.service")
    parser.add_argument("--by-hand", action="store_true", help="Ilmar is stopped; do not start it")
    args = parser.parse_args(argv)
    root = args.root.absolute()
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _alone(root):
            installer = Installer(root, args.repository, args.config.absolute(), Unit(args.unit))
            print(installer.by_hand() if args.by_hand else installer.automatic())
    except (InstallError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
