# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The reference stub on this host (needs a systemd user session): run with ``make live``."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from hopbound.fixture.conform import conform_fixture
from hopbound.fixture.runner import Fixture

pytestmark = pytest.mark.live
PROFILE = Path(__file__).resolve().parent.parent / "profiles" / "stub"


def stub_units() -> list[str]:
    out = subprocess.run(  # noqa: S603 -- DEV-001
        ["systemctl", "--user", "list-units", "--all", "--plain", "--no-legend", "hb-stub-*"],  # noqa: S607 -- DEV-002
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    ).stdout
    return [line.split()[0] for line in out.splitlines() if line.strip()]


@pytest.fixture
def stub(tmp_path: Path) -> Iterator[Fixture]:
    fixture = Fixture.load(PROFILE)
    assert fixture is not None
    fixture.run("reset", (), tmp_path / "target")
    yield fixture
    fixture.run("reset", (), tmp_path / "target")


def test_conformance_fixture_part_passes(stub: Fixture, tmp_path: Path) -> None:
    results = conform_fixture(stub, tmp_path)
    failed = [(r.item, r.detail) for r in results if not r.passed]
    assert failed == []
    assert stub_units() == []


def test_stop_leaves_no_unit_and_is_idempotent(stub: Fixture, tmp_path: Path) -> None:
    run = tmp_path / "target"
    assert stub.run("start", (), run).ok
    assert len(stub_units()) == 3
    assert stub.run("load", ("cpu", "low"), run).ok
    assert len(stub_units()) == 4
    assert stub.run("stop", (), run).ok
    assert stub_units() == []
    assert stub.run("stop", (), run).ok
    assert stub_units() == []


def test_reset_clears_an_abandoned_run(stub: Fixture, tmp_path: Path) -> None:
    """A run abandoned mid-way (stub running, quota injected, no stop) is cleared by reset alone."""
    run = tmp_path / "target"
    assert stub.run("start", (), run).ok
    assert stub.run("inject", ("stage", "cpu-quota"), run).ok
    assert stub.run("load", ("cpu", "low"), run).ok
    assert len(stub_units()) == 4
    assert stub.run("reset", (), tmp_path / "another-run").ok
    assert stub_units() == []
    assert stub.run("start", (), run).ok
    state = stub.run("status", (), run).data["state"]
    assert state == {"stage.CPUQuotaPerSecUSec": "infinity", "loads": []}


def test_stopping_one_process_collapses_the_stub(stub: Fixture, tmp_path: Path) -> None:
    """Processes are joined by pipes: when the stage goes, source and sink end too."""
    run = tmp_path / "target"
    assert stub.run("start", (), run).ok
    stage = next(u for u in stub_units() if u.startswith("hb-stub-stage-"))
    subprocess.run(  # noqa: S603 -- DEV-001
        ["systemctl", "--user", "stop", stage],  # noqa: S607 -- DEV-002
        check=True,
        timeout=15,
    )
    deadline = time.monotonic() + 10
    while stub_units() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert stub_units() == []
    assert not stub.run("status", (), run).data["running"]
