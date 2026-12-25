# SPDX-License-Identifier: Apache-2.0
"""``wait_for_line``, which the SIGKILL test uses to learn that its sandbox runs (#190)."""

from __future__ import annotations

import subprocess
import sys
import time

from integration.podman_support import wait_for_line


def child(script: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(  # noqa: S603 - fixed argv: this interpreter
        [sys.executable, "-I", "-c", script], stdout=subprocess.PIPE, bufsize=0
    )


def test_a_line_that_arrives_together_with_others_is_seen_at_once() -> None:
    """With a buffered stream it was seen only when the child wrote again."""
    with child(
        "import os, time; os.write(1, b'one\\ntwo\\nREADY now\\nlater\\n'); time.sleep(60)"
    ) as process:
        try:
            began = time.monotonic()
            line, seen = wait_for_line(process, "READY", timeout=30)
            assert line == "READY now"
            assert seen == ["one", "two", "READY now"]
            assert time.monotonic() - began < 25
        finally:
            process.kill()


def test_a_child_that_ends_without_the_line_gives_what_it_wrote() -> None:
    with child("print('one'); print('two')") as process:
        assert wait_for_line(process, "READY", timeout=30) == (None, ["one", "two"])
