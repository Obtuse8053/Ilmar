# SPDX-License-Identifier: Apache-2.0
"""Building the images of a prepared project (ADR-0049).

The one place where Ilmar's preparation reaches the network: ``podman build`` runs
the steps of a Containerfile that Ilmar wrote, in a context that holds only the files
Ilmar wrote. ``podman`` gets the same bounded environment as every other call, so no
credential of the operator is visible to it. Nothing here is used by the coordinator.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ilmar.adapters.podman.runtime import (
    PODMAN_ENVIRONMENT,
    Completed,
    Executor,
    subprocess_executor,
)
from ilmar.domain.errors import ProviderError

_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
PULL_SECONDS = 900.0
BUILD_SECONDS = 1800.0


@dataclass(frozen=True, slots=True)
class Image:
    id: str
    digest: str


class PodmanImages:
    def __init__(
        self,
        *,
        podman: str = "podman",
        executor: Executor = subprocess_executor,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._podman = podman
        self._executor = executor
        source = os.environ if environ is None else environ
        self._environ = {key: source[key] for key in PODMAN_ENVIRONMENT if key in source}

    def find(self, reference: str) -> Image | None:
        """The local image ``reference`` names, or ``None``. Never pulls."""
        self._check(reference)
        exists = self._call(["image", "exists", reference], 60.0)
        if exists.returncode == 1:
            return None
        self._expect(exists, "image exists")
        done = self._call(["image", "inspect", reference], 60.0)
        self._expect(done, "image inspect")
        try:
            details = json.loads(done.stdout)[0]
            found = Image("sha256:" + str(details["Id"]).removeprefix("sha256:"),
                          str(details["Digest"]))  # fmt: skip
        except (ValueError, LookupError, TypeError) as exc:
            raise ProviderError(f"podman image inspect gave no usable answer: {exc}") from None
        if not _DIGEST.fullmatch(found.id) or not _DIGEST.fullmatch(found.digest):
            raise ProviderError("podman reported an invalid image digest")
        return found

    def pull(self, reference: str) -> None:
        """Pull an image pinned by digest; a movable tag is refused."""
        self._check(reference)
        if not re.fullmatch(r".+@sha256:[0-9a-f]{64}", reference):
            raise ValueError(f"only an image pinned by digest is pulled: {reference}")
        self._expect(self._call(["pull", "--quiet", reference], PULL_SECONDS), "pull")

    def build(self, tag: str, files: Mapping[str, str]) -> Image:
        """Build ``files`` (one is ``Containerfile``) as ``tag``, from local images only."""
        self._check(tag)
        with tempfile.TemporaryDirectory(prefix="ilmar-build-") as directory:
            for name, content in files.items():
                if not re.fullmatch(r"[A-Za-z][A-Za-z.]{0,63}", name):
                    raise ValueError(f"not a build file name: {name!r}")
                (Path(directory) / name).write_text(content, encoding="utf-8")
            done = self._call(
                ["build", "--quiet", "--pull=never", "--http-proxy=false", "--force-rm",
                 "--tag", tag, "--file", str(Path(directory) / "Containerfile"), directory],
                BUILD_SECONDS,
            )  # fmt: skip
        self._expect(done, "build")
        image = self.find(tag)
        if image is None:
            raise ProviderError(f"podman built {tag}, but it is not there")
        return image

    def remove(self, reference: str, *, force: bool = False) -> bool:
        """Remove this one name, and the image once nothing else names or uses it.
        ``force`` also removes containers that use it."""
        if self.find(reference) is None:
            return False
        self._expect(self._call(["rmi", *(["--force"] if force else []), reference], 300.0), "rmi")
        return True

    @staticmethod
    def _check(reference: str) -> None:
        if not _REFERENCE.fullmatch(reference):
            raise ValueError(f"invalid image reference: {reference!r}")

    def _call(self, args: Sequence[str], timeout: float) -> Completed:
        return self._executor([self._podman, *args], self._environ, timeout)

    @staticmethod
    def _expect(done: Completed, what: str) -> None:
        if done.timed_out:
            raise ProviderError(f"podman {what} took too long")
        if done.returncode != 0:
            lines = [line for line in done.stderr.splitlines() if line.strip()]
            detail = "".join(c if c.isprintable() else "?" for c in " / ".join(lines[-3:]))
            raise ProviderError(f"podman {what} failed ({done.returncode}): {detail[-400:]}")
