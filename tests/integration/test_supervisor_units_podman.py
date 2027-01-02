# SPDX-License-Identifier: Apache-2.0
"""The shipped systemd units with real rootless Podman (#202; ``pytest -m integration``).

``ilmar.service`` sets ``NoNewPrivileges=yes``, so it cannot open Podman's first
session after a boot; ``ilmar-podman.service`` does that. Here both run as
shipped under a real user manager, except that a probe replaces Ilmar itself. A
runtime and data directory of their own give them a Podman without a session, as
after a reboot, and leave the user's own Podman alone.

Needs a systemd user manager and ``ILMAR_TEST_SYSTEMD_USER=1``, because it loads
units (from the runtime directory, removed again). Skips without them, unless
``ILMAR_TEST_PODMAN_REQUIRED`` is set.
"""

# ruff: noqa: S603, S607 - fixed commands, found on the operator's PATH
from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

import ilmar_install
from ilmar_install import Installer, InstallError, Unit
from integration.podman_support import PODMAN, require

pytestmark = pytest.mark.integration

SHIPPED = Path(__file__).resolve().parents[2] / "deploy" / "systemd"
ILMAR = f"ilmar-it-{os.getpid()}.service"
HELPER = f"ilmar-it-{os.getpid()}-podman.service"


def systemctl(*args: str) -> str:
    done = subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True, timeout=180, check=False
    )
    return done.stdout.strip()


class Units:
    def __init__(self, units: Path, home: Path) -> None:
        self.units, self.home = units, home
        self.runtime, self.log = home / "run", home / "probe.log"
        self.pause = self.runtime / "libpod" / "tmp" / "pause.pid"

    def install(self, probe: str, *, helper: bool = True) -> None:
        """The shipped files under test names; a drop-in replaces only what Ilmar runs."""
        script = self.home / "probe.sh"
        script.write_text(f"#!/bin/sh\n{probe}\n")
        script.chmod(0o755)
        shared = (
            "[Service]\n"
            f"Environment=XDG_RUNTIME_DIR={self.runtime} XDG_DATA_HOME={self.home / 'data'}\n"
            f"Environment=DBUS_SESSION_BUS_ADDRESS=unix:path={os.environ['XDG_RUNTIME_DIR']}/bus\n"
        )
        shipped = {ILMAR: "ilmar.service"} | ({HELPER: "ilmar-podman.service"} if helper else {})
        for name, source in shipped.items():
            text = (SHIPPED / source).read_text().replace("ilmar-podman.service", HELPER)
            (self.units / name).write_text(text)
            (self.units / f"{name}.d").mkdir()
            own = f"ExecStart=\nExecStart={script}\nRestartSec=1\n" if name == ILMAR else ""
            (self.units / f"{name}.d" / "test.conf").write_text(shared + own)
        systemctl("daemon-reload")

    def start(self, *, runs: int = 1) -> list[str]:
        """Start the probe; its log once it has run ``runs`` times."""
        systemctl("start", ILMAR)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            lines = self.log.read_text().splitlines() if self.log.exists() else []
            if sum(line.startswith("exit ") for line in lines) >= runs:
                return lines
            time.sleep(0.2)
        pytest.fail(f"the probe did not run {runs} time(s): {self.journal()}")

    def journal(self) -> str:
        shown = [f"{u}: {systemctl('show', u, '-p', 'ActiveState,Result,ExecMainStatus')}"
                 for u in (ILMAR, HELPER)]  # fmt: skip
        log = subprocess.run(
            ["journalctl", "--user", "--no-pager", "-n", "40", "-u", ILMAR, "-u", HELPER],
            capture_output=True, text=True, timeout=30, check=False,
        )  # fmt: skip
        return "\n".join([*shown, log.stdout, log.stderr])

    def probe(self, then: str = "") -> str:
        """Podman as Ilmar uses it, with the privilege state it ran under."""
        return (
            f"grep NoNewPrivs /proc/self/status >> {self.log}\n"
            f"{PODMAN} info --format 'rootless={{{{.Host.Security.Rootless}}}}'"
            f" >> {self.log} 2>&1\n"
            f"echo exit $? >> {self.log}\n{then}"
        )


@pytest.fixture
def units() -> Iterator[Units]:
    ready = os.environ.get("ILMAR_TEST_SYSTEMD_USER") and shutil.which("systemctl")
    require(("podman", PODMAN), ("ILMAR_TEST_SYSTEMD_USER and systemctl", ready))
    folder = Path(os.environ["XDG_RUNTIME_DIR"]) / "systemd" / "user"
    folder.mkdir(parents=True, exist_ok=True)
    home = Path(tempfile.mkdtemp(prefix="ilmar-units-", dir="/tmp"))  # short: socket paths
    made = Units(folder, home)
    made.runtime.mkdir(mode=0o700)
    try:
        yield made
    finally:
        systemctl("stop", ILMAR, HELPER)
        if made.pause.exists():  # this test's own Podman session, not the user's
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(made.pause.read_text()), signal.SIGTERM)
        for name in (ILMAR, HELPER):
            (folder / name).unlink(missing_ok=True)
            shutil.rmtree(folder / f"{name}.d", ignore_errors=True)
        systemctl("daemon-reload")
        systemctl("reset-failed", ILMAR, HELPER)
        shutil.rmtree(home, ignore_errors=True)


def test_ilmars_unit_can_use_podman_when_no_session_exists_yet(units: Units) -> None:
    units.install(units.probe())
    assert not units.pause.exists()
    assert units.start() == ["NoNewPrivs:\t1", "rootless=true", "exit 0"], units.journal()


def test_without_the_helper_the_unit_cannot_open_the_session(units: Units) -> None:
    """The control: the state is really the one after a reboot. It also shows that
    Ilmar's unit starts when the helper is not there."""
    units.install(units.probe(), helper=False)
    lines = units.start()
    assert lines[0] == "NoNewPrivs:\t1"
    assert lines[-1] != "exit 0", lines
    assert any("newuidmap" in line for line in lines), lines


def test_an_automatic_restart_opens_the_session_again(units: Units) -> None:
    """The first run loses the session and fails; systemd restarts the unit, which
    must run the helper again. The second run stays up: systemd forgets the
    counter of a unit that has finished."""
    again = units.home / "second"
    units.install(units.probe(
        f"[ -e {again} ] && exec sleep 60\ntouch {again}\n"
        f"kill $(cat {units.pause}); rm -f {units.pause}; exit 1"
    ))  # fmt: skip
    lines = units.start(runs=2)
    assert lines == ["NoNewPrivs:\t1", "rootless=true", "exit 0"] * 2, units.journal()
    assert systemctl("show", ILMAR, "-p", "NRestarts", "--value") == "1"


# -- the install script with a real unit (ADR-0053 §3, #97) ------------------------

INSTALLED = f"ilmar-it-{os.getpid()}-installed.service"
STAND_IN = """
import signal, sys, time

def main():
    if "run" in sys.argv:
        if BROKEN:
            return 1
        stopping = []
        signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
        while not stopping:
            time.sleep(0.05)
        time.sleep(1)  # finishes its work first
    return 0
"""


def _merge(origin: Path, *, broken: bool) -> None:
    package = origin / "src" / "ilmar"
    (package / "adapters").mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("")
    (package / "cli.py").write_text(STAND_IN.replace("BROKEN", str(broken)))
    (package / "adapters" / "sqlite.py").write_text("SCHEMA_VERSION = 1\n")
    git = ["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "--quiet", "--allow-empty", "-m", "new"], check=True)


@pytest.fixture
def installer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Installer]:
    """An installed stand-in for Ilmar, running under a unit of its own."""
    ready = os.environ.get("ILMAR_TEST_SYSTEMD_USER") and shutil.which("systemctl")
    require(("ILMAR_TEST_SYSTEMD_USER and systemctl", ready))
    for name, value in (("MIN_UPTIME", 0.0), ("WATCH", 3.0), ("POLL", 0.2)):
        monkeypatch.setattr(ilmar_install, name, value)
    origin, root, config = tmp_path / "origin", tmp_path / "root", tmp_path / "ilmar.toml"
    root.mkdir()
    config.write_text("")
    subprocess.run(["git", "init", "--quiet", "--initial-branch=main", str(origin)], check=True)
    _merge(origin, broken=False)
    unit = Path(os.environ["XDG_RUNTIME_DIR"]) / "systemd" / "user" / INSTALLED
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(
        f"[Service]\nType=exec\nExecStart={root}/current/ilmar run\nRestart=on-failure\n"
        "RestartSec=1\n"
    )
    systemctl("daemon-reload")
    made = Installer(root, str(origin), config, Unit(INSTALLED))
    try:
        made.by_hand()
        systemctl("start", INSTALLED)
        yield made
    finally:
        systemctl("stop", INSTALLED)
        unit.unlink()
        systemctl("daemon-reload")
        systemctl("reset-failed", INSTALLED)


def test_a_new_version_replaces_the_running_one(installer: Installer) -> None:
    before = installer.unit.state()
    _merge(Path(installer.repository), broken=False)
    assert installer.automatic().startswith("installed ")
    after = installer.unit.state()
    assert (before.active, after.active) == ("active", "active")
    assert after.pid not in (0, before.pid)
    assert after.uptime < 60


def test_a_version_that_crashes_is_rolled_back_and_ilmar_stays_stopped(
    installer: Installer,
) -> None:
    first = installer.current.readlink()
    _merge(Path(installer.repository), broken=True)
    with pytest.raises(InstallError, match="did not stay up"):
        installer.automatic()
    assert installer.current.readlink() == first
    time.sleep(2)  # longer than RestartSec: systemd's own restart was cancelled
    assert installer.unit.state().active in ("inactive", "failed")
    assert "not running" in installer.automatic()
