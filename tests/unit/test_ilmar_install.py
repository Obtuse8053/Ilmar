# SPDX-License-Identifier: Apache-2.0
"""The install script (ADR-0053 §3, #97): real Git and real files, with a small
stand-in for Ilmar and for its systemd unit."""

from __future__ import annotations

import ast
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ilmar.adapters.sqlite import SCHEMA_VERSION
from ilmar.core.starts import StartLimits, StartRecord, breach

import ilmar_install
from ilmar_install import MIN_UPTIME, STOP_WAIT, Installer, InstallError, State, Unit

ROOT = Path(__file__).resolve().parents[2]
UNITS = ROOT / "deploy" / "systemd"

# Writes each call down with its version. A line in the configuration names a command
# that fails in one version.
CLI = """
import sys
from pathlib import Path

def main():
    config = next((a for a in sys.argv if a.endswith("ilmar.toml")), None)
    log = Path(__file__).resolve().parents[4] / "calls"
    with log.open("a") as out:
        out.write("VERSION " + " ".join(a for a in sys.argv[1:] if a != config) + "\\n")
    if BROKEN is not None and BROKEN in sys.argv:
        print("it is broken", file=sys.stderr)
        return 1
    return 0
"""


class FakeUnit(Unit):
    """Ilmar's unit. ``dies`` holds the versions that do not stay up."""

    def __init__(self, root: Path) -> None:
        super().__init__("test.service")
        self.root = root
        self.active, self.result, self.pid = "active", "success", 100
        self.uptime = MIN_UPTIME
        self.dies: set[str] = set()
        self.did: list[str] = []
        self.on_stop = ("inactive", "success", 0)
        self.power_loss = False

    def state(self) -> State:
        return State(self.active, self.result, self.pid, self.uptime)

    def ask_to_stop(self) -> None:
        self.did.append("ask")
        self.active, self.result, self.pid = self.on_stop

    def start(self) -> None:
        if self.power_loss:
            raise KeyboardInterrupt
        self.did.append("start")
        self.active, self.pid = "active", self.pid + 101

    def stop(self) -> None:
        self.did.append("stop")
        self.active, self.pid = "inactive", 0


class World:
    def __init__(self, tmp: Path) -> None:
        self.origin, self.root, self.config = tmp / "origin", tmp / "root", tmp / "ilmar.toml"
        self.origin.mkdir()
        self.root.mkdir()
        self.config.write_text("")
        self.git("init", "--quiet", "--initial-branch=main")
        self.unit = FakeUnit(self.root)
        self.time = 0.0
        self.installer = Installer(
            self.root, str(self.origin), self.config, self.unit,
            sleep=self.sleep, clock=lambda: self.time,
        )  # fmt: skip
        self.first = self.merge("one")
        self.unit.active = "inactive"
        self.installer.by_hand()
        self.unit.active = "active"

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        done = subprocess.run(  # noqa: S603
            ["git", "-C", str(self.origin), *identity, *args],  # noqa: S607
            capture_output=True, text=True, check=True,
        )  # fmt: skip
        return done.stdout.strip()

    def merge(self, version: str, *, broken: str | None = None, schema: str = "7") -> str:
        """A new commit on ``main``; ``broken`` is an argument that makes it fail."""
        package = self.origin / "src" / "ilmar"
        (package / "adapters").mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("")
        (package / "cli.py").write_text(
            CLI.replace("VERSION", version).replace("BROKEN", repr(broken))
        )
        (package / "adapters" / "sqlite.py").write_text(f"SCHEMA_VERSION = {schema}\n")
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", version)
        return self.git("rev-parse", "HEAD")

    def sleep(self, seconds: float) -> None:
        self.time += seconds
        installed = self.installed()
        if self.unit.active == "active" and installed in self.unit.dies:
            self.unit.active, self.unit.result, self.unit.pid = "failed", "exit-code", 0

    def installed(self) -> str:
        return (self.root / "current").resolve().name

    def calls(self) -> list[str]:
        return (self.root / "calls").read_text().splitlines()


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def rolled_back(world: World, bad: str) -> None:
    """The previous version is back, and Ilmar is stopped and suspended on it."""
    assert world.installed() == world.first
    assert world.unit.active == "inactive"
    assert world.calls()[-1] == (
        f"one suspend --config --as installer --note {bad[:12]} was rolled back"
    )
    assert not (world.root / "unfinished").exists()


# -- a version that works --------------------------------------------------------


def test_a_new_main_is_installed_and_started(world: World) -> None:
    new = world.merge("two")
    assert world.installer.automatic() == f"installed {new[:12]} (before: {world.first[:12]})"
    assert world.installed() == new
    assert world.unit.did == ["ask", "start"]  # asked, never killed
    assert world.calls()[-3:] == ["two --version", "two config validate", "two budget --config"]
    assert world.installer.automatic() == f"up to date: {new[:12]}"


def test_five_in_a_row_keep_only_the_last_two(world: World) -> None:
    shas = []
    for number in range(5):
        shas.append(world.merge(f"v{number}"))
        world.installer.automatic()
    assert world.installed() == shas[-1]
    assert {p.name for p in (world.root / "releases").iterdir()} == set(shas[-2:])


# -- a version that does not -----------------------------------------------------


@pytest.mark.parametrize("broken", ["--version", "validate", "budget"])
def test_a_failed_check_rolls_back_before_it_ever_runs(world: World, broken: str) -> None:
    bad = world.merge("bad", broken=broken)
    with pytest.raises(InstallError, match=r"rolled back.*it is broken"):
        world.installer.automatic()
    rolled_back(world, bad)
    assert "start" not in world.unit.did


def test_a_version_that_does_not_stay_up_rolls_back(world: World) -> None:
    bad = world.merge("bad")
    world.unit.dies.add(bad)
    with pytest.raises(InstallError, match="did not stay up"):
        world.installer.automatic()
    rolled_back(world, bad)


def test_a_rolled_back_version_is_not_tried_again_but_the_next_one_is(world: World) -> None:
    world.merge("bad", broken="budget")
    with pytest.raises(InstallError):
        world.installer.automatic()
    assert "not running" in world.installer.automatic()  # the maintainer has not acted
    world.unit.active = "active"  # resumed and started
    with pytest.raises(InstallError, match="rolled back before"):
        world.installer.automatic()
    assert world.unit.active == "active"
    fixed = world.merge("fixed")
    world.installer.automatic()
    assert world.installed() == fixed


def test_power_loss_during_an_install_rolls_back_on_the_next_run(world: World) -> None:
    bad = world.merge("two")
    world.unit.power_loss = True
    with pytest.raises(KeyboardInterrupt):
        world.installer.automatic()
    assert world.installed() == bad
    world.unit.active, world.unit.power_loss = "active", False  # started again at boot
    with pytest.raises(InstallError, match="interrupted"):
        world.installer.automatic()
    rolled_back(world, bad)


def test_a_rollback_that_cannot_suspend_is_tried_again(world: World) -> None:
    bad = world.merge("two")
    release = world.root / "releases" / world.first / "src" / "ilmar" / "cli.py"
    works = release.read_text()
    release.write_text(works.replace("None is not None and None", "True or 'suspend'"))
    world.unit.dies.add(bad)
    with pytest.raises(InstallError, match="`ilmar suspend` failed"):
        world.installer.automatic()
    assert world.unit.active == "inactive"
    release.write_text(works)
    with pytest.raises(InstallError, match="interrupted"):
        world.installer.automatic()
    rolled_back(world, bad)


# -- when nothing may be installed ------------------------------------------------


@pytest.mark.parametrize("active", ["inactive", "failed", "activating"])
def test_nothing_is_installed_unless_ilmar_runs(world: World, active: str) -> None:
    """The kill switch, a suspension and a person's stop all end the unit."""
    world.merge("two")
    world.unit.active = active
    assert "not running" in world.installer.automatic()
    assert world.installed() == world.first
    assert world.unit.did == []


@pytest.mark.parametrize("schema", ["8", "7 + 1"])
def test_a_database_change_waits_for_the_maintainer(world: World, schema: str) -> None:
    world.merge("two", schema=schema)
    with pytest.raises(InstallError, match="database format"):
        world.installer.automatic()
    assert world.installed() == world.first
    assert world.unit.did == []  # Ilmar runs on


def test_a_recent_start_waits(world: World) -> None:
    world.merge("two")
    world.unit.uptime = MIN_UPTIME - 1
    assert "waits" in world.installer.automatic()
    assert world.unit.did == []


@pytest.mark.parametrize(
    "after",
    [
        ("failed", "exit-code", 0),  # suspended, or an error of its own
        ("inactive", "exit-code", 0),
        ("active", "success", 555),  # it crashed, and systemd restarted it
        ("active", "success", 100),  # it never stops
    ],
)
def test_nothing_is_installed_if_ilmar_does_not_stop_cleanly(
    world: World, after: tuple[str, str, int]
) -> None:
    world.merge("two")
    world.unit.on_stop = after
    with pytest.raises(InstallError, match="nothing installed"):
        world.installer.automatic()
    assert world.installed() == world.first
    assert world.unit.did == ["ask"]
    assert world.time <= STOP_WAIT + 60


def test_a_rewritten_main_is_refused(world: World) -> None:
    world.git("commit", "--quiet", "--amend", "-m", "rewritten")
    with pytest.raises(InstallError, match="git fetch failed"):
        world.installer.automatic()
    assert world.installed() == world.first


# -- by hand ---------------------------------------------------------------------


def test_the_maintainer_installs_a_database_change_by_hand(world: World) -> None:
    new = world.merge("two", schema="8")
    with pytest.raises(InstallError, match="stop Ilmar first"):
        world.installer.by_hand()
    world.unit.active = "inactive"
    assert "was not started" in world.installer.by_hand()
    assert world.installed() == new
    assert world.unit.did == []


def test_a_failed_install_by_hand_puts_the_previous_version_back(world: World) -> None:
    world.merge("bad", broken="validate")
    world.unit.active = "failed"
    with pytest.raises(InstallError, match="was not installed"):
        world.installer.by_hand()
    assert world.installed() == world.first


def test_a_failed_first_install_leaves_nothing_installed(world: World, tmp_path: Path) -> None:
    world.merge("bad", broken="validate")
    world.unit.active = "inactive"
    root = tmp_path / "other"
    root.mkdir()
    fresh = Installer(root, str(world.origin), world.config, world.unit)
    with pytest.raises(InstallError, match="was not installed"):
        fresh.by_hand()
    assert not (root / "current").is_symlink()
    with pytest.raises(InstallError, match="the first install is --by-hand"):
        fresh.automatic()


# -- the packages of a version (ADR-0057) ----------------------------------------

# In place of uv: it writes its calls down and installs one package. A lock file that
# says "wrong" has a wrong checksum.
UV_CLI = """#!PYTHON -IB
import sys
from pathlib import Path

def after(name):
    return Path(sys.argv[sys.argv.index(name) + 1])

with Path(__file__).with_name("uv-calls").open("a") as out:
    out.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1] == "export":
    after("--output-file").write_text((after("--project") / "uv.lock").read_text())
elif "wrong" in after("--requirements").read_text():
    sys.exit("hash mismatch")
else:
    after("--target").mkdir()
    (after("--target") / "a_package.py").write_text("")
"""


def merge_with_packages(world: World, tmp: Path, lock: str) -> str:
    """A new commit whose ``cli.py`` needs the package that ``uv.lock`` names."""
    world.installer.uv = tmp / "uv"
    world.installer.uv.write_text(UV_CLI.replace("PYTHON", sys.executable))
    world.installer.uv.chmod(0o755)
    world.merge("two")
    cli = world.origin / "src" / "ilmar" / "cli.py"
    cli.write_text("import a_package\n" + cli.read_text())
    (world.origin / "pyproject.toml").write_text("")
    (world.origin / "uv.lock").write_text(lock)
    world.git("add", "-A")
    world.git("commit", "--quiet", "-m", "needs a package")
    return world.git("rev-parse", "HEAD")


def test_a_version_brings_the_packages_of_its_lock_file(world: World, tmp_path: Path) -> None:
    new = merge_with_packages(world, tmp_path, "a_package")
    world.installer.automatic()
    assert world.installed() == new
    assert (world.root / "releases" / new / "packages" / "a_package.py").exists()
    install = (tmp_path / "uv-calls").read_text().splitlines()[1]
    for needed in ("--require-hashes", "--no-deps", "--only-binary :all:"):
        assert needed in install


def test_a_package_with_a_wrong_checksum_installs_nothing(world: World, tmp_path: Path) -> None:
    new = merge_with_packages(world, tmp_path, "wrong")
    with pytest.raises(InstallError, match=r"packages of uv\.lock failed.*hash mismatch"):
        world.installer.automatic()
    assert world.installed() == world.first
    assert not (world.root / "releases" / new).exists()
    assert world.unit.did == []  # Ilmar never stopped


# -- the script and its units ----------------------------------------------------


def test_only_one_install_runs_at_a_time(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = ["--repository", "x", "--config", "ilmar.toml", "--root", str(tmp_path)]
    with ilmar_install._alone(tmp_path):
        assert ilmar_install.main(arguments) == 1
    assert "another install is running" in capsys.readouterr().err


def test_ilmars_real_source_starts_from_an_unpacked_release(tmp_path: Path) -> None:
    """The launcher, with this checkout's package in place of an unpacked one."""
    (tmp_path / "src").symlink_to(ROOT / "src")
    launcher = tmp_path / "ilmar"
    launcher.write_text(ilmar_install._LAUNCHER.format(python=sys.executable))
    launcher.chmod(0o755)
    done = subprocess.run(  # noqa: S603
        [str(launcher), "--version"], capture_output=True, text=True, check=True
    )
    assert done.stdout.startswith("ilmar ")


def test_the_database_format_is_where_the_script_looks() -> None:
    text = (ROOT / ilmar_install._DATABASE).read_text()
    assert ilmar_install._FORMAT.findall(text) == [str(SCHEMA_VERSION)]


def test_installs_stay_within_the_restart_limits() -> None:
    """As often as the script allows, for three days, never a restart loop."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    records: list[StartRecord] = []
    for number in range(int(3 * 86400 / MIN_UPTIME)):
        now = start + timedelta(seconds=number * MIN_UPTIME)
        records.append(StartRecord(now, "boot"))
        assert breach(records, now=now, limits=StartLimits()) is None
    unit = (UNITS / "ilmar.service").read_text()
    assert "StartLimitIntervalSec=1d\nStartLimitBurst=10\n" in unit
    assert 86400 / MIN_UPTIME + 1 < 10  # one more is left for a crash


def test_the_script_uses_nothing_from_ilmar() -> None:
    tree = ast.parse((ROOT / "deploy" / "ilmar_install.py").read_text())
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {str(n.module) for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert {name.split(".")[0] for name in names} <= sys.stdlib_module_names


def test_the_timer_starts_the_service_and_no_unit_holds_a_secret() -> None:
    service = (UNITS / "ilmar-install.service").read_text()
    assert (UNITS / "ilmar-install.timer").is_file()  # same name: it starts the service
    assert "ilmar_install.py --repository https://github.com/Obtuse8053/Ilmar " in service
    assert "[Install]" not in service  # only the timer can be enabled
    for word in ("Environment", "Credential", "--by-hand", "TimeoutStartSec"):
        assert word not in service
