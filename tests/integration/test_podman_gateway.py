# SPDX-License-Identifier: Apache-2.0
"""The model gateway as a separate sidecar, on real rootless Podman (#111 P4).

ADR-0037 §1. A ``GATEWAY`` sandbox sits alone with its gateway sidecar on a
private ``--internal`` network. The stand-in provider runs on the host's own
IPv4 address, outside both containers. The tests show that:

* the sandbox reaches the provider only through the sidecar, with the
  throwaway token, and the provider sees the real key instead;
* a wrong or missing token, and every other path, is refused by the sidecar
  and never reaches the provider;
* the sandbox cannot reach the provider (or anything else) directly;
* the real key appears in neither container's definition nor in the
  sandbox, and the host copy is gone once the sidecar has read it;
* closing stops the agent, keeps the sandbox, and leaves a complete record
  of what the gateway settled (ADR-0039);
* stopping the sandbox removes the sidecar and the network.

No Claude Code here (see ``test_claude_code_gateway_compat.py``). Opt-in:

    ILMAR_TEST_PODMAN_IMAGE=docker.io/library/alpine:3.20 \\
    ILMAR_TEST_PODMAN_PROXY_IMAGE=docker.io/library/python:3.12-alpine \\
        pytest -m integration tests/integration/test_podman_gateway.py -rs
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from pathlib import Path

import pytest

from gateway_policy import BUDGET, POLICY
from ilmar.adapters.podman import GatewaySettings, PodmanRuntime
from ilmar.core.layout import WorkspaceLayout
from ilmar.domain.errors import ProviderError
from ilmar.domain.workspace import ContainerSpec, NetworkPolicy, ResourceOwner

from integration.gateway_support import Provider
from integration.podman_support import (
    IMAGE,
    PODMAN,
    PROXY_IMAGE,
    Sandbox,
    attempt,
    host_ipv4,
    identity_of,
    make_workspace,
    podman,
    remove_everything,
    require,
    sh,
)

pytestmark = pytest.mark.integration
LAYOUT: list[WorkspaceLayout] = []

NAME = "ilmar-it-gateway"
OWNER = ResourceOwner(instance_id="it", execution_id="gateway", attempt=1, token="tok-gateway")
REAL_KEY = "sk-ant-it-real-key-" + secrets.token_hex(16)
ASK = sh(
    'wget -q -O - -T 10 --header "x-api-key: $1" --header "content-type: application/json" '
    '--post-data \'{"model":"claude-opus-5-5","max_tokens":2000,"stream":false,'
    '"messages":[{"role":"user","content":"Reply with OK."}]}\' "$2"; '
    'echo " exit=$?"',
)


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Sandbox, Provider, str]]:
    """The runtime, one GATEWAY sandbox, the stand-in provider and the host
    address. The layout is kept in ``LAYOUT`` for tests that start another."""
    require(("podman", PODMAN), ("ILMAR_TEST_PODMAN_IMAGE", IMAGE))
    require(("ILMAR_TEST_PODMAN_PROXY_IMAGE", PROXY_IMAGE))
    host = host_ipv4()
    if host is None:
        pytest.fail("the stand-in provider needs a non-loopback host IPv4 address")
    root = tmp_path_factory.mktemp("gateway")
    provider = Provider(host, root / "provider.jsonl", REAL_KEY)
    layout = WorkspaceLayout.under(root.resolve() / "state")
    layout.workspaces_root.mkdir(parents=True)
    LAYOUT[:] = [layout]
    workspace = make_workspace(layout, "gateway")
    runtime = PodmanRuntime(
        layout=layout,
        gateway=GatewaySettings(
            image=str(PROXY_IMAGE), key=REAL_KEY, policy=POLICY,
            upstream=f"http://{host}:{provider.port}",
            allow_plain_http_upstream=True,
        ),
    )  # fmt: skip
    remove_everything(NAME)
    handle = runtime.start(
        ContainerSpec(image=str(IMAGE), host_workspace=workspace, name=NAME, owner=OWNER,
                      workspace_identity=identity_of(workspace),
                      network=NetworkPolicy.GATEWAY, model_budget_micros=BUDGET,
                      lifetime_seconds=900)
    )  # fmt: skip
    try:
        yield (runtime, handle), provider, host
    finally:
        try:
            runtime.stop(handle, owner=OWNER)
        finally:
            remove_everything(NAME)
            provider.stop()


def route(sandbox: Sandbox) -> tuple[str, str]:
    runtime, handle = sandbox
    access = runtime.model_access(handle)
    assert access is not None
    return access.base_url, access.token


def test_the_sandbox_reaches_the_provider_only_with_its_token_and_the_real_key(
    world: tuple[Sandbox, Provider, str],
) -> None:
    sandbox, provider, _ = world
    base, token = route(sandbox)
    before = len(provider.requests())
    out = attempt(sandbox, [*ASK, token, f"{base}/v1/messages?beta=true"])
    assert out.endswith("exit=0\n"), out
    assert '"type": "message"' in out or '"type":"message"' in out
    seen = provider.requests()[before:]
    assert len(seen) == 1
    assert seen[0]["auth_ok"] is True  # the provider saw the real key, nothing else


@pytest.mark.parametrize(
    ("credential", "path"),
    [
        ("wrong-token-0000000000000000000000000", "/v1/messages"),
        (REAL_KEY, "/v1/messages"),  # not even the real key opens the sidecar
        ("", "/v1/messages"),
        (None, "/v1/files"),
        (None, "/v1/messages/batches"),
    ],
    ids=["wrong-token", "real-key", "empty", "files", "batches"],  # no value in a test ID
)
def test_everything_else_is_refused_by_the_sidecar(
    world: tuple[Sandbox, Provider, str], credential: str | None, path: str
) -> None:
    sandbox, provider, _ = world
    base, token = route(sandbox)
    before = len(provider.requests())
    out = attempt(sandbox, [*ASK, token if credential is None else credential, base + path])
    assert not out.endswith("exit=0\n"), out
    assert provider.requests()[before:] == []


def test_the_sandbox_cannot_reach_the_provider_or_anything_else_directly(
    world: tuple[Sandbox, Provider, str],
) -> None:
    sandbox, provider, host = world
    _, token = route(sandbox)
    before = len(provider.requests())
    for target in (f"http://{host}:{provider.port}/v1/messages", "http://1.1.1.1/"):
        out = attempt(sandbox, [*ASK, token, target])
        assert not out.endswith("exit=0\n"), (target, out)
    assert provider.requests()[before:] == []
    resolve = attempt(sandbox, sh("nslookup api.anthropic.com 2>&1; echo exit=$?"))
    assert "exit=0" not in resolve


def test_the_real_key_is_in_neither_container_nor_the_sandbox(
    world: tuple[Sandbox, Provider, str],
) -> None:
    sandbox, _, _ = world
    for name in (NAME, f"{NAME}-egress"):
        assert REAL_KEY not in podman("inspect", name).stdout
    shown = attempt(sandbox, sh("env; cat /proc/1/environ 2>/dev/null; ls -la / /run 2>&1"))
    assert REAL_KEY not in shown
    assert not list(Path("/tmp").glob("ilmar-gateway-*"))  # the host copy is gone


def test_closing_stops_the_agent_and_leaves_a_complete_record(
    world: tuple[Sandbox, Provider, str],
) -> None:
    """ADR-0039: the agent is stopped (kept), the gateway closed, and the
    record read back complete, consistent and with every request in it."""
    (runtime, _), _, _ = world
    name, owner = f"{NAME}-close", ResourceOwner("it", "gateway-close", 1, "tok-close")
    workspace = make_workspace(LAYOUT[0], "gateway-close")
    remove_everything(name)
    handle = runtime.start(
        ContainerSpec(image=str(IMAGE), host_workspace=workspace, name=name, owner=owner,
                      workspace_identity=identity_of(workspace),
                      network=NetworkPolicy.GATEWAY, model_budget_micros=BUDGET,
                      lifetime_seconds=900)
    )  # fmt: skip
    try:
        base, token = route((runtime, handle))
        for _ in range(2):
            out = attempt((runtime, handle), [*ASK, token, f"{base}/v1/messages?beta=true"])
            assert out.endswith("exit=0\n"), out
        assert runtime.close_model_gateway(name, owner=owner) is True
        assert not runtime.is_running(handle)  # stopped, not removed
        assert runtime.find(name) is not None
        assert runtime.close_model_gateway(name, owner=owner) is True  # idempotent
        spend = runtime.model_spend(name, owner=owner)
        assert spend.requests == 2  # both on record; the record is complete
        assert runtime.remove_owned(name, owner=owner) is True
        with pytest.raises(ProviderError):
            runtime.model_spend(name, owner=owner)  # the record went with the sandbox
    finally:
        remove_everything(name)


EGRESS_NET = f"{NAME}-egress-net"


@pytest.fixture
def named(world: tuple[Sandbox, Provider, str]) -> Iterator[tuple[PodmanRuntime, ContainerSpec]]:
    """A runtime whose gateway uses its own network, which does not exist yet."""
    _, provider, host = world
    name, execution = f"{NAME}-named", "gateway-named"
    workspace = make_workspace(LAYOUT[0], execution)
    runtime = PodmanRuntime(
        layout=LAYOUT[0],
        gateway=GatewaySettings(
            image=str(PROXY_IMAGE), key=REAL_KEY, policy=POLICY, egress_network=EGRESS_NET,
            upstream=f"http://{host}:{provider.port}", allow_plain_http_upstream=True,
        ),
    )  # fmt: skip
    spec = ContainerSpec(
        image=str(IMAGE), host_workspace=workspace, name=name,
        owner=ResourceOwner("it", execution, 1, "tok-named"),
        workspace_identity=identity_of(workspace), network=NetworkPolicy.GATEWAY,
        model_budget_micros=BUDGET, lifetime_seconds=900,
    )  # fmt: skip
    remove_everything(name)
    podman("network", "rm", "--force", EGRESS_NET, check=False)
    try:
        yield runtime, spec
    finally:
        remove_everything(name)
        podman("network", "rm", "--force", EGRESS_NET, check=False)


def test_the_gateway_uses_the_named_network_and_no_other(
    named: tuple[PodmanRuntime, ContainerSpec],
) -> None:
    """#111: a missing network is an error, never Podman's default one instead."""
    runtime, spec = named
    with pytest.raises(ProviderError):
        runtime.start(spec)
    podman("network", "create", "--disable-dns", EGRESS_NET)
    handle = runtime.start(spec)
    template = "{{range $n, $_ := .NetworkSettings.Networks}}{{$n}} {{end}}"
    joined = podman("inspect", f"{spec.name}-egress", "--format", template).stdout.split()
    assert sorted(joined) == sorted([EGRESS_NET, f"{spec.name}-net"])
    base, token = route((runtime, handle))
    out = attempt((runtime, handle), [*ASK, token, f"{base}/v1/messages?beta=true"])
    assert out.endswith("exit=0\n"), out


def test_an_isolated_network_shuts_out_other_containers(
    named: tuple[PodmanRuntime, ContainerSpec],
) -> None:
    """#111: with ``isolate=strict`` a container on Podman's default network cannot
    connect to the gateway. Older netavark versions refuse the option."""
    runtime, spec = named
    podman("network", "create", "--disable-dns", "--opt", "isolate=strict", EGRESS_NET)
    probe = podman("run", "--rm", "--network", EGRESS_NET, str(PROXY_IMAGE), "true", check=False)
    if "isolate" in probe.stderr:
        pytest.skip("this netavark does not know isolate=strict")
    handle = runtime.start(spec)
    port = route((runtime, handle))[0].rpartition(":")[2]
    template = f'{{{{(index .NetworkSettings.Networks "{EGRESS_NET}").IPAddress}}}}'
    address = podman("inspect", f"{spec.name}-egress", "--format", template).stdout.strip()
    connect = (
        "import socket, sys\n"
        "try: socket.create_connection((sys.argv[1], int(sys.argv[2])), 4)\n"
        "except OSError: print('shut out')\n"
        "else: print('connected')\n"
    )
    seen = {
        where: podman("run", "--rm", "--network", where, str(PROXY_IMAGE), "python3", "-c",
                      connect, address, port).stdout.strip()
        for where in (EGRESS_NET, "podman")
    }  # fmt: skip
    assert seen == {EGRESS_NET: "connected", "podman": "shut out"}  # the first is the control


def test_stopping_the_sandbox_removes_the_sidecar_and_the_network(
    world: tuple[Sandbox, Provider, str],
) -> None:
    (runtime, handle), _, _ = world
    runtime.stop(handle, owner=OWNER)
    assert runtime.model_access(handle) is None
    assert podman("container", "exists", f"{NAME}-egress", check=False).returncode == 1
    assert podman("network", "exists", f"{NAME}-net", check=False).returncode == 1
