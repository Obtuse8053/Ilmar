# SPDX-License-Identifier: Apache-2.0
"""Claude Code as an Ilmar ``AgentRunner`` (ADR-0011 §6, ADR-0017).

Runs Claude Code's documented non-interactive mode inside an already started
sandbox and translates its documented JSON result. It uses only the public
CLI interface (MANIFEST §7.5); Claude Code itself is preinstalled in the
operator's agent image, never shipped by Ilmar.

**Credential (ADR-0006, ADR-0011 §4).** The model credential
(``ANTHROPIC_API_KEY``, or a gateway token with ``ANTHROPIC_BASE_URL``) is
the one secret that enters the *agent* sandbox, and only through the
environment of this one command, never the container's own environment, so
other commands and verification sandboxes never see it. It is redacted from
every summary.

**Invocation.** ``claude -p <prompt> --output-format stream-json --verbose
--permission-mode <mode> --no-session-persistence --strict-mcp-config`` plus
optional ``--max-turns`` and ``--model`` (ADR-0035 §1). The sandbox is the security boundary, so the
default permission mode is ``bypassPermissions``, which Claude Code's
documentation reserves for isolated environments. ``--strict-mcp-config``
without an MCP config means no MCP servers, hence no extra network
destinations. ``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`` turns off
auto-updates, telemetry and error reporting. ``PYTHONDONTWRITEBYTECODE`` keeps
the Python the agent runs, such as a project's tests, from leaving compiled
files in the workspace: everything there is frozen and published (#201).

**Stream (ADR-0035).** Standard output goes, chunk by chunk, to a
:class:`~ilmar.adapters.claude_code.stream.StreamValidator`; none of it is
kept. Its first violation ends the run at once as ``FAILED`` (not retried).
No agent progress for the stall timeout ends it as ``STALLED`` (retried).

**Outcome (F-021).** ``COMPLETED`` needs all three: exit status 0, a stream
with exactly one ``{"type": "result"}`` object and no violation, and
``is_error`` false with ``subtype`` ``success``. Anything else is ``FAILED``;
a runtime timeout is ``TIMED_OUT``. The result is advisory: verification
decides (ADR-0010).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ilmar.adapters.claude_code.credential_route import (
    own_environment_refusal,
    parse_probe,
    probe_command,
    refusal,
)
from ilmar.adapters.claude_code.provider_errors import ProviderFailure, classify
from ilmar.adapters.claude_code.stream import (
    EventObserver,
    Rejection,
    StreamValidator,
    Violation,
)
from ilmar.domain.agent import AgentOutcome, AgentRequest, AgentResult
from ilmar.domain.errors import PolicyViolationError, ProviderError
from ilmar.domain.workspace import CommandResult, ContainerHandle, ModelAccess, StopSignal
from ilmar.ports.container_runtime import ContainerRuntime

_PERMISSION_MODES = frozenset({"bypassPermissions", "acceptEdits", "dontAsk"})
_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")
_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_SUMMARY_LIMIT = 4000
_REDACT_MIN = 8
REDACTED = "[redacted]"


@dataclass(frozen=True, slots=True)
class ClaudeCodeSettings:
    executable: str = "claude"
    model: str | None = None
    effort: str | None = None
    """``None`` leaves it to Claude Code, which chooses by model and version (#219)."""
    max_turns: int | None = 200
    permission_mode: str = "bypassPermissions"
    expected_version: str | None = None
    """If set, ``claude --version`` must report exactly this version (ADR-0011 §6)."""
    base_url: str | None = None
    """An LLM gateway (``ANTHROPIC_BASE_URL``); its host must be on the sandbox allow-list."""
    version_timeout_seconds: float = 60.0

    def __post_init__(self) -> None:
        if not self.executable or self.executable.startswith("-"):
            raise ValueError(f"invalid executable: {self.executable!r}")
        if self.permission_mode not in _PERMISSION_MODES:
            raise ValueError(f"permission_mode must be one of {sorted(_PERMISSION_MODES)}")
        if self.model is not None and not _MODEL.match(self.model):
            raise ValueError(f"invalid model name: {self.model!r}")
        if self.effort is not None and self.effort not in _EFFORTS:
            # Claude Code only warns about an unknown level, then uses its default.
            raise ValueError(f"effort must be one of {', '.join(_EFFORTS)}")
        if self.max_turns is not None and self.max_turns < 1:
            raise ValueError("max_turns must be positive")
        if self.expected_version is not None and not _VERSION.match(self.expected_version):
            raise ValueError("expected_version must look like 1.2.3")
        if self.base_url is not None and not self.base_url.startswith("https://"):
            raise ValueError("base_url must be https")


class ClaudeCodeRunner:
    def __init__(
        self,
        *,
        api_key: str | None,
        settings: ClaudeCodeSettings | None = None,
        name: str = "claude-code",
        event_observer: EventObserver | None = None,
    ) -> None:
        """``event_observer`` sees only each event's type, subtype and whether it
        followed the result (the pinned-version live test records these)."""
        if api_key is not None and (not api_key or any(c in api_key for c in "\r\n\0")):
            raise ValueError("a single-line model credential is required")
        self._api_key = api_key
        self._settings = settings or ClaudeCodeSettings()
        self._name = name
        self._observer = event_observer

    @property
    def name(self) -> str:
        return self._name

    def run(
        self,
        runtime: ContainerRuntime,
        container: ContainerHandle,
        request: AgentRequest,
        *,
        stop: StopSignal | None = None,
    ) -> AgentResult:
        settings = self._settings
        route = runtime.model_access(container)
        self._check_route(route)
        env = self._environment(route)
        # ADR-0029 §5: one credential path, checked before Claude Code starts.
        self._require_one_credential_path(runtime, container, env)
        if settings.expected_version is not None:
            mismatch = self._version_mismatch(runtime, container)
            if mismatch is not None:
                return AgentResult(AgentOutcome.FAILED, mismatch, None)

        validator = StreamValidator(observer=self._observer)
        result = runtime.run(
            container,
            self.command(request),
            timeout_seconds=request.timeout_seconds,
            env=env,
            stop=stop,
            idle_timeout_seconds=request.stall_timeout_seconds,
            stdout_consumer=validator,
        )
        ended = self._ended_result(result, request)
        if ended is not None:
            return ended
        if result.rejected or validator.rejection is not None:
            return self._rejected_result(result, validator.rejection, env)
        return self._parsed_result(validator.result, result, env)

    def _check_route(self, route: ModelAccess | None) -> None:
        """Refuse a model route that this runner cannot use (ADR-0044, ADR-0037)."""
        if route is None and self._api_key is None:
            # ADR-0044 §2: a runner configured for the gateway holds no model
            # credential, so it runs only where the runtime gives a gateway route.
            raise PolicyViolationError(
                "this runner has no model credential: it runs only in a GATEWAY sandbox (ADR-0044)"
            )
        if route is not None and self._settings.base_url is not None:
            raise PolicyViolationError(
                "a gateway sandbox reaches the model only through its own sidecar; "
                "remove base_url (ADR-0037)"
            )

    @staticmethod
    def _ended_result(result: CommandResult, request: AgentRequest) -> AgentResult | None:
        """The result of a run that was ended from outside, or ``None`` if it was not."""
        if result.cancelled:  # the runtime removed the sandbox, as on a timeout
            return AgentResult(AgentOutcome.CANCELLED, "Claude Code was stopped on request", None)
        if result.timed_out:
            return AgentResult(AgentOutcome.TIMED_OUT, "Claude Code timed out", result.exit_code)
        if result.stalled:
            return AgentResult(
                AgentOutcome.STALLED,
                f"Claude Code showed no progress for {request.stall_timeout_seconds:g} seconds",
                result.exit_code,
            )
        return None

    def _rejected_result(
        self, result: CommandResult, rejection: Rejection | None, env: Mapping[str, str]
    ) -> AgentResult:
        """The result of a run whose output stream broke the rules."""
        # The kind, the line number and what is wrong with the line, never its
        # content. The last line of standard error, redacted, may say more
        # (ADR-0035 §4, §6).
        text = str(rejection) if rejection is not None else "malformed stream"
        text = self._redact(text, env)
        detail = self._stderr_detail(result.stderr, env)
        summary = f"{text} ({detail})" if detail else text
        if rejection is not None and rejection.kind is Violation.MISSING_RESULT:
            # The process ended without a result: often an API failure on stderr.
            return self._failure(summary, detail, result.exit_code)
        return AgentResult(AgentOutcome.FAILED, summary, result.exit_code)

    def _parsed_result(
        self, parsed: dict[str, Any] | None, result: CommandResult, env: Mapping[str, str]
    ) -> AgentResult:
        """The result of a run that ended with a parsed result from Claude Code."""
        if parsed is None:  # pragma: no cover - the validator rejects a missing result
            return AgentResult(AgentOutcome.FAILED, "malformed stream: no result", None)
        text = self._redact(str(parsed.get("result") or ""), env)[:_SUMMARY_LIMIT]
        subtype = str(parsed.get("subtype") or "")
        success = parsed.get("is_error") is False and subtype == "success"
        if result.exit_code == 0 and success:
            return AgentResult(AgentOutcome.COMPLETED, text or "Claude Code finished", 0)
        detail = self._stderr_detail(result.stderr, env)
        if success:  # claims success, but the process failed (F-021)
            return self._exit_despite_success(text, detail, result.exit_code)
        reason = subtype or "error"
        summary = f"{reason}: {text}" if text else reason
        return self._failure(summary, f"{text} {detail}", result.exit_code)

    @staticmethod
    def _exit_despite_success(text: str, detail: str, exit_code: int | None) -> AgentResult:
        """A process that failed although its result claims success (F-021)."""
        reason = f"exit status {exit_code} despite a success result"
        if detail:
            reason += f" ({detail})"
        return AgentResult(AgentOutcome.FAILED, f"{reason}: {text}" if text else reason, exit_code)

    @staticmethod
    def _failure(summary: str, evidence: str, exit_code: int | None) -> AgentResult:
        """A failed run, classified by what the provider reported (ADR-0029 §5).

        ``evidence`` is redacted text from the result and standard error.
        """
        failure = classify(evidence)
        if failure is None:
            return AgentResult(AgentOutcome.FAILED, summary, exit_code)
        if failure is ProviderFailure.RATE_LIMIT:
            outcome = AgentOutcome.RATE_LIMITED
        elif failure is ProviderFailure.UNAVAILABLE:
            outcome = AgentOutcome.PROVIDER_UNAVAILABLE
        elif failure is ProviderFailure.BUDGET:
            outcome = AgentOutcome.BUDGET_USED
        else:  # CAP or AUTH: fail closed, never retried
            outcome = AgentOutcome.PROVIDER_REFUSED
        return AgentResult(outcome, f"provider {failure.value}: {summary}", exit_code)

    def command(self, request: AgentRequest) -> list[str]:
        settings = self._settings
        # The prompt starts with fixed text, so it can never be read as an option.
        prompt = (
            f"Ilmar task {request.task.ref.key}: {request.task.title}\n\n{request.instructions}"
        )
        argv = [
            settings.executable,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            settings.permission_mode,
            "--no-session-persistence",
            "--strict-mcp-config",
        ]
        if settings.max_turns is not None:
            argv += ["--max-turns", str(settings.max_turns)]
        if settings.model is not None:
            argv += ["--model", settings.model]
        if settings.effort is not None:
            argv += ["--effort", settings.effort]
        return argv

    def _environment(self, route: ModelAccess | None = None) -> dict[str, str]:
        """The agent command's environment. In a ``GATEWAY`` sandbox (ADR-0037 §1)
        the key is the sidecar's throwaway token and the base URL is the address
        the runtime provided: the real key never enters the sandbox."""
        key = route.token if route is not None else self._api_key
        env = {
            "ANTHROPIC_API_KEY": key or "",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_AUTOUPDATER": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if route is not None:
            env["ANTHROPIC_BASE_URL"] = route.base_url
        elif self._settings.base_url is not None:
            env["ANTHROPIC_BASE_URL"] = self._settings.base_url
        return env

    def _require_one_credential_path(
        self, runtime: ContainerRuntime, container: ContainerHandle, env: Mapping[str, str]
    ) -> None:
        """Refuse the run if the sandbox offers any other route to a model.

        Raises ``PolicyViolationError`` (never retried) naming the variables,
        files or settings found, never their values; ``ProviderError`` if the
        probe cannot run, so Claude Code never starts unchecked.
        """
        gateway = "ANTHROPIC_BASE_URL" in env
        own = own_environment_refusal(env, gateway_configured=gateway)
        if own is not None:  # pragma: no cover - the environment is fixed above
            raise PolicyViolationError(own)
        probe = runtime.run(
            container,
            probe_command(),
            timeout_seconds=self._settings.version_timeout_seconds,
            env=env,
        )
        report = parse_probe(probe.stdout) if probe.succeeded else None
        if report is None:
            raise ProviderError(
                f"the credential-path probe did not complete (exit {probe.exit_code})"
            )
        reason = refusal(report, gateway_configured=gateway, expected_variables=env)
        if reason is not None:
            raise PolicyViolationError(reason)

    def _version_mismatch(
        self, runtime: ContainerRuntime, container: ContainerHandle
    ) -> str | None:
        settings = self._settings
        probe = runtime.run(
            container,
            [settings.executable, "--version"],
            timeout_seconds=settings.version_timeout_seconds,
            env={"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"},
        )
        reported = probe.stdout.strip().split(" ", 1)[0] if probe.stdout.strip() else ""
        if probe.succeeded and reported == settings.expected_version:
            return None
        found = reported or f"none (exit {probe.exit_code})"
        return f"Claude Code version {found[:40]}, expected {settings.expected_version}"

    def _stderr_detail(self, stderr: str, env: Mapping[str, str]) -> str:
        lines = stderr.strip().splitlines()
        return self._redact(lines[-1], env)[:500] if lines else ""

    def _redact(self, text: str, env: Mapping[str, str]) -> str:
        """Remove the key and every other value of the agent command's environment
        (ADR-0035 §6). Values shorter than ``_REDACT_MIN`` (flags such as ``1``)
        cannot be secrets and would mangle ordinary text."""
        values = {*self._environment().values(), *env.values()}  # the key and any token
        for value in sorted(values, key=len, reverse=True):
            if len(value) >= _REDACT_MIN:
                text = text.replace(value, REDACTED)
        return text
