# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Instrument conformance checks on recorded bundles, each with a case that must fail."""

from __future__ import annotations

import shutil
from pathlib import Path

from hopbound.instrument import conformance
from instrument_support import KNOWN, BundleSpec, build_bundle

STUB = Path(__file__).parent.parent / "profiles" / "stub"
GOOD = KNOWN / "stub-bundle"


def _silent(tmp_path: Path) -> Path:
    spec = BundleSpec(
        STUB / "probes.yaml",
        STUB / "chain.yaml",
        (0, 10_000),
        {"p-source": KNOWN / "loss-source.jsonl"},
    )
    build_bundle(tmp_path / "silent", spec)
    return tmp_path / "silent"


def test_probes_produce_events() -> None:
    passed, detail = conformance.probes_produce_events(GOOD)
    assert passed
    assert detail["silent"] == []


def test_probes_produce_events_fails_on_silent_probes(tmp_path: Path) -> None:
    passed, detail = conformance.probes_produce_events(_silent(tmp_path))
    assert not passed
    assert detail["silent"] == ["p-sink", "p-stage"]


def test_checksums_verify_and_fail_when_tampered(tmp_path: Path) -> None:
    assert conformance.checksums_verify(GOOD)[0]
    copy = tmp_path / "b"
    shutil.copytree(GOOD, copy)
    raw = copy / "raw" / "p-sink.jsonl"
    raw.chmod(0o644)
    raw.write_text("", encoding="utf-8")
    passed, detail = conformance.checksums_verify(copy)
    assert not passed
    assert "checksum of raw/p-sink.jsonl does not verify" in detail["error"]


def test_decode_twice_identical() -> None:
    passed, detail = conformance.decode_twice_identical(GOOD)
    assert passed
    assert detail["identical"] == {"events": True, "clocks": True, "ledger": True}


def test_observed_boundaries_have_events(tmp_path: Path) -> None:
    assert conformance.observed_boundaries_have_events(GOOD)[0]
    passed, detail = conformance.observed_boundaries_have_events(_silent(tmp_path))
    assert not passed
    assert detail["without_events"] == ["b-stage-in", "b-stage-out", "b-sink"]


def test_raw_checksum_by_probe() -> None:
    assert conformance.raw_checksum(GOOD, "p-sink") is not None
    assert conformance.raw_checksum(GOOD, "p-absent") is None
