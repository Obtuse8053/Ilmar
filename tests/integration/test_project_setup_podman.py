# SPDX-License-Identifier: Apache-2.0
"""Building, trying and removing an image with real Podman (ADR-0049)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ilmar.adapters.podman.images import PodmanImages
from ilmar.cli_project import _podman_sandbox
from ilmar.domain.errors import ProviderError
from ilmar.domain.verification import VerificationCommand

from integration.podman_support import IMAGE, PODMAN, podman, require

TAG = "localhost/ilmar-project-test-check:20260101000000"


@pytest.fixture
def images() -> PodmanImages:
    require(("podman", PODMAN), ("ILMAR_TEST_PODMAN_IMAGE", IMAGE))
    if podman("image", "exists", IMAGE, check=False).returncode != 0:
        podman("pull", "--quiet", IMAGE)  # never move a tag the machine already uses
    return PodmanImages()


def test_an_image_is_built_tried_without_a_network_and_removed(
    images: PodmanImages, tmp_path: Path
) -> None:
    files = {
        "Containerfile": f"FROM {IMAGE}\nCOPY note /note\nUSER 1000:1000\nWORKDIR /workspace\n",
        "note": "from the build context\n",
    }
    built = images.build(TAG, files)
    try:
        pinned = f"{TAG.rpartition(':')[0]}@{built.digest}"
        assert images.find(pinned) == built
        work = tmp_path.resolve() / "work"
        (work / "sample").mkdir(parents=True)
        script = "test -z \"$(ls /sys/class/net | grep -v '^lo$')\" && cat /note"
        commands = [
            VerificationCommand("fails", ("false",), 30.0),
            VerificationCommand("reads", ("sh", "-c", script), 30.0),
        ]
        outcome = _podman_sandbox(work, "test")(pinned, work / "sample", commands)
        assert outcome.exits == {"fails": 1, "reads": 0}
        assert outcome.output == "from the build context\n"
        assert "ilmar-setup-test" not in podman("ps", "-a", "--format", "{{.Names}}").stdout
    finally:
        assert images.remove(TAG, force=True)
    assert images.find(TAG) is None
    assert images.find(pinned) is None
    assert images.remove(TAG) is False


def test_a_failing_build_is_reported_and_leaves_no_image(images: PodmanImages) -> None:
    other = TAG.replace("-check:", "-agent:")
    with pytest.raises(ProviderError, match="build failed"):
        images.build(other, {"Containerfile": f"FROM {IMAGE}\nRUN exit 7\n"})
    assert images.find(other) is None


def test_only_a_pinned_image_is_pulled(images: PodmanImages) -> None:
    with pytest.raises(ValueError, match="pinned by digest"):
        images.pull("docker.io/library/alpine:3.20")
