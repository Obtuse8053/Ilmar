# SPDX-License-Identifier: Apache-2.0
"""A request to stop this Ilmar process, heard while an agent runs (#238).

An agent's sandbox has its own cgroup: it outlives the Ilmar that started it and
goes on making paid requests. So while an agent runs, a SIGTERM, SIGINT or
SIGHUP that would end Ilmar at once ends the agent instead: its spend is
settled, the attempt is recorded as interrupted, and nothing new starts. A
signal the program handles itself keeps its meaning: for the loop, finish the
current pass first (ADR-0030 §3, which the install script relies on). At any
other time the signals do what they did before. SIGKILL cannot be heard: the
sandbox's lifetime (ADR-0029 §1) and recovery at the next start cover that.
"""

from __future__ import annotations

import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType

SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class ProcessStop:
    """``with stop.listening(agent):`` around an agent run and the removal of its sandbox."""

    def __init__(self) -> None:
        self._heard = False

    def is_set(self) -> bool:
        """Whether this process was asked to stop while it listened. It stays so."""
        return self._heard

    @contextmanager
    def listening(self, agent: threading.Event) -> Iterator[None]:
        """A signal sets ``agent``, the running agent's stop signal. Only a signal
        that would end the process is taken: one the program handles or ignores
        (under ``nohup``) is left alone. Only the main thread can listen;
        elsewhere this does nothing."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        if self._heard:
            agent.set()
        fatal = (signal.SIG_DFL, signal.default_int_handler)
        before = {number: signal.getsignal(number) for number in SIGNALS}
        taken = {number: handler for number, handler in before.items() if handler in fatal}

        def heard(_number: int, _frame: FrameType | None) -> None:
            self._heard = True
            agent.set()

        for number in taken:
            signal.signal(number, heard)
        try:
            yield
        finally:
            for number, handler in taken.items():
                signal.signal(number, handler)
