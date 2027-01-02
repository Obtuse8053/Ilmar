# SPDX-License-Identifier: Apache-2.0
"""Does the pinned Claude Code work through a plain-HTTP gateway? (ADR-0037, #111)

ADR-0037 puts a model gateway in the sandbox's egress sidecar. Claude Code
would reach it at ``ANTHROPIC_BASE_URL=http://<sidecar>`` with a throwaway
per-attempt token, and the real key would never enter the sandbox. Before that
gateway is built, this test checks the one behaviour it depends on, against the
real, pinned Claude Code. No credential and no network are needed: the sandbox
has no network at all, and a stand-in API (``gateway_stub/stub.py``) runs inside
it on ``127.0.0.1``.

It shows that:
* Claude Code accepts a plain-HTTP ``ANTHROPIC_BASE_URL`` and completes a run
  through it, with the settings locations sealed;
* every request carries the throwaway token and nothing else as its credential.

A second test (C1) runs the real topology: the gateway in a separate sidecar
container on the sandbox's private network, the provider on the host. A pass
of the first test alone shows loopback compatibility only.

A third test serves the real API's answer to the capped Gate 1 workspace
(#93) and checks that Ilmar's runner calls it a provider refusal.

It also records the shape of every request (paths, models, ``max_tokens``,
thinking budgets, tool and content-block types, sizes and beta headers; never
prompt text). ADR-0037's request limits and model allow-list are set from that
record.

Needs ``podman``, ``ILMAR_TEST_CLAUDE_IMAGE`` and ``ILMAR_TEST_CLAUDE_VERSION``.
It skips without them unless ``ILMAR_LIVE_REQUIRED=1``. With
``ILMAR_LIVE_REPORT_DIR`` set, the record is written as
``issue-111-gateway-compat.json``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from gateway_policy import BUDGET, POLICY
from ilmar.adapters.claude_code import ClaudeCodeRunner, ClaudeCodeSettings
from ilmar.adapters.claude_code.credential_route import SEALED_PATHS
from ilmar.adapters.podman import GatewaySettings, PodmanRuntime
from ilmar.core.layout import WorkspaceLayout
from ilmar.domain.agent import AgentOutcome, AgentRequest
from ilmar.domain.budget import ModelSpend
from ilmar.domain.workspace import ContainerSpec, NetworkPolicy, ResourceOwner
from live_harness import LiveGuardError, Secret, pinned_claude_version, write_report

from helpers import task
from integration.gateway_support import Provider
from integration.podman_support import (
    PODMAN,
    host_ipv4,
    identity_of,
    make_workspace,
    podman,
    remove_everything,
)

pytestmark = pytest.mark.integration

IMAGE = os.environ.get("ILMAR_TEST_CLAUDE_IMAGE", "")
REQUIRED = os.environ.get("ILMAR_LIVE_REQUIRED") == "1"
NAME = "ilmar-it-gateway-compat"
TOKEN = "ilmar-attempt-0123456789abcdef0123456789abcdef"  # throwaway, like the gateway's
PORT = 18080
STUB = Path(__file__).resolve().parent / "gateway_stub" / "stub.py"
HERE = ".ilmar-gateway"  # in the workspace, so the host can read the log afterwards
NEEDS = "podman, ILMAR_TEST_CLAUDE_IMAGE, ILMAR_TEST_CLAUDE_VERSION"

# Starts the stand-in API, waits for it, then runs the real claude with every
# argument the runner gave. `--version` goes straight to claude.
WRAPPER = f"""#!/bin/sh
if [ "$1" = "--version" ]; then exec claude --version; fi
cd /workspace
PROBE="import socket; socket.create_connection(('127.0.0.1', {PORT}), 1)"
# Its own stdio, so it never holds Claude Code's output stream open.
python3 {HERE}/stub.py {PORT} {HERE}/requests.jsonl "$ANTHROPIC_API_KEY" \
  </dev/null >/dev/null 2>&1 &
for _ in $(seq 1 50); do
  python3 -c "$PROBE" 2>/dev/null && break
  sleep 0.1
done
export ANTHROPIC_BASE_URL=http://127.0.0.1:{PORT}
exec claude "$@"
"""


def version() -> str | None:
    try:
        return pinned_claude_version(os.environ, required=REQUIRED)
    except LiveGuardError as error:
        pytest.fail(str(error))


@pytest.fixture(autouse=True)
def _needs() -> Iterator[None]:
    if not (PODMAN and IMAGE and version()):
        if REQUIRED:
            pytest.fail(f"needs {NEEDS}")
        pytest.skip(f"set {NEEDS}")
    remove_everything(NAME)
    yield
    remove_everything(NAME)


def test_pinned_claude_code_works_through_a_plain_http_gateway(tmp_path: Path) -> None:
    pinned = version()
    assert pinned is not None
    layout = WorkspaceLayout.under(tmp_path.resolve() / "state")
    layout.workspaces_root.mkdir(parents=True)
    workspace = make_workspace(layout, "gateway")
    helper = workspace / HERE
    helper.mkdir()
    (helper / "stub.py").write_text(STUB.read_text())
    (helper / "claude-via-gateway").write_text(WRAPPER)
    (helper / "claude-via-gateway").chmod(0o755)
    owner = ResourceOwner(instance_id="it", execution_id="gw", attempt=1, token="tok-gw")
    runtime = PodmanRuntime(layout=layout)
    handle = runtime.start(
        ContainerSpec(image=IMAGE, host_workspace=workspace, name=NAME, owner=owner,
                      workspace_identity=identity_of(workspace), network=NetworkPolicy.NONE,
                      sealed_paths=SEALED_PATHS)
    )  # fmt: skip
    try:
        runner = ClaudeCodeRunner(
            api_key=TOKEN,
            settings=ClaudeCodeSettings(executable=f"/workspace/{HERE}/claude-via-gateway",
                                        max_turns=2, expected_version=pinned),
        )  # fmt: skip
        result = runner.run(
            runtime, handle,
            AgentRequest(task=task("gateway"), instructions="Reply with OK.",
                         timeout_seconds=180, stall_timeout_seconds=120),
        )  # fmt: skip
    finally:
        runtime.stop(handle, owner=owner)
    log = helper / "requests.jsonl"
    requests = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    directory = os.environ.get("ILMAR_LIVE_REPORT_DIR")
    if directory:
        write_report(Path(directory), "issue-111-gateway-compat", {
            "provenance": "recorded", "claude_code_version": pinned, "image": IMAGE,
            "at": datetime.now(UTC).isoformat(), "outcome": result.outcome.value,
            "summary": result.summary[:300], "requests": requests,
        }, [Secret("throwaway token", TOKEN)])  # fmt: skip
    assert requests, f"Claude Code sent nothing to the gateway: {result.summary}"
    assert all(r["auth_ok"] for r in requests), "a request without the throwaway token"
    assert result.outcome is AgentOutcome.COMPLETED, result.summary
    assert any(r["path"].split("?")[0] == "/v1/messages" for r in requests)
    # The gateway reserves at the 5-minute rate unless 1 hour is asked for (#242). A
    # version that asks still works, but each request then holds more of the budget.
    markers = {marker for r in requests for marker in r["cache_markers"]}
    assert markers == {'{"type": "ephemeral"}'}, "the caching asked for has changed"


# -- #93: the workspace spend limit, as the pinned Claude Code reports it -----------------

CAP_NAME = "ilmar-it-gateway-cap"


def test_pinned_claude_code_reports_a_workspace_limit_as_a_provider_refusal(
    tmp_path: Path,
) -> None:
    """The real API's answer to the capped workspace (Gate 1 test, #93), served by
    the stand-in: the pinned Claude Code must end so that Ilmar's runner calls it
    a provider refusal for a spend or usage limit, never a retryable failure."""
    pinned = version()
    assert pinned is not None
    remove_everything(CAP_NAME)
    layout = WorkspaceLayout.under(tmp_path.resolve() / "state")
    layout.workspaces_root.mkdir(parents=True)
    workspace = make_workspace(layout, "cap")
    helper = workspace / HERE
    helper.mkdir()
    (helper / "stub.py").write_text(STUB.read_text())
    (helper / "refuse-cap").write_text("")
    (helper / "claude-via-gateway").write_text(WRAPPER)
    (helper / "claude-via-gateway").chmod(0o755)
    owner = ResourceOwner(instance_id="it", execution_id="gwcap", attempt=1, token="tok-gwcap")
    runtime = PodmanRuntime(layout=layout)
    handle = runtime.start(
        ContainerSpec(image=IMAGE, host_workspace=workspace, name=CAP_NAME, owner=owner,
                      workspace_identity=identity_of(workspace), network=NetworkPolicy.NONE,
                      sealed_paths=SEALED_PATHS)
    )  # fmt: skip
    try:
        runner = ClaudeCodeRunner(
            api_key=TOKEN,
            settings=ClaudeCodeSettings(executable=f"/workspace/{HERE}/claude-via-gateway",
                                        max_turns=1, expected_version=pinned),
        )  # fmt: skip
        result = runner.run(
            runtime, handle,
            AgentRequest(task=task("cap"), instructions="Reply with OK.",
                         timeout_seconds=180, stall_timeout_seconds=120),
        )  # fmt: skip
    finally:
        runtime.stop(handle, owner=owner)
        remove_everything(CAP_NAME)
    log = helper / "requests.jsonl"
    requests = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    directory = os.environ.get("ILMAR_LIVE_REPORT_DIR")
    if directory:
        write_report(Path(directory), "issue-93-cap-refusal-stream", {
            "provenance": "recorded", "claude_code_version": pinned, "image": IMAGE,
            "at": datetime.now(UTC).isoformat(), "outcome": result.outcome.value,
            "summary": result.summary[:300], "exit_code": result.exit_code,
            "requests": requests,
        }, [Secret("throwaway token", TOKEN)])  # fmt: skip
    assert requests, f"Claude Code sent nothing to the stand-in: {result.summary}"
    assert result.outcome is AgentOutcome.PROVIDER_REFUSED, result.summary
    assert "spend or usage limit" in result.summary, result.summary


# -- #244: a command that takes longer than Claude Code's 30-second heartbeat ----------------

SLOW_NAME = "ilmar-it-slow-tool"
SLOW_COMMAND = 'python3 -c "import time; [time.sleep(1) for _ in range(35)]"'
"""Not ``sleep 35``: Claude Code refuses to run a long bare sleep."""


def test_a_slow_command_does_not_end_the_run(tmp_path: Path) -> None:
    pinned = version()
    assert pinned is not None
    remove_everything(SLOW_NAME)
    layout = WorkspaceLayout.under(tmp_path.resolve() / "state")
    layout.workspaces_root.mkdir(parents=True)
    workspace = make_workspace(layout, "slow")
    helper = workspace / HERE
    helper.mkdir()
    (helper / "stub.py").write_text(STUB.read_text())
    (helper / "slow-tool").write_text(SLOW_COMMAND)
    (helper / "claude-via-gateway").write_text(WRAPPER)
    (helper / "claude-via-gateway").chmod(0o755)
    owner = ResourceOwner(instance_id="it", execution_id="gwslow", attempt=1, token="tok-gwslow")
    runtime = PodmanRuntime(layout=layout)
    handle = runtime.start(
        ContainerSpec(image=IMAGE, host_workspace=workspace, name=SLOW_NAME, owner=owner,
                      workspace_identity=identity_of(workspace), network=NetworkPolicy.NONE,
                      sealed_paths=SEALED_PATHS)
    )  # fmt: skip
    seen: list[str] = []
    try:
        runner = ClaudeCodeRunner(
            api_key=TOKEN,
            settings=ClaudeCodeSettings(executable=f"/workspace/{HERE}/claude-via-gateway",
                                        max_turns=5, expected_version=pinned),
            event_observer=lambda kind, subtype, after: seen.append(kind),
        )  # fmt: skip
        result = runner.run(
            runtime, handle,
            AgentRequest(task=task("slow"), instructions="Reply with OK.",
                         timeout_seconds=180, stall_timeout_seconds=120),
        )  # fmt: skip
    finally:
        runtime.stop(handle, owner=owner)
        remove_everything(SLOW_NAME)
    assert "tool_progress" in seen, "the command was too quick to test anything"
    assert result.outcome is AgentOutcome.COMPLETED, result.summary


# -- #193: a provider outage, as the pinned Claude Code reports it -------------------------

OUTAGES = ("500", "502", "503", "504", "529", "html-502", "html-503", "reset", "hang", "refused",
           "halted")  # fmt: skip


@pytest.mark.parametrize("outage", OUTAGES)
def test_pinned_claude_code_reports_an_outage(tmp_path: Path, outage: str) -> None:
    """Claude Code's own retries and request timeout are shortened: only its final
    text counts, and that does not depend on them."""
    pinned = version()
    assert pinned is not None
    name = f"ilmar-it-outage-{outage}"
    remove_everything(name)
    layout = WorkspaceLayout.under(tmp_path.resolve() / "state")
    layout.workspaces_root.mkdir(parents=True)
    workspace = make_workspace(layout, "outage")
    helper = workspace / HERE
    helper.mkdir()
    (helper / "stub.py").write_text(STUB.read_text())
    (helper / "outage").write_text(outage)
    wrapper = WRAPPER.replace(
        'exec claude "$@"',
        'export CLAUDE_CODE_MAX_RETRIES=1 API_TIMEOUT_MS=4000\nexec claude "$@"',
    )
    if outage == "refused":  # nothing listens there
        wrapper = wrapper.replace(
            f"URL=http://127.0.0.1:{PORT}", f"URL=http://127.0.0.1:{PORT + 1}"
        )
    (helper / "claude-via-gateway").write_text(wrapper)
    (helper / "claude-via-gateway").chmod(0o755)
    owner = ResourceOwner(instance_id="it", execution_id="gwout", attempt=1, token="tok-gwout")
    runtime = PodmanRuntime(layout=layout)
    handle = runtime.start(
        ContainerSpec(image=IMAGE, host_workspace=workspace, name=name, owner=owner,
                      workspace_identity=identity_of(workspace), network=NetworkPolicy.NONE,
                      sealed_paths=SEALED_PATHS)
    )  # fmt: skip
    try:
        runner = ClaudeCodeRunner(
            api_key=TOKEN,
            settings=ClaudeCodeSettings(executable=f"/workspace/{HERE}/claude-via-gateway",
                                        max_turns=1, expected_version=pinned),
        )  # fmt: skip
        result = runner.run(
            runtime, handle,
            AgentRequest(task=task("outage"), instructions="Reply with OK.",
                         timeout_seconds=180, stall_timeout_seconds=120),
        )  # fmt: skip
    finally:
        runtime.stop(handle, owner=owner)
        remove_everything(name)
    print(f"RECORDED {outage} | {result.outcome.value} | {result.exit_code} | {result.summary}")
    expected = AgentOutcome.RATE_LIMITED if outage == "529" else AgentOutcome.PROVIDER_UNAVAILABLE
    assert result.outcome is expected, result.summary


# -- C1: the same, through a separate gateway sidecar (ADR-0037 §1, P4) ----------------

SIDECAR_NAME = "ilmar-it-gateway-sidecar"
REAL_KEY = "sk-ant-c1-stand-in-real-key-" + "5" * 24  # what only the sidecar may hold


def test_pinned_claude_code_works_through_a_separate_gateway_sidecar(tmp_path: Path) -> None:
    """The real topology: Claude Code in a ``GATEWAY`` sandbox, the gateway in its
    own sidecar container on the sandbox's private network, and the stand-in
    provider on the host, outside both. The sandbox gets only the throwaway token;
    the provider must see the real key on every request."""
    pinned = version()
    assert pinned is not None
    host = host_ipv4()
    if host is None:
        pytest.fail("the stand-in provider needs a non-loopback host IPv4 address")
    remove_everything(SIDECAR_NAME)
    provider = Provider(host, tmp_path / "provider.jsonl", REAL_KEY)
    layout = WorkspaceLayout.under(tmp_path.resolve() / "state")
    layout.workspaces_root.mkdir(parents=True)
    workspace = make_workspace(layout, "sidecar")
    owner = ResourceOwner(instance_id="it", execution_id="gws", attempt=1, token="tok-gws")
    runtime = PodmanRuntime(
        layout=layout,
        gateway=GatewaySettings(
            image=os.environ.get("ILMAR_TEST_PODMAN_PROXY_IMAGE") or IMAGE,  # needs python3
            key=REAL_KEY, policy=POLICY,
            upstream=f"http://{host}:{provider.port}",
            allow_plain_http_upstream=True,
        ),
    )  # fmt: skip
    try:
        handle = runtime.start(
            ContainerSpec(image=IMAGE, host_workspace=workspace, name=SIDECAR_NAME, owner=owner,
                          workspace_identity=identity_of(workspace),
                          network=NetworkPolicy.GATEWAY, model_budget_micros=BUDGET,
                          sealed_paths=SEALED_PATHS,
                          lifetime_seconds=900)
        )  # fmt: skip
        try:
            access = runtime.model_access(handle)
            assert access is not None
            runner = ClaudeCodeRunner(
                api_key=REAL_KEY,  # replaced by the token: it must never reach the sandbox
                settings=ClaudeCodeSettings(max_turns=2, expected_version=pinned),
            )
            result = runner.run(
                runtime, handle,
                AgentRequest(task=task("gateway"), instructions="Reply with OK.",
                             timeout_seconds=180, stall_timeout_seconds=120),
            )  # fmt: skip
            gateway_log = podman("logs", f"{SIDECAR_NAME}-egress", check=False)
        finally:
            runtime.stop(handle, owner=owner)
    finally:
        provider.stop()
        remove_everything(SIDECAR_NAME)
    requests = provider.requests()
    directory = os.environ.get("ILMAR_LIVE_REPORT_DIR")
    if directory:
        write_report(Path(directory), "issue-111-gateway-sidecar", {
            "provenance": "recorded", "claude_code_version": pinned, "image": IMAGE,
            "at": datetime.now(UTC).isoformat(), "outcome": result.outcome.value,
            "summary": result.summary[:300], "requests": requests,
            "gateway_log": (gateway_log.stdout + gateway_log.stderr).splitlines()[-50:],
        }, [Secret("stand-in real key", REAL_KEY),
            Secret("throwaway token", access.token)])  # fmt: skip
    assert requests, f"nothing reached the provider through the sidecar: {result.summary}"
    assert all(r["auth_ok"] for r in requests), "a request reached the provider without the key"
    assert result.outcome is AgentOutcome.COMPLETED, result.summary
    assert any(str(r["path"]).split("?")[0] == "/v1/messages" for r in requests)
    assert REAL_KEY not in gateway_log.stdout + gateway_log.stderr
    assert access.token not in gateway_log.stdout + gateway_log.stderr


# -- #205: a provider failure through the sidecar, and what it settles as ------------------

FAILURES = {
    "529": (AgentOutcome.PROVIDER_UNAVAILABLE, True, True),
    "503": (AgentOutcome.PROVIDER_UNAVAILABLE, True, True),
    "html-502": (AgentOutcome.PROVIDER_UNAVAILABLE, True, True),
    "reset": (AgentOutcome.PROVIDER_UNAVAILABLE, False, True),
    "refused": (AgentOutcome.PROVIDER_UNAVAILABLE, True, False),
    "cut": (AgentOutcome.PROVIDER_UNAVAILABLE, True, False),
    "401": (AgentOutcome.PROVIDER_REFUSED, True, True),
    "cap": (AgentOutcome.PROVIDER_REFUSED, True, True),
}
"""The outcome, whether its cost is known, and whether it is charged."""


@pytest.mark.parametrize("failure", FAILURES)
def test_a_provider_failure_through_the_sidecar_settles_as_it_should(
    tmp_path: Path, failure: str
) -> None:
    """The stand-in fails every request; ``refused`` has nothing listening, and
    ``cut`` takes the sidecar's outside network away before the first request, as
    the Gate 2 outage drill does. Only a request that got no answer is uncertain."""
    pinned = version()
    assert pinned is not None
    host = host_ipv4()
    if host is None:
        pytest.fail("the stand-in provider needs a non-loopback host IPv4 address")
    name = f"ilmar-it-failure-{failure}"
    remove_everything(name)
    if failure == "cap":
        (tmp_path / "refuse-cap").write_text("")
    elif failure not in ("refused", "cut"):
        (tmp_path / "outage").write_text(failure)
    provider = Provider(host, tmp_path / "provider.jsonl", REAL_KEY)
    if failure == "refused":
        provider.stop()
    layout = WorkspaceLayout.under(tmp_path.resolve() / "state")
    layout.workspaces_root.mkdir(parents=True)
    workspace = make_workspace(layout, "failure")
    (workspace / HERE).mkdir()
    claude = workspace / HERE / "claude"  # fewer retries of its own: only its final text counts
    claude.write_text('#!/bin/sh\nexport CLAUDE_CODE_MAX_RETRIES=1\nexec claude "$@"\n')
    claude.chmod(0o755)
    owner = ResourceOwner(instance_id="it", execution_id="gwf", attempt=1, token="tok-gwf")
    runtime = PodmanRuntime(
        layout=layout,
        gateway=GatewaySettings(
            image=os.environ.get("ILMAR_TEST_PODMAN_PROXY_IMAGE") or IMAGE,
            key=REAL_KEY, policy=POLICY,
            upstream=f"http://{host}:{provider.port}",
            allow_plain_http_upstream=True,
        ),
    )  # fmt: skip
    try:
        handle = runtime.start(
            ContainerSpec(image=IMAGE, host_workspace=workspace, name=name, owner=owner,
                          workspace_identity=identity_of(workspace),
                          network=NetworkPolicy.GATEWAY, model_budget_micros=BUDGET,
                          sealed_paths=SEALED_PATHS, lifetime_seconds=900)
        )  # fmt: skip
        try:
            if failure == "cut":
                podman("network", "disconnect", "podman", f"{name}-egress")
            result = ClaudeCodeRunner(
                api_key=REAL_KEY,
                settings=ClaudeCodeSettings(executable=f"/workspace/{HERE}/claude",
                                            max_turns=2, expected_version=pinned),
            ).run(
                runtime, handle,
                AgentRequest(task=task("failure"), instructions="Reply with OK.",
                             timeout_seconds=240, stall_timeout_seconds=200),
            )  # fmt: skip
            assert runtime.close_model_gateway(name, owner=owner)
            spend: ModelSpend = runtime.model_spend(name, owner=owner)
        finally:
            runtime.stop(handle, owner=owner)
    finally:
        provider.stop()
        remove_everything(name)
    print(f"RECORDED {failure} | {result.outcome.value} | {result.summary[:200]} | {spend}")
    outcome, known, charged = FAILURES[failure]
    assert result.outcome is outcome, result.summary
    assert (spend.uncertain is None) is known, spend
    assert (spend.charged_micros > 0) is charged, spend
    assert spend.requests >= 1
    assert len(provider.requests()) == (1 if charged else 0)  # nothing more was forwarded
