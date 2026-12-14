# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Capture: the calibration bracket and its verdicts, refusals, read-only bundles, loss counts."""

from __future__ import annotations

import json
import stat as mode
from pathlib import Path
from typing import Any

import pytest

from hopbound.cli import main
from hopbound.instrument import stat
from hopbound.instrument.capture import (
    CaptureRefused,
    Options,
    Target,
    capture,
    read_floor,
)
from hopbound.instrument.clocks import Pair
from hopbound.instrument.decode import read_pairs, render
from hopbound.instrument.files import HopboundFileError, load
from instrument_support import (
    DATA,
    KNOWN,
    BundleSpec,
    build_bundle,
    env,
    fake_seams,
    ticking_clock,
)

STUB = Path(__file__).parent.parent / "profiles" / "stub"


def _stub_target(run_dir: Path) -> Target:
    probes = load(STUB / "probes.yaml", expect="probes").data
    chain = load(STUB / "chain.yaml", expect="chain").data
    return Target(probes, chain, run_dir)


def _stub_files(run_dir: Path) -> Path:
    """One complete item inside the fake window [1_000_000, 1_002_000]."""
    run_dir.mkdir(parents=True)
    lines = {
        "source.jsonl": [("b-emit", 1_000_100)],
        "stage.jsonl": [("b-stage-in", 1_000_200), ("b-stage-out", 1_000_300)],
        "sink.jsonl": [("b-sink", 1_000_400)],
    }
    for name, entries in lines.items():
        text = "".join(
            json.dumps({"b": b, "id": 1, "t": t, "clock": "host-mono"}) + "\n" for b, t in entries
        )
        (run_dir / name).write_text(text, encoding="utf-8")
    return run_dir


def _capture_stub(tmp_path: Path, **seams: Any) -> dict[str, Any]:
    target = _stub_target(_stub_files(tmp_path / "run"))
    options = Options(seams=fake_seams(clock=ticking_clock(1_000_000, 1000), **seams))
    return capture(target, 1e-6, tmp_path / "bundle", options)


# Calibration verdicts from fakes


def test_verdict_clean_case_ok(tmp_path: Path) -> None:
    bundle = _capture_stub(tmp_path)
    assert bundle["window"]["start_ns"] == 1_000_000
    assert bundle["window"]["end_ns"] == 1_002_000
    assert bundle["calibration"]["verdict"] == "ok"
    assert bundle["calibration"]["reasons"] == []
    assert bundle["counts"] == {
        "p-source": {"events": 1, "lost": 0, "silent": False},
        "p-stage": {"events": 2, "lost": 0, "silent": False},
        "p-sink": {"events": 1, "lost": 0, "silent": False},
    }


def test_verdict_probe_not_armed_refuses_to_open_the_window(tmp_path: Path) -> None:
    with pytest.raises(
        CaptureRefused, match="not armed before the window: p-sink, p-source, p-stage"
    ):
        _capture_stub(tmp_path, armed="not_armed")
    assert not (tmp_path / "bundle").exists()


def test_verdict_boot_id_changed_fails_and_ledger_refuses(tmp_path: Path) -> None:
    bundle = _capture_stub(tmp_path, post=env(boot_id="00000000-0000-0000-0000-000000000002"))
    assert bundle["calibration"]["verdict"] == "fail"
    assert bundle["calibration"]["reasons"] == ["boot_id changed"]
    with pytest.raises(HopboundFileError, match="calibration verdict fail: boot_id changed"):
        render(tmp_path / "bundle")
    assert main(["ledger", str(tmp_path / "bundle")]) == 1
    assert not (tmp_path / "ledger.jsonl").exists()


def test_verdict_kernel_changed_fails(tmp_path: Path) -> None:
    bundle = _capture_stub(tmp_path, post=env(kernel="6.0.1-test"))
    assert (bundle["calibration"]["verdict"], bundle["calibration"]["reasons"]) == (
        "fail",
        ["kernel changed"],
    )


def test_verdict_governor_changed_degraded(tmp_path: Path) -> None:
    bundle = _capture_stub(tmp_path, post=env(governor={"cpu0": "powersave"}))
    assert bundle["calibration"]["verdict"] == "degraded"
    assert bundle["calibration"]["reasons"] == ["governor changed"]
    assert bundle["calibration"]["environment"]["changed"] == ["governor"]


def test_verdict_thermal_plus_11_degraded_plus_10_ok(tmp_path: Path) -> None:
    hot = _capture_stub(tmp_path / "a", post=env(thermal_milli_c={"thermal_zone0": 51000}))
    assert hot["calibration"]["verdict"] == "degraded"
    assert hot["calibration"]["reasons"] == ["thermal thermal_zone0 moved more than 10 degC"]
    warm = _capture_stub(tmp_path / "b", post=env(thermal_milli_c={"thermal_zone0": 50000}))
    assert warm["calibration"]["verdict"] == "ok"


def test_verdict_fits_disagree_unaligned_and_degraded(tmp_path: Path) -> None:
    probes = load(DATA / "gt-probes.yaml", expect="probes").data
    chain = load(DATA / "gt-chain.yaml", expect="chain").data
    good = read_pairs(DATA / "pairs-gt.jsonl")

    def pairs(_probe: Any, _path: Path | None, phase: str) -> list[Pair]:
        shift = 1_000_000 if phase == "post" else 0  # post fit: a different offset
        return [Pair(p.t_ref_send + shift, p.t_other, p.t_ref_recv + shift) for p in good[phase]]

    seams = fake_seams(clock=ticking_clock(1_000_500, 50_000))
    seams.pairs = pairs
    bundle = capture(Target(probes, chain, DATA), 1e-6, tmp_path / "b", Options(seams=seams))
    assert bundle["calibration"]["verdict"] == "degraded"
    assert bundle["calibration"]["reasons"] == ["clock gt: pre and post fits disagree; unaligned"]
    assert [m["agree"] for m in bundle["calibration"]["mappings"]] == [False]
    rows = [json.loads(x) for x in render(tmp_path / "b").ledger.splitlines()[1:]]
    assert len(rows) == 3
    for row in rows:
        assert row["unaligned"] == ["b-in", "b-out"]
        assert "end_to_end_ns" not in row
        assert "residual_ns" not in row
    clocks = json.loads(render(tmp_path / "b").clocks)
    assert [e["method"] for e in clocks["entries"]] == ["unaligned", "identity"]


# The floor of the real reference clock


def test_floor_present_and_plausible() -> None:
    floor = read_floor("host-mono")
    assert floor["clock"] == "host-mono"
    assert floor["reads"] == 10_000
    assert 0 < floor["min_step_ns"] <= 1_000_000
    assert type(floor["median_read_ns"]) is int
    assert floor["median_read_ns"] >= 0
    assert type(floor["getres_ns"]) is int


def test_floor_refused_for_a_clock_without_a_reader() -> None:
    with pytest.raises(CaptureRefused, match="no floor reader for reference clock 'gt'"):
        read_floor("gt")


# Loss, silence, read-only bundles, checksums


def _lossy(tmp_path: Path) -> Path:
    spec = BundleSpec(
        STUB / "probes.yaml",
        STUB / "chain.yaml",
        (0, 10_000),
        {"p-source": KNOWN / "loss-source.jsonl"},
    )
    build_bundle(tmp_path / "bundle", spec)
    return tmp_path / "bundle"


def test_three_corrupt_lines_and_a_two_id_gap_lose_five(tmp_path: Path) -> None:
    bundle_dir = _lossy(tmp_path)
    bundle = load(bundle_dir / "bundle.json", expect="bundle").data
    assert bundle["counts"]["p-source"] == {"events": 6, "lost": 5, "silent": False}
    assert bundle["calibration"]["probes"]["p-source"]["lost"] == 5
    assert stat.summary(bundle_dir)["probes"]["p-source"]["lost"] == 5
    assert "probe p-source lost 5" in bundle["calibration"]["reasons"]


def test_silent_probes_reported(tmp_path: Path) -> None:
    bundle = load(_lossy(tmp_path) / "bundle.json", expect="bundle").data
    assert bundle["counts"]["p-stage"] == {"events": 0, "lost": 0, "silent": True}
    assert bundle["counts"]["p-sink"] == {"events": 0, "lost": 0, "silent": True}
    assert bundle["calibration"]["verdict"] == "degraded"
    assert "probe p-stage silent" in bundle["calibration"]["reasons"]
    assert "probe p-sink silent" in bundle["calibration"]["reasons"]


def test_bundle_is_read_only_and_valid(tmp_path: Path) -> None:
    bundle_dir = _lossy(tmp_path)
    files = [bundle_dir / "bundle.json", *sorted((bundle_dir / "raw").iterdir())]
    assert [f.name for f in files] == ["bundle.json", "p-source.jsonl"]
    for path in files:
        assert mode.S_IMODE(path.stat().st_mode) == 0o444
    assert main(["validate", str(bundle_dir / "bundle.json")]) == 0


def test_tampered_raw_file_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bundle_dir = _lossy(tmp_path)
    raw = bundle_dir / "raw" / "p-source.jsonl"
    raw.chmod(0o644)
    raw.write_text(raw.read_text(encoding="utf-8") + "\n ", encoding="utf-8")
    assert main(["stat", str(bundle_dir)]) == 1
    assert main(["ledger", str(bundle_dir)]) == 1
    assert "checksum of raw/p-source.jsonl does not verify" in capsys.readouterr().err


def test_capture_refuses_bad_window_and_non_empty_out(tmp_path: Path) -> None:
    target = _stub_target(_stub_files(tmp_path / "run"))
    with pytest.raises(CaptureRefused, match="window must be > 0 s"):
        capture(target, 0, tmp_path / "b1", Options(seams=fake_seams()))
    (tmp_path / "b2").mkdir()
    (tmp_path / "b2" / "x").write_text("x", encoding="utf-8")
    with pytest.raises(CaptureRefused, match="exists and is not empty"):
        capture(target, 1, tmp_path / "b2", Options(seams=fake_seams()))


def test_capture_refuses_relative_probe_without_run_dir(tmp_path: Path) -> None:
    target = _stub_target(tmp_path)
    no_run_dir = Target(target.probes, target.chain, None)
    with pytest.raises(CaptureRefused, match="relative file 'source.jsonl' and no run directory"):
        capture(no_run_dir, 1, tmp_path / "b", Options(seams=fake_seams()))


def test_stat_prints_verdict_first(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bundle_dir = _lossy(tmp_path)
    assert main(["stat", str(bundle_dir)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "calibration: degraded"
    assert any(line.split()[:3] == ["p-source", "6", "5"] for line in out)
