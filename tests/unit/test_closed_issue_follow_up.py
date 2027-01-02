# SPDX-License-Identifier: Apache-2.0
"""A merged change request whose issue GitHub already closed (#98).

``Closes #<n>`` in the pull request makes GitHub close the issue on merge,
before Ilmar's next pass. The follow-up must still complete the task and
remove Ilmar's claim label and claim comment from the closed issue.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_support import REPO, make_setup
from ilmar.adapters.github import GitHubClient, GitHubTaskProvider
from ilmar.domain.changes import ChangeRequest, ChangeRequestState
from ilmar.domain.ledger import OperationKind, ResourceKind, ResourceStatus, operation_key

from fake_github import TOKEN, FakeGitHub

READY, CLAIMED = "ilmar:ready", "ilmar:claimed"


@pytest.mark.parametrize("merged", [True, False])
def test_follow_up_releases_a_closed_issue(tmp_path: Path, merged: bool) -> None:
    api = FakeGitHub("owner/repo")
    issue = api.add_issue(1, labels={READY}, body="Make src/app.py print 'fixed'.")
    setup = make_setup(tmp_path)
    setup.components.task_provider = GitHubTaskProvider(
        GitHubClient(TOKEN, transport=api), repository="owner/repo", instance_id="inst"
    )
    coordinator = setup.coordinator()
    coordinator.run_once()
    assert CLAIMED in issue.labels
    assert any("ilmar:claim" in c["body"] for c in api.comments[1])

    (resource,) = [
        r for r in setup.store.resources(execution_id="e1") if r.kind is ResourceKind.CHANGE_REQUEST
    ]
    upsert = setup.store.operation(operation_key(OperationKind.UPSERT_CHANGE_REQUEST, "e1", 1))
    assert upsert is not None
    assert resource.identity is not None
    request = ChangeRequest(REPO, resource.identity, upsert.result["url"], resource.name, "main")
    assert setup.scm.change_request_state(request) is ChangeRequestState.OPEN
    setup.scm.finish_change_request(request, merged=merged)
    issue.state = "closed"  # GitHub closed it on merge, or a person did

    report = coordinator.run_once()

    assert report.completed_tasks == (("e1",) if merged else ())
    (after,) = [
        r for r in setup.store.resources(execution_id="e1") if r.kind is ResourceKind.CHANGE_REQUEST
    ]
    assert after.status is ResourceStatus.RELEASED
    assert CLAIMED not in issue.labels
    assert not any("ilmar:claim" in c["body"] for c in api.comments[1])
    assert issue.state == "closed"  # never reopened
    assert setup.store.get("e2") is None  # a closed issue is not picked again
