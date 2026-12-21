# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The robot chain on this host, through docker: run with ``make live``.

Needs the target's image, its built install, and ``ARM_STOP_PIPELINE`` naming its repository.
Without them the test fails and says so: a check that did not run is never a pass."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from hopbound.fixture.conform import conform_profile
from hopbound.fixture.runner import Fixture

pytestmark = pytest.mark.live
PROFILE = Path(__file__).resolve().parent.parent / "profiles" / "arm-stop-pipeline"


def docker(*args: str) -> str:
    return subprocess.run(  # noqa: S603 -- DEV-001
        ["docker", *args],  # noqa: S607 -- DEV-002
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout


@pytest.mark.timeout(300)
def test_conformance_by_effect_and_nothing_left_behind(tmp_path: Path) -> None:
    assert os.environ.get("ARM_STOP_PIPELINE"), "NOT RUN: ARM_STOP_PIPELINE is not set"
    assert docker("image", "ls", "-q", "arm-stop-pipeline:jazzy"), "NOT RUN: no target image"
    fixture = Fixture.load(PROFILE)
    assert fixture is not None
    results = conform_profile(fixture, tmp_path)
    assert [(r.item, r.detail) for r in results if not r.passed] == []
    assert [r.item for r in results if r.skipped] == []
    assert len(results) == 12
    assert docker("ps", "--all", "--quiet", "--filter", "name=hb-asp-") == ""
