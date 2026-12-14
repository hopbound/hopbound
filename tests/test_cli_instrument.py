# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``hopbound list|capture|stat|ledger`` from the command line (no live target)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from hopbound.cli import main
from hopbound.instrument.files import load
from instrument_support import DATA, KNOWN

STUB = Path(__file__).parent.parent / "profiles" / "stub"
EDGES_ONLY = """\
schema: hopbound/probes/v0
target: { name: edges-only, version: 0.0.1 }
reference_clock: host-mono
domains:
  - { id: timer, kind: edge-timer, clock: host-mono, binding: replay }
probes:
  - { id: p-in, domain: timer, source: edges, args: { file: in.jsonl } }
  - { id: p-out, domain: timer, source: edges, args: { file: out.jsonl } }
"""
EDGES_CHAIN = """\
schema: hopbound/chain/v0
path: { id: edges-only }
boundaries:
  - { id: b-in, probe: p-in, observed: true }
  - { id: b-out, probe: p-out, observed: true }
hops:
  - { from: b-in, to: b-out, visibility: boundary }
correlation: { strategy: in-band, field: edge }
"""


def _edges_profile(tmp_path: Path) -> tuple[Path, Path]:
    profile, run = tmp_path / "profile", tmp_path / "run"
    profile.mkdir()
    run.mkdir()
    (profile / "probes.yaml").write_text(EDGES_ONLY, encoding="utf-8")
    (profile / "chain.yaml").write_text(EDGES_CHAIN, encoding="utf-8")
    shutil.copy(DATA / "edges-stub-in.jsonl", run / "in.jsonl")
    shutil.copy(DATA / "edges-stub-out.jsonl", run / "out.jsonl")
    return profile, run


def test_list_prints_domains_and_probes(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list", str(STUB)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "reference clock: host-mono"
    assert out[1] == "domain host: kind host-process, clock host-mono, binding exec"
    assert out[2].startswith(
        "probe p-source: domain host, source jsonl, args {'file': 'source.jsonl'}"
    )
    assert len(out) == 5


def test_capture_from_the_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    profile, run = _edges_profile(tmp_path)
    out = tmp_path / "bundle"
    code = main(
        ["capture", str(profile), "--for", "0.01", "--out", str(out), "--run-dir", str(run)]
    )
    assert code == 0
    printed = capsys.readouterr().out
    # the edges lines name clock gt, the profile's timer domain is on host-mono: all lost
    assert printed.startswith("calibration: degraded")
    assert "p-in: events 0, lost 3, silent True" in printed
    assert "p-out: events 0, lost 3, silent True" in printed
    bundle = load(out / "bundle.json", expect="bundle").data
    assert [r["probe"] for r in bundle["raw"]] == ["p-in", "p-out"]
    assert bundle["provenance"] == {"tags": ["virtual"]}


STIMULATE = """\
#!/usr/bin/env python3
import json, os, time
run = os.environ["HOPBOUND_RUN_DIR"]
t = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
for name, at in (("in.jsonl", t), ("out.jsonl", t + 1)):
    with open(os.path.join(run, name), "a") as f:
        f.write(json.dumps({"edge": 2, "t": at, "clock": "host-mono"}) + "\\n")
print(json.dumps({"status": "ok"}))
"""


def test_capture_without_a_manifest_decodes_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # edges on host-mono: edge 1 from before the window, edge 2 written by `stimulate` inside it
    profile, run = _edges_profile(tmp_path)
    for name in ("in.jsonl", "out.jsonl"):
        (run / name).write_text('{"edge": 1, "t": 1, "clock": "host-mono"}\n', encoding="utf-8")
    (profile / "scripts").mkdir()
    script = profile / "scripts" / "stimulate"
    script.write_text(STIMULATE, encoding="utf-8")
    script.chmod(0o755)
    (profile / "fixture.yaml").write_text(
        "schema: hopbound/fixture/v0\nactions:\n  stimulate: { script: scripts/stimulate }\n",
        encoding="utf-8",
    )
    out = tmp_path / "bundle"
    argv = ["capture", str(profile), "--for", "0.01", "--out", str(out), "--run-dir", str(run)]
    assert main([*argv, "--stimulate"]) == 0
    printed = capsys.readouterr().out
    assert "p-in: events 1, lost 0, silent False" in printed
    assert "p-out: events 1, lost 0, silent False" in printed
    assert main(["ledger", str(out)]) == 0
    rows = (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()[1:]
    assert [(r["item"], r["hops"][0]["delta_ns"]) for r in map(json.loads, rows)] == [(2, 1)]


def test_capture_takes_the_run_directory_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile, run = _edges_profile(tmp_path)
    monkeypatch.setenv("HOPBOUND_RUN_DIR", str(run))
    assert main(["capture", str(profile), "--for", "0.01", "--out", str(tmp_path / "b")]) == 0


def test_capture_refusals(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    profile, run = _edges_profile(tmp_path)
    base = ["capture", str(profile), "--for", "0.01", "--run-dir", str(run)]
    assert main([*base, "--out", str(tmp_path / "a"), "--load", "cpu"]) == 1
    assert "--load takes <aggressor>:<level>, got 'cpu'" in capsys.readouterr().err
    assert main([*base, "--out", str(tmp_path / "b"), "--stimulate"]) == 1
    assert "need the profile's fixture" in capsys.readouterr().err
    assert main(["capture", str(profile), "--for", "-1", "--out", str(tmp_path / "c")]) == 1
    assert "window must be > 0 s" in capsys.readouterr().err


def test_ledger_writes_beside_the_bundle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = tmp_path / "stub-bundle"
    shutil.copytree(KNOWN / "stub-bundle", bundle)
    assert main(["ledger", str(bundle)]) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "clocks.json",
        "events.jsonl",
        "ledger.jsonl",
        "stub-bundle",
    ]
    assert sorted(p.name for p in bundle.iterdir()) == ["bundle.json", "raw"]
    assert "ledger: " in capsys.readouterr().out
