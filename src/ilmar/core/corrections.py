# SPDX-License-Identifier: Apache-2.0
"""Corrections: a later run for a task that already has a change request.

Ilmar never takes a task again once it has a change request, so a run for such a
task is a correction of that change request (ADR-0048). The change request is
updated, and its text says which earlier report the correction replaces.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Protocol

from ilmar.domain.errors import LedgerIntegrityError
from ilmar.domain.execution import Execution, ExecutionState
from ilmar.domain.verification import EvidenceRecord


class ExecutionHistory(Protocol):
    """The part of the execution store that corrections read (a subset of its port)."""

    def list_in_states(self, states: Collection[ExecutionState]) -> Sequence[Execution]: ...

    def evidence(self, execution_id: str) -> Sequence[EvidenceRecord]: ...


@dataclass(frozen=True, slots=True)
class Correction:
    """What a change request's text says about the run it corrects."""

    corrects: str
    """The candidate revision of the corrected run's change request."""
    reports: tuple[str, ...]
    """The agent's summary of each earlier successful run, oldest first."""


def earlier_successes(store: ExecutionHistory, execution: Execution) -> list[Execution]:
    """Every ``SUCCEEDED`` execution of the same task that is older than ``execution``,
    oldest first."""
    key = (execution.created_at, execution.id)
    found = [
        e
        for e in store.list_in_states((ExecutionState.SUCCEEDED,))
        if e.task == execution.task and (e.created_at, e.id) < key
    ]
    return sorted(found, key=lambda e: (e.created_at, e.id))


def corrected_run(store: ExecutionHistory, execution: Execution) -> Execution | None:
    """The newest ``SUCCEEDED`` execution of the same task older than ``execution``:
    the change request this run corrects. ``None`` if there is none."""
    earlier = earlier_successes(store, execution)
    return earlier[-1] if earlier else None


def correction_of(store: ExecutionHistory, execution: Execution) -> Correction | None:
    """The correction text part for ``execution``, or ``None`` if it is no correction."""
    corrected = corrected_run(store, execution)
    if corrected is None:
        return None
    if corrected.candidate_revision is None:
        raise LedgerIntegrityError(
            f"{corrected.id}: a published run has no candidate revision to correct"
        )
    reports = earlier_reports(store, earlier_successes(store, execution))
    return Correction(corrects=corrected.candidate_revision, reports=reports)


def earlier_reports(store: ExecutionHistory, executions: Sequence[Execution]) -> tuple[str, ...]:
    """The agent's summary in the evidence of each execution's last attempt, in the
    order given. An execution without such evidence contributes nothing."""
    reports: list[str] = []
    for execution in executions:
        records = [r for r in store.evidence(execution.id) if r.attempt == execution.attempt]
        if records:  # the last record of the last attempt: the verified run's evidence
            reports.append(records[-1].agent_report.summary)
    return tuple(reports)
