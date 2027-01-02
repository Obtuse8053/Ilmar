# SPDX-License-Identifier: Apache-2.0
"""Verification policy and evidence (ADR-0010 §3 to §5, ADR-0018).

The *policy* comes from Ilmar's configuration, never from the candidate. It
names the commands to run in the verification sandbox and three path classes:
protected paths, check-influencing paths and CI-configuration paths. The
*evidence record* is what one verification run produced. It is append-only
once stored, and it is the only basis for publishing.
"""

from __future__ import annotations

import enum
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from ilmar.domain.workspace import ResourceLimits

EVIDENCE_FORMAT = 2
"""Format 2 (#11c, ADR-0022) adds ``run``: the verification run the record belongs to.
Format 1 records (no run) are still read, and re-encode byte for byte, so their
stored digests still verify."""
_LEGACY_FORMAT = 1


class CheckClass(enum.Enum):
    """Who controls what a check runs (ADR-0010 §4)."""

    INDEPENDENT = "independent"
    """Run by Ilmar on the candidate's tree or diff as data; nothing is executed."""
    CANDIDATE_EXECUTED = "candidate-executed"
    """A policy command that runs code the candidate controls, in the sandbox."""


class Independence(enum.Enum):
    """How far the checks that passed were written by someone other than the agent."""

    UNCHANGED_CHECKS = "unchanged-checks"
    MODIFIED_CHECKS = "modified-checks"
    CI_CONFIG_MODIFIED = "ci-config-modified"


class Verdict(enum.Enum):
    """What the evidence allows (the ADR-0010 §5 table)."""

    PUBLISH = "publish"
    PUBLISH_FOR_REVIEW = "publish-for-review"
    """Publish with ``requires_human_review`` and the review label."""
    REJECTED_CHECKS_FAILED = "rejected-checks-failed"
    REJECTED_CI_CONFIG = "rejected-ci-config"
    REJECTED_CANDIDATE_SECRET = "rejected-candidate-secret"  # noqa: S105 - a verdict
    """The candidate holds one of the deployment's own secrets (#110, ADR-0038)."""
    REJECTED_PROTECTED_PATH = "rejected-protected-path"
    """The candidate touches a protected safety control (#92, ADR-0031)."""

    @property
    def publishable(self) -> bool:
        return self in (Verdict.PUBLISH, Verdict.PUBLISH_FOR_REVIEW)


# -- paths -------------------------------------------------------------------------


def path_matches(path: str, pattern: str) -> bool:
    """Match a repository-relative POSIX path against a policy pattern.

    ``dir/`` matches everything below ``dir``. ``**`` matches across
    directories, ``*`` within one directory, ``?`` one character. Everything
    else is literal. Matching is case-sensitive, like git.
    """
    return _compile(pattern).fullmatch(path) is not None


@lru_cache(maxsize=512)
def _compile(pattern: str) -> re.Pattern[str]:
    if not pattern or pattern.startswith("/"):
        raise ValueError(f"invalid path pattern: {pattern!r}")
    if pattern.endswith("/"):
        pattern += "**"
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def matching(paths: Iterable[str], patterns: Iterable[str]) -> tuple[str, ...]:
    pattern_list = tuple(patterns)
    return tuple(sorted(p for p in set(paths) if any(path_matches(p, q) for q in pattern_list)))


DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (
    "**/AGENTS.md",  # agents read these at any depth
    "**/CLAUDE.md",
    ".claude/",  # agent settings and hooks run commands in later sessions
    ".mcp.json",
    ".vscode/",  # editor tasks and devcontainers run on open
    ".devcontainer/",
    "MANIFEST.md",
    "LICENSE",
    "NOTICE",
    "THIRD_PARTY_NOTICES.md",
    "ilmar.toml",
    ".ilmar/",
)
DEFAULT_CHECK_INFLUENCING_PATHS: tuple[str, ...] = (
    "tests/",
    "test/",
    "**/test_*.py",
    "**/*_test.py",
    "**/conftest.py",
    # Tools read nested configuration (ruff per directory, for example), so
    # configuration files count at any depth.
    "**/pyproject.toml",
    "setup.py",
    "**/setup.cfg",
    "**/tox.ini",
    "noxfile.py",
    "**/pytest.ini",
    "**/mypy.ini",
    "**/.mypy.ini",
    "**/ruff.toml",
    "**/.ruff.toml",
    "**/sitecustomize.py",  # imported by every interpreter that finds them
    "**/usercustomize.py",
    "**/*.pth",
    ".coveragerc",
    ".pre-commit-config.yaml",
    "Makefile",
    "**/requirements*.txt",
    "**/*.lock",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "go.mod",
    "go.sum",
    "Cargo.toml",
    "scripts/",
)
DEFAULT_CI_CONFIG_PATHS: tuple[str, ...] = (
    ".github/",
    ".gitlab-ci.yml",
    ".gitlab/",
    ".circleci/",
    "azure-pipelines.yml",
    "Jenkinsfile",
    ".buildkite/",
    ".travis.yml",
    "bitbucket-pipelines.yml",
    ".drone.yml",
    ".woodpecker.yml",
    ".woodpecker/",
    "appveyor.yml",
)


# -- policy ---------------------------------------------------------------------------


DEFAULT_JOB = "default"
STANDARDS_CHECK = "standards"
"""The check of Ilmar's own rules (ADR-0056 §4)."""
_JOB = re.compile(r"^[a-z0-9][a-z0-9-]{0,19}$")


@dataclass(frozen=True, slots=True)
class VerificationCommand:
    """One candidate-executed check: ``argv`` run in its job's verification sandbox.

    Commands with the same ``job`` run in order in one shared checkout and
    sandbox, like the steps of a CI job. Different jobs never share anything
    (ADR-0018).
    """

    name: str
    argv: tuple[str, ...]
    timeout_seconds: float = 600.0
    required: bool = True
    job: str = DEFAULT_JOB

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._:-]{0,63}", self.name):
            raise ValueError(f"invalid check name: {self.name!r}")
        if not _JOB.match(self.job):
            raise ValueError(f"check {self.name}: invalid job name {self.job!r}")
        if not self.argv or not all(isinstance(a, str) and a for a in self.argv):
            raise ValueError(f"check {self.name}: argv must be non-empty strings")
        if self.timeout_seconds <= 0:
            raise ValueError(f"check {self.name}: timeout_seconds must be positive")


@dataclass(frozen=True, slots=True)
class RuleFiles:
    """Ilmar's own rule files for the checks (ADR-0056 §4), from the running release."""

    folder: Path
    digest: str
    """``sha256:`` of the files. It is part of the policy's digest; the folder is not, because it
    differs for each release."""


@dataclass(frozen=True, slots=True)
class VerificationPolicy:
    """What verification runs and how changed paths are classified.

    Defined in Ilmar's configuration; nothing in it comes from the candidate.
    """

    image: str
    commands: tuple[VerificationCommand, ...]
    protected_paths: tuple[str, ...] = DEFAULT_PROTECTED_PATHS
    check_influencing_paths: tuple[str, ...] = DEFAULT_CHECK_INFLUENCING_PATHS
    ci_config_paths: tuple[str, ...] = DEFAULT_CI_CONFIG_PATHS
    limits: ResourceLimits = field(default_factory=ResourceLimits)
    safety_controls: tuple[str, ...] = ()
    """ADR-0031: a candidate touching these is never pushed. Set from the running
    release's list (``ilmar.domain.safety_controls``) and the operator's additions."""
    rules: RuleFiles | None = None
    """ADR-0056 §4: the folder with Ilmar's rule files, read-only in the sandbox."""

    def __post_init__(self) -> None:
        if not self.image:
            raise ValueError("a verification image is required")
        if not self.commands:
            raise ValueError("at least one verification command is required")
        names = [c.name for c in self.commands]
        if len(names) != len(set(names)):
            raise ValueError("check names must be unique")
        for pattern in (
            *self.protected_paths,
            *self.check_influencing_paths,
            *self.ci_config_paths,
            *self.safety_controls,
        ):
            _compile(pattern)

    def jobs(self) -> tuple[tuple[str, tuple[VerificationCommand, ...]], ...]:
        """Commands grouped by job, jobs in order of first appearance."""
        grouped: dict[str, list[VerificationCommand]] = {}
        for command in self.commands:
            grouped.setdefault(command.job, []).append(command)
        return tuple((job, tuple(commands)) for job, commands in grouped.items())

    def base_check(self) -> VerificationCommand | None:
        """ADR-0056 §6: the standards check, run again on the base revision in a sandbox of its
        own. ``None`` without rules or without the check. Its job name is new, so that a
        sandbox name is known before the run starts."""
        standards = next((c for c in self.commands if c.name == STANDARDS_CHECK), None)
        if self.rules is None or standards is None:
            return None
        taken = {c.job for c in self.commands}
        stem = f"{standards.job[:12]}-base"
        job, number = stem, 0
        while job in taken:
            number += 1
            job = f"{stem}{number}"
        return replace(standards, required=False, job=job)

    def sandbox_jobs(self) -> tuple[str, ...]:
        """The name of every job that may get a verification sandbox: those of ``jobs()``, then
        the base check's job (ADR-0056 §6)."""
        base = self.base_check()
        return (*(job for job, _ in self.jobs()), *((base.job,) if base else ()))

    def digest(self) -> str:
        """``sha256:`` of the canonical policy, recorded in every evidence record."""
        canonical = {
            "image": self.image,
            "commands": [
                [c.name, list(c.argv), c.timeout_seconds, c.required, c.job] for c in self.commands
            ],
            "protected_paths": list(self.protected_paths),
            "check_influencing_paths": list(self.check_influencing_paths),
            "ci_config_paths": list(self.ci_config_paths),
            "limits": [self.limits.cpus, self.limits.memory_mb, self.limits.max_processes],
        }
        if self.safety_controls:  # absent before #92: earlier digests are unchanged
            canonical["safety_controls"] = list(self.safety_controls)
        if self.rules is not None:  # absent without rules: earlier digests are unchanged
            canonical["rules"] = self.rules.digest
        text = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


# -- evidence ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CheckEvidence:
    name: str
    check_class: CheckClass
    passed: bool
    detail: str = ""
    command: tuple[str, ...] = ()
    exit_code: int | None = None
    timed_out: bool = False
    duration_seconds: float = 0.0
    output_digest: str | None = None
    """``sha256:`` of stdout and stderr; the output itself is not evidence."""
    required: bool = True
    job: str = ""
    """The verification job (sandbox) a candidate-executed check ran in."""


@dataclass(frozen=True, slots=True)
class AgentReport:
    """What the agent *said*: kept apart from evidence and never a verdict (ADR-0010 §7)."""

    outcome: str
    summary: str


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    execution_id: str
    attempt: int
    recorded_at: datetime
    base_revision: str
    candidate_revision: str
    policy_digest: str
    checks: tuple[CheckEvidence, ...]
    protected_paths: tuple[str, ...]
    check_influencing_paths: tuple[str, ...]
    ci_config_paths: tuple[str, ...]
    independence: Independence
    verdict: Verdict
    requires_human_review: bool
    review_reasons: tuple[str, ...]
    agent_report: AgentReport
    run: int | None = None
    """The verification run of the attempt; ``None`` only for format 1 records."""

    def __post_init__(self) -> None:
        if self.recorded_at.tzinfo is None:
            raise ValueError("recorded_at must be timezone-aware")
        if self.attempt < 1:
            raise ValueError("attempt starts at 1")
        if self.run is not None and self.run < 1:
            raise ValueError("run starts at 1")
        if self.verdict is Verdict.PUBLISH and self.requires_human_review:
            raise ValueError("a record that requires review cannot have verdict PUBLISH")

    def to_json(self) -> str:
        return json.dumps(_encode(self), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> EvidenceRecord:
        data = json.loads(text)
        version = data.get("format")
        if version not in (EVIDENCE_FORMAT, _LEGACY_FORMAT):
            raise ValueError(f"unsupported evidence format: {version!r}")
        run = data.get("run")
        if version == EVIDENCE_FORMAT and (type(run) is not int or run < 1):
            raise ValueError("format 2 evidence needs its run")
        if version == _LEGACY_FORMAT and "run" in data:
            raise ValueError("format 1 evidence has no run")
        return cls(
            execution_id=data["execution_id"],
            attempt=data["attempt"],
            recorded_at=datetime.fromisoformat(data["recorded_at"]),
            base_revision=data["base_revision"],
            candidate_revision=data["candidate_revision"],
            policy_digest=data["policy_digest"],
            checks=tuple(_decode_check(c) for c in data["checks"]),
            protected_paths=tuple(data["protected_paths"]),
            check_influencing_paths=tuple(data["check_influencing_paths"]),
            ci_config_paths=tuple(data["ci_config_paths"]),
            independence=Independence(data["independence"]),
            verdict=Verdict(data["verdict"]),
            requires_human_review=data["requires_human_review"],
            review_reasons=tuple(data["review_reasons"]),
            agent_report=AgentReport(**data["agent_report"]),
            run=run,
        )

    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.to_json().encode()).hexdigest()


def _encode(record: EvidenceRecord) -> dict[str, Any]:
    encoded = _encode_body(record)
    if record.run is None:  # format 1, exactly as it was stored
        return {"format": _LEGACY_FORMAT, **encoded}
    return {"format": EVIDENCE_FORMAT, "run": record.run, **encoded}


def _encode_body(record: EvidenceRecord) -> dict[str, Any]:
    return {
        "execution_id": record.execution_id,
        "attempt": record.attempt,
        "recorded_at": record.recorded_at.isoformat(),
        "base_revision": record.base_revision,
        "candidate_revision": record.candidate_revision,
        "policy_digest": record.policy_digest,
        "checks": [
            {
                "name": c.name,
                "check_class": c.check_class.value,
                "passed": c.passed,
                "detail": c.detail,
                "command": list(c.command),
                "exit_code": c.exit_code,
                "timed_out": c.timed_out,
                "duration_seconds": c.duration_seconds,
                "output_digest": c.output_digest,
                "required": c.required,
                "job": c.job,
            }
            for c in record.checks
        ],
        "protected_paths": list(record.protected_paths),
        "check_influencing_paths": list(record.check_influencing_paths),
        "ci_config_paths": list(record.ci_config_paths),
        "independence": record.independence.value,
        "verdict": record.verdict.value,
        "requires_human_review": record.requires_human_review,
        "review_reasons": list(record.review_reasons),
        "agent_report": {
            "outcome": record.agent_report.outcome,
            "summary": record.agent_report.summary,
        },
    }


def _decode_check(data: Mapping[str, Any]) -> CheckEvidence:
    return CheckEvidence(
        name=data["name"],
        check_class=CheckClass(data["check_class"]),
        passed=data["passed"],
        detail=data["detail"],
        command=tuple(data["command"]),
        exit_code=data["exit_code"],
        timed_out=data["timed_out"],
        duration_seconds=data["duration_seconds"],
        output_digest=data["output_digest"],
        required=data["required"],
        job=data.get("job", ""),
    )
