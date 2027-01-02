# SPDX-License-Identifier: Apache-2.0
"""``ilmar gate record|revoke|show`` (ADR-0030 §2, ADR-0040, #91)."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ilmar import cli_gate
from ilmar.adapters.sqlite import SQLiteExecutionStore
from ilmar.cli import _build_parser
from ilmar.core import gate_review, operator_requests
from ilmar.core.layout import WorkspaceLayout
from ilmar.core.ownership import InstanceLock
from ilmar.domain.events import ActorKind, EventType

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 3, 1, 12, tzinfo=UTC)
FIXTURE = "tests/fixtures/claude_code_streams/2.1.318-recorded.json"
RECORD = [
    "--mode", "supervised", "--repository-id", "987654321",
    "--repository", "someone/ilmar-disposable", "--agent-version", "2.1.318",
    "--evidence", "https://github.com/Obtuse8053/Ilmar/pull/130",
    "--evidence-commit", "0123456789abcdef0123456789abcdef01234567",
    "--live-test", "https://github.com/Obtuse8053/Ilmar/actions/runs/43567969214",
    "--fixture", FIXTURE, "--gate1", "https://github.com/Obtuse8053/Ilmar/issues/93",
]  # fmt: skip


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    fixture = root / FIXTURE
    fixture.parent.mkdir(parents=True)
    fixture.write_text(json.dumps({"provenance": "recorded", "claude_code_version": "2.1.318",
                                   "events": []}))  # fmt: skip
    return root


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path.resolve() / "ilmar.toml"
    path.write_text((REPO_ROOT / "ilmar.example.toml").read_text())
    return path


def state(config: Path) -> Path:
    return config.parent / ".ilmar"


def ilmar(*argv: str, checkout: Path, now: datetime = NOW) -> tuple[int, str, str]:
    args: argparse.Namespace = _build_parser().parse_args(list(argv))
    out, err = io.StringIO(), io.StringIO()
    code = cli_gate.run(args, out=out, err=err, now=lambda: now, checkout=checkout)
    return code, out.getvalue(), err.getvalue()


def test_show_before_the_store_exists_says_so(config: Path, checkout: Path) -> None:
    """#170: a read-only open of a missing store raised sqlite3.OperationalError,
    which the OSError handler did not catch, so `gate show` printed a traceback."""
    assert not (state(config) / "executions.sqlite3").exists()
    code, out, err = ilmar("gate", "show", "--config", str(config), checkout=checkout)
    assert (code, out.strip(), err) == (0, "no execution store yet: no gate records", "")
    assert not (state(config) / "executions.sqlite3").exists()  # showing created nothing


@pytest.mark.parametrize(
    "make",
    [
        lambda p: p.write_bytes(b"not a database, " * 64),  # a file SQLite rejects
        lambda p: p.mkdir(),  # a directory where the store should be
    ],
    ids=["not-a-database", "a-directory"],
)
def test_show_reports_a_store_that_exists_but_cannot_be_read(
    config: Path, checkout: Path, make: Any
) -> None:
    """#180 review: anything at the store's path that is not a readable store is an
    error (exit 3), never "no store yet"."""
    state(config).mkdir()
    make(state(config) / "executions.sqlite3")
    code, out, err = ilmar("gate", "show", "--config", str(config), checkout=checkout)
    assert (code, out) == (3, "")
    assert err.startswith("error: the execution store cannot be read")


def test_a_person_records_shows_and_revokes_a_gate(config: Path, checkout: Path) -> None:
    code, out, err = ilmar("gate", "record", "--config", str(config), "--as", "alice", *RECORD,
                           checkout=checkout)  # fmt: skip
    assert (code, err) == (0, "")
    assert "recorded: the supervised gate, for repository 987654321" in out
    assert "checked the form and the fixture only" in out  # never claims more
    code, out, _ = ilmar("gate", "show", "--config", str(config), checkout=checkout)
    digest = hashlib.sha256((checkout / FIXTURE).read_bytes()).hexdigest()
    assert code == 0
    assert out.startswith("#1 supervised active: repository 987654321")
    assert f"sha256:{digest}" in out
    assert "pull/130 at 0123456789abcdef0123456789abcdef01234567" in out
    code, _, err = ilmar("gate", "record", "--config", str(config), "--as", "alice", *RECORD,
                         checkout=checkout)  # fmt: skip
    assert (code, "already active" in err) == (3, True)
    code, out, _ = ilmar("gate", "revoke", "--config", str(config), "--as", "bob",
                         "--mode", "supervised", checkout=checkout,
                         now=NOW + timedelta(minutes=1))  # fmt: skip
    assert code == 0
    assert "revoked" in out
    code, out, _ = ilmar("gate", "show", "--config", str(config), checkout=checkout)
    assert "#1 supervised revoked 2026-03-01T12:01:00+00:00 by bob" in out
    with SQLiteExecutionStore(state(config) / "executions.sqlite3") as store:
        gates = [e for e in store.events() if e.type.value.startswith("instance.gate")]
    assert [(e.type, e.actor.kind, e.actor.ref) for e in gates] == [
        (EventType.INSTANCE_GATE_RECORDED, ActorKind.HUMAN, "alice"),
        (EventType.INSTANCE_GATE_REVOKED, ActorKind.HUMAN, "bob"),
    ]
    assert gates[0].data["fixture_sha256"] == digest


def test_revoking_without_a_record_is_refused(config: Path, checkout: Path) -> None:
    code, _, err = ilmar("gate", "revoke", "--config", str(config), "--as", "bob",
                         "--mode", "supervised", checkout=checkout)  # fmt: skip
    assert (code, "no active supervised gate record" in err) == (3, True)


@pytest.mark.parametrize(
    ("fixture", "message"),
    [
        ({"provenance": "synthetic", "claude_code_version": "2.1.318"}, "recorded fixture"),
        ({"provenance": "recorded", "claude_code_version": "2.1.302"}, "another agent version"),
        ({"claude_code_version": "2.1.318"}, "recorded fixture"),
        (None, "not JSON"),
    ],
)
def test_the_fixture_must_be_recorded_for_the_same_version(
    config: Path, checkout: Path, fixture: dict[str, str] | None, message: str
) -> None:
    (checkout / FIXTURE).write_text("not json" if fixture is None else json.dumps(fixture))
    code, _, err = ilmar("gate", "record", "--config", str(config), "--as", "alice", *RECORD,
                         checkout=checkout)  # fmt: skip
    assert (code, message in err) == (3, True)
    assert not (state(config) / "executions.sqlite3").exists()


@pytest.mark.parametrize(
    ("flag", "value", "message"),
    [
        ("--fixture", "../outside.json", "under tests/fixtures/"),
        ("--fixture", "/etc/passwd", "inside this checkout"),
        ("--fixture", "tests/fixtures/missing.json", "cannot be read"),
        ("--agent-version", "2.1", "another agent version"),
        ("--evidence", "https://example.com/pull/1", "pull request URL"),
        ("--evidence-commit", "0123456", "40-character"),
        ("--evidence-commit", "0123456789ABCDEF0123456789ABCDEF01234567", "40-character"),
        ("--live-test", "https://github.com/o/r/pull/1", "Actions run URL"),
        ("--repository", "not a repository", "owner/name"),
        ("--repository-id", "0", "positive integer"),
    ],
)
def test_bad_evidence_is_refused(
    config: Path, checkout: Path, flag: str, value: str, message: str
) -> None:
    argv = list(RECORD)
    argv[argv.index(flag) + 1] = value
    code, _, err = ilmar("gate", "record", "--config", str(config), "--as", "alice", *argv,
                         checkout=checkout)  # fmt: skip
    assert code == 3
    assert message in err


def test_the_repository_id_must_be_the_configured_one(config: Path, checkout: Path) -> None:
    config.write_text(config.read_text() + "\n[autonomy]\nrepository_id = 111\n")
    code, _, err = ilmar("gate", "record", "--config", str(config), "--as", "alice", *RECORD,
                         checkout=checkout)  # fmt: skip
    assert (code, "not the configured [autonomy] repository_id 111" in err) == (3, True)


def test_a_stored_gate_record_cannot_be_removed_or_rewritten(config: Path, checkout: Path) -> None:
    ilmar("gate", "record", "--config", str(config), "--as", "alice", *RECORD, checkout=checkout)
    path = state(config) / "executions.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        for statement in ("DELETE FROM gate_record",
                          "UPDATE gate_record SET evidence = '{}'",
                          "UPDATE gate_record SET recorded_by = 'mallory'"):  # fmt: skip
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)
        conn.execute("UPDATE gate_record SET revoked_at = 'x', revoked_by = 'y'")  # once
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE gate_record SET revoked_at = NULL, revoked_by = NULL")


# -- trial authorization (ADR-0041) -----------------------------------------------------

SUPERVISED = """
[autonomy]
mode = "supervised"
repository_id = 987654321
[budget]
daily_usd = 20.0
monthly_usd = 100.0
reserve_per_execution_usd = 1.0
provider_cap_attested_usd = 50.0
kill_switch_file = "/tmp/ilmar-test-KILL"
"""
TRIAL = [
    "--repository-id", "987654321", "--repository", "someone/ilmar-disposable",
    "--agent-version", "2.1.318", "--max-executions", "3", "--max-spend-usd", "5",
    "--hours", "24", "--purpose", "https://github.com/Obtuse8053/Ilmar/issues/93",
    "--disposable",
]  # fmt: skip


@pytest.fixture
def supervised(config: Path) -> Path:
    text = config.read_text().replace("your-account/your-project", "someone/ilmar-disposable")
    text = text.replace(
        'api_key_env = "ANTHROPIC_API_KEY" }',
        'api_key_env = "ANTHROPIC_API_KEY", expected_version = "2.1.318" }',
    )
    config.write_text(text + SUPERVISED)
    return config


def test_a_trial_is_authorized_shown_and_ended(supervised: Path, checkout: Path) -> None:
    code, out, err = ilmar("gate", "trial", "--config", str(supervised), "--as", "alice",
                           *TRIAL, checkout=checkout)  # fmt: skip
    assert (code, err) == (0, ""), err
    assert "until 2026-03-02T12:00:00+00:00" in out
    assert "it is not a gate record" in out
    code, out, _ = ilmar("gate", "show", "--config", str(supervised), checkout=checkout)
    assert "trial #1 unrevoked: repository 987654321" in out
    assert "no gate records" in out
    code, out, _ = ilmar("gate", "end-trial", "--config", str(supervised), "--as", "bob",
                         checkout=checkout)  # fmt: skip
    assert code == 0
    code, out, _ = ilmar("gate", "show", "--config", str(supervised), checkout=checkout)
    assert "trial #1 revoked" in out


def test_end_trial_leaves_a_request_while_a_loop_holds_the_instance(
    supervised: Path, checkout: Path
) -> None:
    """ADR-0047 §1: the store is not written; the running loop gets one request
    that names the unrevoked trial, and a second submitter sees the first."""
    ilmar("gate", "trial", "--config", str(supervised), "--as", "alice", *TRIAL,
          checkout=checkout)  # fmt: skip
    lock = InstanceLock.acquire(WorkspaceLayout.under(state(supervised)))
    try:
        code, out, err = ilmar("gate", "end-trial", "--config", str(supervised), "--as", "bob",
                               checkout=checkout)  # fmt: skip
        again, out_again, _ = ilmar("gate", "end-trial", "--config", str(supervised),
                                    "--as", "carol", checkout=checkout)  # fmt: skip
        record, _, record_err = ilmar("gate", "record", "--config", str(supervised),
                                      "--as", "alice", *RECORD, checkout=checkout)  # fmt: skip
    finally:
        lock.release()
    assert (code, err) == (0, ""), err
    assert out.startswith("requested (q-")
    assert "revoke trial #1" in out
    assert "exit 3" in out
    assert (again, "by bob" in out_again) == (0, True)
    assert (record, "cannot own this instance" in record_err) == (3, True)  # lock-only
    _, shown, _ = ilmar("gate", "show", "--config", str(supervised), checkout=checkout)
    assert "trial #1 unrevoked" in shown  # the command wrote nothing
    layout = WorkspaceLayout.under(state(supervised))
    inbox = operator_requests.open_operator_inbox(layout, create=False)
    try:
        request = operator_requests.read_request(inbox, "end-trial").request
    finally:
        os.close(inbox)
    assert request is not None
    assert (request.actor, request.trial) == ("bob", 1)


def test_end_trial_without_an_unrevoked_trial_leaves_no_request(
    supervised: Path, checkout: Path
) -> None:
    state(supervised).mkdir(exist_ok=True)
    with closing(SQLiteExecutionStore(state(supervised) / "executions.sqlite3")):
        pass
    lock = InstanceLock.acquire(WorkspaceLayout.under(state(supervised)))
    try:
        code, _, err = ilmar("gate", "end-trial", "--config", str(supervised), "--as", "bob",
                             checkout=checkout)  # fmt: skip
    finally:
        lock.release()
    assert (code, "no unrevoked trial" in err) == (3, True)
    assert not (state(supervised) / "coordinator" / "requests" / "operator"
                / "end-trial.json").exists()  # fmt: skip


@pytest.mark.parametrize(
    ("flag", "value", "message"),
    [
        ("--repository-id", "111", "not the configured [autonomy] repository_id"),
        ("--hours", "73", "at most 72"),
        ("--hours", "0", "at most 72"),
        ("--max-spend-usd", "60", "attested provider cap"),
        ("--max-spend-usd", "0.5", "below one attempt"),
        ("--max-executions", "21", "1 to 20"),
        ("--repository", "Obtuse8053/Ilmar", "Ilmar's own repository"),
        ("--purpose", "https://example.com/x", "Gate 1"),
    ],
)
def test_a_trial_outside_its_bounds_is_refused(
    supervised: Path, checkout: Path, flag: str, value: str, message: str
) -> None:
    argv = list(TRIAL)
    argv[argv.index(flag) + 1] = value
    code, _, err = ilmar("gate", "trial", "--config", str(supervised), "--as", "alice", *argv,
                         checkout=checkout)  # fmt: skip
    assert code == 3
    assert message in err


def test_a_trial_needs_the_disposable_attestation(supervised: Path, checkout: Path) -> None:
    argv = [a for a in TRIAL if a != "--disposable"]
    with pytest.raises(SystemExit):
        ilmar("gate", "trial", "--config", str(supervised), "--as", "alice", *argv,
              checkout=checkout)  # fmt: skip


def test_a_trial_needs_supervised_mode(config: Path, checkout: Path) -> None:
    code, _, err = ilmar("gate", "trial", "--config", str(config), "--as", "alice", *TRIAL,
                         checkout=checkout)  # fmt: skip
    assert (code, "needs [autonomy] mode" in err) == (3, True)


# -- the Gate 2 rehearsal (ADR-0046) ------------------------------------------------------

REHEARSAL = [
    "--repository-id", "987654321", "--repository", "someone/ilmar-disposable",
    "--agent-version", "2.1.318", "--max-executions", "3", "--max-spend-usd", "5",
    "--expires-in", "48h", "--max-restarts", "4", "--workspace-cap-usd", "10",
    "--supervisor", "systemd", "--disposable",
    "--authorization", "https://github.com/Obtuse8053/Ilmar/issues/96#issuecomment-123",
]  # fmt: skip


def rehearse(config: Path, checkout: Path, argv: list[str]) -> tuple[int, str, str]:
    return ilmar("gate", "rehearsal", "--config", str(config), "--as", "alice", *argv,
                 checkout=checkout)  # fmt: skip


@pytest.fixture
def gated(supervised: Path, checkout: Path) -> Path:
    code, _, err = ilmar("gate", "record", "--config", str(supervised), "--as", "alice", *RECORD,
                         checkout=checkout)  # fmt: skip
    assert code == 0, err
    return supervised


def test_a_rehearsal_is_authorized_shown_and_ended(gated: Path, checkout: Path) -> None:
    code, out, err = rehearse(gated, checkout, REHEARSAL)
    assert (code, err) == (0, ""), err
    assert out.startswith("authorized: Gate 2 rehearsal for repository 987654321")
    assert "until 2026-03-03T12:00:00+00:00" in out
    assert "at most 4 start(s) under systemd, workspace cap 10.00 USD" in out
    assert "it is not a gate record" in out
    code, out, _ = ilmar("gate", "show", "--config", str(gated), checkout=checkout)
    assert "trial #1 (gate2-rehearsal) unrevoked" in out
    assert "issues/96#issuecomment-123" in out
    assert out.count("supervised active") == 1  # Gate 1's record only
    code, _, err = rehearse(gated, checkout, REHEARSAL)
    assert (code, "already in force" in err) == (3, True)
    code, _, _ = ilmar("gate", "end-trial", "--config", str(gated), "--as", "bob",
                       checkout=checkout)  # fmt: skip
    assert code == 0


def test_a_rehearsal_before_gate_1_is_refused(supervised: Path, checkout: Path) -> None:
    code, _, err = rehearse(supervised, checkout, REHEARSAL)
    assert (code, "needs an unrevoked Gate 1 record" in err) == (3, True), err


def test_a_rehearsal_after_gate_1_was_revoked_is_refused(gated: Path, checkout: Path) -> None:
    ilmar("gate", "revoke", "--config", str(gated), "--as", "alice", "--mode", "supervised",
          checkout=checkout)  # fmt: skip
    code, _, err = rehearse(gated, checkout, REHEARSAL)
    assert (code, "needs an unrevoked Gate 1 record" in err) == (3, True), err


@pytest.mark.parametrize("flag", [a for a in REHEARSAL if a.startswith("--")])
def test_every_term_of_a_rehearsal_must_be_given(
    gated: Path, checkout: Path, flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = list(REHEARSAL)
    at = argv.index(flag)
    del argv[at : at + (1 if flag == "--disposable" else 2)]
    with pytest.raises(SystemExit):
        rehearse(gated, checkout, argv)
    assert f"required: {flag}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flag", "value", "message"),
    [
        ("--repository-id", "111", "not the configured [autonomy] repository_id"),
        ("--expires-in", "73h", "--expires-in must be more than 0 and at most 72"),
        ("--expires-in", "0h", "at most 72"),
        ("--max-executions", "21", "1 to 20"),
        ("--max-restarts", "0", "1 to 10"),
        ("--max-restarts", "11", "1 to 10"),
        ("--workspace-cap-usd", "51", "provider_cap_attested_usd"),
        ("--workspace-cap-usd", "4", "may not exceed --workspace-cap-usd"),
        ("--workspace-cap-usd", "nan", "must be finite"),
        ("--max-spend-usd", "0.5", "below one attempt"),
        ("--agent-version", "2.1.319", "is for agent 2.1.318"),
        ("--authorization", "https://github.com/Obtuse8053/Ilmar/issues/96", "a comment on"),
        ("--authorization", "https://github.com/Obtuse8053/Ilmar/issues/93#issuecomment-1",
         "a comment on"),
        ("--authorization", "https://github.com/someone/Ilmar/issues/96#issuecomment-1",
         "a comment on"),
    ],
)  # fmt: skip
def test_a_rehearsal_outside_its_bounds_is_refused(
    gated: Path, checkout: Path, flag: str, value: str, message: str
) -> None:
    argv = list(REHEARSAL)
    argv[argv.index(flag) + 1] = value
    code, _, err = rehearse(gated, checkout, argv)
    assert (code, message in err) == (3, True), err


@pytest.mark.parametrize("value", ["48", "2d", "-1h", "1e1h"])
def test_the_expiry_names_its_unit(gated: Path, checkout: Path, value: str) -> None:
    argv = list(REHEARSAL)
    argv[argv.index("--expires-in") + 1] = value
    with pytest.raises(SystemExit):
        rehearse(gated, checkout, argv)


# -- the autonomous gate (ADR-0050) ----------------------------------------------------------

AUTONOMOUS = ["--mode", "autonomous", *RECORD[2:]]


def gate(config: Path, checkout: Path, command: str, *argv: str,
         now: datetime = NOW) -> tuple[int, str, str]:  # fmt: skip
    return ilmar("gate", command, "--config", str(config), *argv, checkout=checkout, now=now)


@pytest.fixture
def approved(config: Path, checkout: Path) -> Path:
    """Gate 1 is on record and the target is configured."""
    config.write_text(config.read_text() + "\n[autonomy]\nrepository_id = 987654321\n")
    assert gate(config, checkout, "record", "--as", "alice", *RECORD)[0] == 0
    return config


def test_an_autonomous_record_needs_attended_work_or_a_rehearsal(
    approved: Path, checkout: Path
) -> None:
    code, _, err = gate(approved, checkout, "record", "--as", "alice", *AUTONOMOUS)
    assert (code, "0 of the 5 attended executions" in err) == (3, True)
    assert "autonomous" not in gate(approved, checkout, "show")[1]


def test_an_autonomous_record_needs_the_configured_repository(config: Path, checkout: Path) -> None:
    code, _, err = gate(config, checkout, "record", "--as", "alice", *AUTONOMOUS)
    assert (code, "needs [autonomy] repository_id" in err) == (3, True)


def test_a_person_records_reviews_and_revokes_the_autonomous_gate(
    approved: Path, checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, _, err = gate(approved, checkout, "review", "--as", "alice")
    assert (code, "no active autonomous gate record to review" in err) == (3, True)
    monkeypatch.setattr(gate_review, "record_blocker", lambda *_: None)
    code, out, err = gate(approved, checkout, "record", "--as", "alice", *AUTONOMOUS)
    assert (code, err) == (0, "")
    assert "holds until 2026-05-30 (UTC)" in out
    later = NOW + timedelta(days=60)
    code, out, err = gate(approved, checkout, "review", "--as", "bob", now=later)
    assert (code, err) == (0, "")
    assert "since 2026-03-01" in out
    assert "suspensions     none" in out
    assert "now holds until 2026-07-29 (UTC)" in out
    shown = gate(approved, checkout, "show")[1]
    assert "last reviewed 2026-04-30T12:00:00+00:00 by bob; holds until 2026-07-29" in shown
    code, _, _ = gate(approved, checkout, "revoke", "--as", "bob", "--mode", "autonomous",
                      now=later)  # fmt: skip
    assert code == 0
    shown = gate(approved, checkout, "show")[1]
    assert "#1 supervised active" in shown  # Gate 1 stays
    assert "#2 autonomous revoked" in shown


@pytest.mark.parametrize(
    ("spend", "shown"),
    [("8", "8 USD"), ("2.5", "2.50 USD"), ("2.123456", "2.123456 USD"), ("10.05", "10.05 USD")],
)
def test_show_gives_the_spending_limit_in_dollars(
    supervised: Path, checkout: Path, spend: str, shown: str
) -> None:
    argv = list(TRIAL)
    argv[argv.index("--max-spend-usd") + 1] = spend
    code, _, err = ilmar("gate", "trial", "--config", str(supervised), "--as", "alice", *argv,
                         checkout=checkout)  # fmt: skip
    assert (code, err) == (0, ""), err
    code, out, _ = ilmar("gate", "show", "--config", str(supervised), checkout=checkout)
    assert code == 0
    assert f"3 execution(s), {shown}, 2026-03-01" in out
    assert "micro-USD" not in out


@pytest.mark.parametrize(
    ("micros", "shown"),
    [(8_000_000, "8"), (2_500_000, "2.50"), (2_123_456, "2.123456"), (1, "0.000001"),
     (100_000_000, "100"), (2_010_000, "2.01")],
)  # fmt: skip
def test_amounts_are_whole_dollars_or_every_decimal(micros: int, shown: str) -> None:
    assert cli_gate._usd(micros) == shown
