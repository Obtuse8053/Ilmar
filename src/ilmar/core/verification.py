# SPDX-License-Identifier: Apache-2.0
"""VERIFYING: independent checks on a frozen candidate (ADR-0010, ADR-0018).

The :class:`Verifier` decides only from evidence Ilmar produces itself:

1. **Independent checks** read the candidate's diff (``changed_paths``) as
   data against the policy's path classes. Nothing is executed.
2. If CI configuration changed, nothing of the candidate runs, and the
   verdict is ``REJECTED_CI_CONFIG``: a human must take over (ADR-0010 §5).
3. Otherwise each **job** of the policy gets its own fresh checkout of the
   candidate revision and its own fresh sandbox: network ``NONE``, no
   credential, the policy's image and limits. The job's commands run there in
   order and share that checkout and sandbox, like the steps of a CI job; no
   two jobs ever share files or processes (the isolation boundary, ADR-0018).
   Pass or fail comes only from the exit status and timeout the harness
   measures. Output is reduced to a digest; reports the candidate writes are
   never read.
   Before either, when secrets are configured, a fresh checkout of the
   candidate is scanned for them (#110, ADR-0038). A finding gives
   ``REJECTED_CANDIDATE_SECRET`` and nothing of the candidate runs.
4. The verdict follows the ADR-0010 §5 table. The agent's own report is kept
   in the record, labelled as reported, and never influences the verdict.

The record is appended to the execution store before it is returned.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from ilmar.core.event_context import PassEvents
from ilmar.core.layout import WorkspaceLayout
from ilmar.core.lifetimes import verification_sandbox_lifetime
from ilmar.core.naming import verification_container_name
from ilmar.core.safe_fs import directory_identity, ensure_directory
from ilmar.core.secret_scan import SecretScanner, symlink_targets
from ilmar.domain.agent import AgentResult
from ilmar.domain.changes import CandidateRevision, RepositoryRef
from ilmar.domain.errors import ContainmentError, ProviderError
from ilmar.domain.execution import Execution, ExecutionState
from ilmar.domain.ledger import Fence
from ilmar.domain.safety_controls import touched
from ilmar.domain.verification import (
    STANDARDS_CHECK,
    AgentReport,
    CheckClass,
    CheckEvidence,
    EvidenceRecord,
    Independence,
    Verdict,
    VerificationCommand,
    VerificationPolicy,
    matching,
)
from ilmar.domain.workspace import (
    CommandResult,
    ContainerHandle,
    ContainerSpec,
    NetworkPolicy,
    ResourceOwner,
)
from ilmar.ports.container_runtime import ContainerRuntime
from ilmar.ports.execution_store import ExecutionStore
from ilmar.ports.source_control import SourceControlProvider

REVIEW_LABEL = "ilmar:needs-human-review"
_SUMMARY_LIMIT = 2000
_DETAIL_LIMIT = 200
SECRET_SCAN_CHECK = "candidate-secrets"  # noqa: S105 - a check name, not a secret
SAFETY_CHECK = "safety-controls"
CANDIDATE_DIRECTORY = ".candidate"
"""The run's own checkout for the secret scan and the safety-control check. Never
a job name (jobs start with a letter or digit), so never a job's checkout."""


@dataclass(frozen=True)
class _PathClasses:
    """The changed paths of a candidate in each path class, as they may be recorded."""

    protected_shown: tuple[str, ...]
    influencing_shown: tuple[str, ...]
    ci_shown: tuple[str, ...]


class Verifier:
    def __init__(
        self,
        *,
        source_control: SourceControlProvider,
        runtime: ContainerRuntime,
        store: ExecutionStore,
        layout: WorkspaceLayout,
        policy: VerificationPolicy,
        instance_id: str,
        clock: Callable[[], datetime],
        fence: Fence | None = None,
        events: PassEvents | None = None,
        scanner: SecretScanner | None = None,
    ) -> None:
        self._source_control = source_control
        self._runtime = runtime
        self._store = store
        self._layout = layout
        self._policy = policy
        self._instance = instance_id
        self._clock = clock
        self._fence = fence  # evidence is a fenced write once a coordinator owns the store
        self._events = events
        self._scanner = SecretScanner.empty() if scanner is None else scanner

    def verify(
        self,
        *,
        execution: Execution,
        repository: RepositoryRef,
        candidate: CandidateRevision,
        agent_result: AgentResult,
        owner: ResourceOwner,
        run: int = 1,
    ) -> EvidenceRecord:
        """Verify ``candidate`` for ``execution``; append and return the evidence."""
        _check_inputs(execution, candidate, owner)
        paths = self._classify_paths(candidate)
        ci_changed = bool(paths.ci_shown)
        secrets, safety = self._pre_run_checks(execution, repository, candidate, run, ci_changed)
        checks = [c for c in (secrets, safety) if c is not None] + _path_checks(paths)
        reasons = _review_reasons(paths, safety)
        verdict = _early_verdict(secrets, safety, ci_changed)
        if verdict is None:
            checks += self._run_candidate_checks(execution, repository, candidate, owner, run)
            checks, reasons = self._judge_standards_on_base(
                execution, repository, candidate, owner, run, checks, reasons
            )
            verdict = _verdict_after_checks(checks, reasons)
        record = EvidenceRecord(
            execution_id=execution.id,
            attempt=execution.attempt,
            recorded_at=self._clock(),
            base_revision=candidate.base_revision,
            candidate_revision=candidate.revision,
            policy_digest=self._policy.digest(),
            checks=tuple(checks),
            protected_paths=paths.protected_shown,
            check_influencing_paths=paths.influencing_shown,
            ci_config_paths=paths.ci_shown,
            independence=_independence(paths),
            verdict=verdict,
            requires_human_review=bool(reasons),
            review_reasons=tuple(reasons),
            agent_report=AgentReport(
                agent_result.outcome.value, agent_result.summary[:_SUMMARY_LIMIT]
            ),
            run=run,
        )
        self._append_evidence(record)
        return record

    def _append_evidence(self, record: EvidenceRecord) -> None:
        context = (
            self._events.context(self._fence)
            if self._events is not None and self._fence is not None
            else None
        )
        self._store.append_evidence(record, fence=self._fence, context=context)

    def _classify_paths(self, candidate: CandidateRevision) -> _PathClasses:
        # Classification uses the real paths. What is recorded never repeats a path
        # whose name holds a configured secret (ADR-0038 §2): such a candidate is
        # rejected, and its evidence is still kept.
        policy = self._policy
        shown = self._scanner.shown_path
        changed = candidate.changed_paths
        return _PathClasses(
            protected_shown=tuple(shown(p) for p in matching(changed, policy.protected_paths)),
            influencing_shown=tuple(
                shown(p) for p in matching(changed, policy.check_influencing_paths)
            ),
            ci_shown=tuple(shown(p) for p in matching(changed, policy.ci_config_paths)),
        )

    def _pre_run_checks(
        self,
        execution: Execution,
        repository: RepositoryRef,
        candidate: CandidateRevision,
        run: int,
        ci_changed: bool,
    ) -> tuple[CheckEvidence | None, CheckEvidence | None]:
        """The secret scan and the safety-control check, both on one fresh checkout of
        the candidate, before any of its code runs. ``None`` for a check that is not
        configured, or for both when no checkout is needed."""
        needs_checkout = bool(self._scanner) or bool(self._policy.safety_controls)
        # The run directory is made whenever a checkout is needed, and also when CI
        # configuration did not change, as the run's own directory.
        run_directory = (
            self._new_run_directory(execution, run) if needs_checkout or not ci_changed else None
        )
        if run_directory is None or not needs_checkout:
            return None, None
        checkout = self._checkout_candidate(repository, candidate, run_directory)
        return self._scan_candidate(candidate, checkout), self._safety_check(candidate, checkout)

    # -- the secret scan (#110) -----------------------------------------------------

    def _checkout_candidate(
        self, repository: RepositoryRef, candidate: CandidateRevision, run_directory: Path
    ) -> Path:
        """A fresh checkout of the frozen candidate, exactly as it would be published."""
        checkout = run_directory / CANDIDATE_DIRECTORY
        self._source_control.checkout_revision(
            repository, revision=candidate.revision, destination=checkout
        )
        if directory_identity(checkout, root=self._layout.workspaces_root) is None:
            raise ProviderError(f"candidate checkout {checkout} vanished")
        return checkout

    def _scan_candidate(self, candidate: CandidateRevision, checkout: Path) -> CheckEvidence | None:
        """Look for the deployment's secrets before any of the candidate's code runs.
        ``None`` when no secret is configured. The evidence names variables,
        encodings and paths only."""
        if not self._scanner:
            return None
        findings = self._scanner.scan_candidate(checkout, candidate.changed_paths)
        if not findings:
            detail = (
                f"none of {len(self._scanner.names)} configured secret(s) in "
                f"{len(candidate.changed_paths)} changed path(s); plain encodings only"
            )
        else:
            listed = "; ".join(f.describe() for f in findings)
            detail = _printable(f"found {listed}")[:_DETAIL_LIMIT]
        return CheckEvidence(
            SECRET_SCAN_CHECK, CheckClass.INDEPENDENT, passed=not findings, detail=detail
        )

    def _safety_check(self, candidate: CandidateRevision, checkout: Path) -> CheckEvidence | None:
        """ADR-0031 §2: does the frozen candidate touch a protected safety control?
        ``None`` when the policy protects none."""
        patterns = self._policy.safety_controls
        if not patterns:
            return None
        links = symlink_targets(checkout, candidate.changed_paths)
        hit = touched(candidate.changed_paths, patterns, link_targets=links)
        shown = tuple(self._scanner.shown_path(p) for p in hit)
        return CheckEvidence(
            SAFETY_CHECK,
            CheckClass.INDEPENDENT,
            passed=not hit,
            detail=_paths_detail("safety-controls", shown),
        )

    def _new_run_directory(self, execution: Execution, run: int) -> Path:
        layout = self._layout
        run_directory = layout.verification_checkout(execution.id, execution.attempt, run)
        if directory_identity(run_directory, root=layout.workspaces_root) is not None:
            # A run's directories are never reused, whatever is (or is not) inside.
            raise ProviderError(f"verification run {run} of {execution.id} already exists")
        ensure_directory(run_directory, root=layout.workspaces_root)
        return run_directory

    # -- candidate-executed checks ---------------------------------------------------

    def _run_candidate_checks(
        self,
        execution: Execution,
        repository: RepositoryRef,
        candidate: CandidateRevision,
        owner: ResourceOwner,
        run: int,
    ) -> list[CheckEvidence]:
        results: list[CheckEvidence] = []
        for job, commands in self._policy.jobs():
            results += self._run_job(
                execution,
                repository,
                owner,
                run,
                job,
                commands,
                revision=candidate.revision,
            )
        return results

    def _judge_standards_on_base(
        self,
        execution: Execution,
        repository: RepositoryRef,
        candidate: CandidateRevision,
        owner: ResourceOwner,
        run: int,
        checks: list[CheckEvidence],
        reasons: list[str],
    ) -> tuple[list[CheckEvidence], list[str]]:
        """ADR-0056 §6: a failed standards check is judged against the base revision, run in a
        sandbox of its own. That happens only when the standards check failed normally and no
        other required check failed; otherwise the checks and reasons come back unchanged."""
        base_command = self._policy.base_check()
        index = next((i for i, c in enumerate(checks) if c.name == STANDARDS_CHECK), None)
        if base_command is None or index is None:
            return checks, reasons
        standards = checks[index]
        failed_normally = standards.exit_code not in (None, 0) and not standards.timed_out
        others_failed = any(c.required and not c.passed for i, c in enumerate(checks) if i != index)
        if not failed_normally or others_failed:
            return checks, reasons
        (base,) = self._run_job(
            execution,
            repository,
            owner,
            run,
            base_command.job,
            (base_command,),
            revision=candidate.base_revision,
        )
        judged, reason = _judged_by_base(standards, base)
        base_evidence = replace(base, name=f"{STANDARDS_CHECK} (base)")
        judged_checks = [*checks[:index], judged, *checks[index + 1 :], base_evidence]
        return judged_checks, [*reasons, reason] if reason else reasons

    def _run_job(
        self,
        execution: Execution,
        repository: RepositoryRef,
        owner: ResourceOwner,
        run: int,
        job: str,
        commands: tuple[VerificationCommand, ...],
        *,
        revision: str,
    ) -> list[CheckEvidence]:
        """One job: a fresh checkout and a fresh sandbox, shared by its commands only."""
        handle = self._start_job(
            execution, repository, owner, run, job, commands, revision=revision
        )
        results: list[CheckEvidence] = []
        sandbox_gone = False  # the runtime removed it after a timeout (ADR-0014)
        ended: str | None = None
        try:
            for command in commands:
                if ended is not None:
                    results.append(_not_run(command, ended))
                    continue
                evidence, stopped = self._run_command(handle, command)
                results.append(evidence)
                if stopped:
                    ended = "the job's sandbox stopped unexpectedly"
                elif evidence.timed_out:
                    sandbox_gone = True
                    ended = "the job's sandbox ended after an earlier timeout"
        finally:
            if not sandbox_gone:
                self._stop(handle, owner)
        return results

    def _start_job(
        self,
        execution: Execution,
        repository: RepositoryRef,
        owner: ResourceOwner,
        run: int,
        job: str,
        commands: tuple[VerificationCommand, ...],
        *,
        revision: str,
    ) -> ContainerHandle:
        """A fresh checkout of ``revision`` for ``job``, and its fresh sandbox."""
        layout = self._layout
        checkout = layout.verification_checkout(execution.id, execution.attempt, run) / job
        self._source_control.checkout_revision(repository, revision=revision, destination=checkout)
        identity = directory_identity(checkout, root=layout.workspaces_root)
        if identity is None:
            raise ProviderError(f"verification checkout {checkout} vanished")
        return self._runtime.start(
            ContainerSpec(
                image=self._policy.image,
                host_workspace=checkout,
                name=verification_container_name(
                    self._instance, execution.id, execution.attempt, run, job
                ),
                owner=owner,
                workspace_identity=identity,
                network=NetworkPolicy.NONE,  # always, and no credential (ADR-0011 §7)
                limits=self._policy.limits,
                lifetime_seconds=verification_sandbox_lifetime(commands),
                standards_folder=self._policy.rules.folder if self._policy.rules else None,
            )
        )

    def _run_command(
        self, handle: ContainerHandle, command: VerificationCommand
    ) -> tuple[CheckEvidence, bool]:
        """Run one command in the job's sandbox. The flag is True when the candidate's
        code ended that sandbox while the command ran."""
        try:
            result = self._runtime.run(
                handle, list(command.argv), timeout_seconds=command.timeout_seconds
            )
        except ContainmentError:
            raise
        except ProviderError:
            if self._runtime.is_running(handle):
                raise  # an infrastructure failure, not the candidate's doing
            # The candidate's code can end its own sandbox (for example by
            # killing every process). That fails the check; it is not a
            # reason to produce no evidence.
            return _sandbox_stopped(command), True
        return _evidence(command, result), False

    def _stop(self, handle: ContainerHandle, owner: ResourceOwner) -> None:
        self._runtime.stop(handle, owner=owner)


def _check_inputs(execution: Execution, candidate: CandidateRevision, owner: ResourceOwner) -> None:
    if execution.state is not ExecutionState.VERIFYING:
        raise ValueError(f"execution {execution.id} is {execution.state.value}, not verifying")
    if (execution.base_revision, execution.candidate_revision) != (
        candidate.base_revision,
        candidate.revision,
    ):
        raise ValueError("the candidate is not the one recorded for this attempt")
    if (owner.execution_id, owner.attempt) != (execution.id, execution.attempt):
        raise ValueError("the resource owner belongs to another execution or attempt")


def _path_checks(paths: _PathClasses) -> list[CheckEvidence]:
    return [
        CheckEvidence(
            "ci-config-paths",
            CheckClass.INDEPENDENT,
            passed=not paths.ci_shown,
            detail=_paths_detail("changes CI configuration", paths.ci_shown),
        ),
        CheckEvidence(
            "protected-paths",
            CheckClass.INDEPENDENT,
            passed=True,
            detail=_paths_detail("flags protected paths", paths.protected_shown),
        ),
        CheckEvidence(
            "check-influencing-paths",
            CheckClass.INDEPENDENT,
            passed=True,
            detail=_paths_detail("flags check-influencing paths", paths.influencing_shown),
        ),
    ]


def _review_reasons(paths: _PathClasses, safety: CheckEvidence | None) -> list[str]:
    reasons: list[str] = []
    if safety is not None and not safety.passed:
        reasons.append(safety.detail)  # first: the safety control decides before the paths do
    if paths.ci_shown:
        reasons.append(f"ci-config-modified: {', '.join(paths.ci_shown)}")
    if paths.influencing_shown:
        reasons.append(f"modified-checks: {', '.join(paths.influencing_shown)}")
    if paths.protected_shown:
        reasons.append(f"protected-paths: {', '.join(paths.protected_shown)}")
    return reasons


def _independence(paths: _PathClasses) -> Independence:
    if paths.ci_shown:
        return Independence.CI_CONFIG_MODIFIED
    if paths.influencing_shown:
        return Independence.MODIFIED_CHECKS
    return Independence.UNCHANGED_CHECKS


def _early_verdict(
    secrets: CheckEvidence | None, safety: CheckEvidence | None, ci_changed: bool
) -> Verdict | None:
    """The rejections that come before any of the candidate's code runs; ``None`` when
    the candidate may run."""
    if secrets is not None and not secrets.passed:
        return Verdict.REJECTED_CANDIDATE_SECRET  # nothing of it runs (ADR-0038)
    if safety is not None and not safety.passed:
        return Verdict.REJECTED_PROTECTED_PATH  # nothing of it runs (ADR-0031)
    if ci_changed:
        return Verdict.REJECTED_CI_CONFIG
    return None


def _verdict_after_checks(checks: list[CheckEvidence], reasons: list[str]) -> Verdict:
    if any(c.required and not c.passed for c in checks):
        return Verdict.REJECTED_CHECKS_FAILED
    if reasons:
        return Verdict.PUBLISH_FOR_REVIEW
    return Verdict.PUBLISH


def _evidence(command: VerificationCommand, result: CommandResult) -> CheckEvidence:
    digest = hashlib.sha256(
        result.stdout.encode("utf-8", "replace") + b"\0" + result.stderr.encode("utf-8", "replace")
    ).hexdigest()
    if result.timed_out:
        detail = f"timed out after {command.timeout_seconds:g}s"
    else:
        detail = f"exit {result.exit_code}"
        tail = result.stderr.strip().splitlines()[-1:] if result.exit_code else []
        if tail:
            detail += f"; last stderr line (reported by the candidate): {_printable(tail[0])}"
    return CheckEvidence(
        name=command.name,
        check_class=CheckClass.CANDIDATE_EXECUTED,
        passed=result.exit_code == 0 and not result.timed_out,
        detail=detail,
        command=command.argv,
        exit_code=None if result.timed_out else result.exit_code,
        timed_out=result.timed_out,
        duration_seconds=round(result.duration_seconds, 3),
        output_digest=f"sha256:{digest}",
        required=command.required,
        job=command.job,
    )


def _printable(text: str) -> str:
    """Candidate text made safe to show: no control characters or escape sequences."""
    return "".join(c if c.isprintable() else "\ufffd" for c in text)[:_DETAIL_LIMIT]


def _sandbox_stopped(command: VerificationCommand) -> CheckEvidence:
    return CheckEvidence(
        name=command.name,
        check_class=CheckClass.CANDIDATE_EXECUTED,
        passed=False,
        detail="failed: the sandbox stopped while the command ran",
        command=command.argv,
        required=command.required,
        job=command.job,
    )


def _not_run(command: VerificationCommand, reason: str) -> CheckEvidence:
    return CheckEvidence(
        name=command.name,
        check_class=CheckClass.CANDIDATE_EXECUTED,
        passed=False,
        detail=f"not run: {reason}",
        command=command.argv,
        required=command.required,
        job=command.job,
    )


def _judged_by_base(
    candidate: CheckEvidence, base: CheckEvidence
) -> tuple[CheckEvidence, str | None]:
    """ADR-0056 §6: a failed check the base revision fails too does not reject the candidate.

    Only a normal failure of the base (a non-zero exit, not a timeout) counts. A base that
    passed, timed out or lost its sandbox leaves the candidate's own evidence unchanged.
    The second value is the review reason, or ``None`` when nothing is excused.
    """
    if candidate.passed:
        return candidate, None
    base_failed_normally = base.exit_code not in (None, 0) and not base.timed_out
    if not base_failed_normally:
        return candidate, None
    judged = replace(
        candidate,
        required=False,
        detail=f"{candidate.detail}; the older code breaks the rule too",
    )
    return judged, f"older-code: {candidate.name} fails on the base revision too"


def _paths_detail(what: str, paths: tuple[str, ...]) -> str:
    if not paths:
        return "none"
    shown = ", ".join(paths[:20])
    more = f" and {len(paths) - 20} more" if len(paths) > 20 else ""
    return f"{what}: {shown}{more}"
