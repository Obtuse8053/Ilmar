# SPDX-License-Identifier: Apache-2.0
"""A request to stop this Ilmar process, heard while an agent runs (#238).

An agent's sandbox has its own cgroup: it outlives the Ilmar that started it and
goes on making paid requests. So while an agent runs, SIGTERM, SIGINT and SIGHUP
do not end Ilmar at once. They end the agent, its spend is settled, the attempt
is recorded as interrupted, and nothing new starts. At any other time the
signals do what they did before. SIGKILL cannot be heard: the sandbox's lifetime
(ADR-0029 §1) and recovery at the next start cover that.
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
        """A signal sets ``agent``, the running agent's stop signal. A signal the
        process ignores (under ``nohup``) stays ignored, and a handler of the
        program's own (the loop's: stop after this pass) still hears it. Only
        the main thread can listen; elsewhere this does nothing."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        if self._heard:
            agent.set()
        before = {number: signal.getsignal(number) for number in SIGNALS}

        def heard(number: int, frame: FrameType | None) -> None:
            self._heard = True
            agent.set()
            previous = before[signal.Signals(number)]
            # Python's own SIGINT handler raises KeyboardInterrupt: not passed on.
            if callable(previous) and previous is not signal.default_int_handler:
                previous(number, frame)

        replaced = [n for n, handler in before.items() if handler not in (signal.SIG_IGN, None)]
        for number in replaced:
            signal.signal(number, heard)
        try:
            yield
        finally:
            for number in replaced:
                signal.signal(number, before[number])
