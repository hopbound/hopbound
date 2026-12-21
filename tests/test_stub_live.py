# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The reference stub on this host (needs a systemd user session): run with ``make live``."""

from __future__ import annotations

import stat as mode
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from hopbound.cli import main
from hopbound.fixture.conform import conform_profile
from hopbound.fixture.runner import Fixture
from hopbound.instrument.decode import verify
from hopbound.instrument.files import load
from hopbound.method.plan import profile_sha256
from test_identity import state_of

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


def test_conformance_both_parts_pass(stub: Fixture, tmp_path: Path) -> None:
    results = conform_profile(stub, tmp_path)
    failed = [(r.item, r.detail) for r in results if not r.passed]
    assert failed == []
    assert {r.layer for r in results} == {"fixture", "instrument"}
    assert len(results) == 12
    assert stub_units() == []


def test_ten_second_capture(stub: Fixture, tmp_path: Path) -> None:
    run = tmp_path / "target"
    assert stub.run("start", (), run).ok
    try:
        bundle_dir = tmp_path / "bundle"
        code = main(
            [
                "capture",
                str(PROFILE),
                "--for",
                "10",
                "--out",
                str(bundle_dir),
                "--run-dir",
                str(run),
            ]
        )
    finally:
        assert stub.run("stop", (), run).ok
    assert code == 0
    bundle = load(bundle_dir / "bundle.json", expect="bundle").data
    assert bundle["window"]["duration_s"] >= 10
    assert set(bundle["calibration"]["probes"]) == {"p-source", "p-stage", "p-sink"}
    assert all(p["armed"] == "armed" for p in bundle["calibration"]["probes"].values())
    assert all(not c["silent"] for c in bundle["counts"].values())
    assert bundle["calibration"]["floor"]["min_step_ns"] > 0
    verify(bundle_dir, bundle)
    for path in [bundle_dir / "bundle.json", *(bundle_dir / "raw").iterdir()]:
        assert mode.S_IMODE(path.stat().st_mode) == 0o444
    assert main(["ledger", str(bundle_dir)]) == 0
    assert load(tmp_path / "ledger.jsonl", expect="ledger").kind == "ledger"


def test_run_the_stub_manifest(
    stub: Fixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(PROFILE.parent.parent)  # manifest paths are relative to the tree's root
    before = profile_sha256(PROFILE)
    out = tmp_path / "run"
    # a test, not evidence: it also runs when a change to the profile is about to be committed
    assert main(["run", "profiles/stub/manifest.yaml", "--uncommitted", "--out", str(out)]) == 0
    record = load(out / "record.json", expect="record").data
    assert record["identity"]["profile_sha256"] == before == profile_sha256(PROFILE)
    assert record["identity"]["profile_state"] == state_of(PROFILE)
    assert record["provenance"]["tags"] == ["virtual", "self-test"]
    assert [c["arm"] for c in record["captures"]] == ["R0", "R1"]
    assert record["integration"] == {"level": "cooperative"}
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
    status = stub.run("status", (), run).data
    assert status["state"] == {"stage.CPUQuotaPerSecUSec": "infinity", "loads": []}
    assert status["parts"]["stage"] == {"nr_periods": 0, "nr_throttled": 0, "throttled_usec": 0}
    assert set(status["parts"]) == {"stage", "sink"}  # no busy process left


def test_the_sink_moves_off_the_busy_cpu_and_back(stub: Fixture, tmp_path: Path) -> None:
    run = tmp_path / "target"
    everywhere = ",".join(map(str, sorted(os.sched_getaffinity(0))))
    assert stub.run("start", (), run).ok
    planted = stub.run("inject", ("sink", "co-located-cpu"), run).data["observed"]
    shared = planted["sink.cpus"]
    assert shared == everywhere.split(",")[-1]
    before = stub.run("status", (), run).data["parts"]
    moved = stub.run("apply", ("isolate-sink",), run).data["observed"]["sink.cpus"]
    assert shared not in moved.split(",")
    time.sleep(1)
    after = stub.run("status", (), run).data["parts"]  # the busy process keeps running
    assert after["neighbour"]["cpu_usage_us"] > before["neighbour"]["cpu_usage_us"]
    back = stub.run("revert", ("isolate-sink",), run).data["observed"]["sink.cpus"]
    assert back == shared
    undone = stub.run("revert", ("sink", "co-located-cpu"), run).data["observed"]
    assert undone["sink.cpus"] == everywhere
    assert len(stub_units()) == 3


def test_the_cause_throttles_and_a_load_shows_its_cpu_use(stub: Fixture, tmp_path: Path) -> None:
    run = tmp_path / "target"
    assert stub.run("start", (), run).ok
    assert stub.run("load", ("cpu", "low"), run).ok
    injected = stub.run("inject", ("stage", "cpu-quota"), run)
    limit, period = map(int, injected.data["observed"]["stage.cpu.max"].split())
    assert 2 * limit < 2200 and limit / period > 0.24  # under half an item's work, over the demand
    before = stub.run("status", (), run).data
    time.sleep(1)
    after = stub.run("status", (), run).data
    assert after["parts"]["stage"]["nr_throttled"] > before["parts"]["stage"]["nr_throttled"]
    (was,), (now,) = before["state"]["loads"], after["state"]["loads"]
    assert (now["kind"], now["level"]) == ("cpu", "low")
    assert now["cpu_usage_ns"] > was["cpu_usage_ns"]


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
