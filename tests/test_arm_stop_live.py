# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The robot chain on this host, through docker: run with ``make live``.

Needs the target's image, its built install, and ``ARM_STOP_PIPELINE`` naming its repository.
Without them the test fails and says so: a check that did not run is never a pass."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from hopbound.fixture.conform import conform_profile
from hopbound.fixture.runner import Fixture, FixtureError
from hopbound.method.plan import load_plan
from hopbound.method.run import RunOptions, run

pytestmark = pytest.mark.live
ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / "profiles" / "arm-stop-pipeline"
INTO_WINDOW_S = 10.8  # past the contract's 100 items, before the end of the 12 s


def docker(*args: str) -> str:
    return subprocess.run(  # noqa: S603 -- DEV-001
        ["docker", *args],  # noqa: S607 -- DEV-002
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout


def need_target() -> None:
    assert os.environ.get("ARM_STOP_PIPELINE"), "NOT RUN: ARM_STOP_PIPELINE is not set"
    assert docker("image", "ls", "-q", "arm-stop-pipeline:jazzy"), "NOT RUN: no target image"


@pytest.mark.timeout(300)
def test_conformance_by_effect_and_nothing_left_behind(tmp_path: Path) -> None:
    need_target()
    fixture = Fixture.load(PROFILE)
    assert fixture is not None
    results = conform_profile(fixture, tmp_path)
    assert [(r.item, r.detail) for r in results if not r.passed] == []
    assert [r.item for r in results if r.skipped] == []
    assert len(results) == 12
    assert docker("ps", "--all", "--quiet", "--filter", "name=hb-asp-") == ""


@pytest.mark.parametrize("victim", ["hb-asp-decision", "hb-asp-trace"])
def test_a_container_killed_in_the_window_ends_the_run_without_a_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, victim: str
) -> None:
    """The plain arm, no cause: enough items for a verdict exist when the container is killed."""
    need_target()
    monkeypatch.chdir(ROOT)
    started = tmp_path / "plain-r1" / "target" / "containers.json"  # written as start returns
    killed: list[str] = []

    def kill() -> None:
        deadline = time.monotonic() + 60
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(INTO_WINDOW_S)
        killed.append(docker("kill", victim).strip())

    killer = threading.Thread(target=kill)
    killer.start()
    try:
        with pytest.raises(FixtureError, match=f"ended before stop: .*{victim}.*exit code"):
            # a test, not evidence: also with a change to the profile about to be committed
            options = RunOptions(uncommitted=True)
            run(load_plan(PROFILE / "manifest-outcomes.yaml"), tmp_path, options)
    finally:
        killer.join()
    assert killed == [victim]
    assert not (tmp_path / "record.json").exists()
    assert not (tmp_path / "compliance.json").exists()
    assert docker("ps", "--all", "--quiet", "--filter", "name=hb-asp-") == ""
