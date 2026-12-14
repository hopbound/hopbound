# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``hopbound conform``: fresh run directory, one JSON result per item, exit 0 only if all pass."""

from __future__ import annotations

from pathlib import Path

import pytest

from hopbound.cli import default_run_dir, main


def test_refuses_a_non_empty_run_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "left-over").write_text("x", encoding="utf-8")
    assert main(["conform", str(tmp_path), "--out", str(out)]) == 1
    assert "exists and is not empty" in capsys.readouterr().err


def test_profile_without_fixture_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "out"
    assert main(["conform", str(tmp_path), "--out", str(out)]) == 1
    assert "FAIL" in capsys.readouterr().out
    assert (out / "conformance").is_dir()


def test_failing_items_are_written_one_file_each(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "fixture.yaml").write_text(
        "schema: hopbound/fixture/v0\nactions: { status: { script: scripts/status } }\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    assert main(["conform", str(profile), "--out", str(out)]) == 1
    written = sorted(p.name for p in (out / "conformance").iterdir())
    assert "fixture-verbs-exist.json" in written
    assert "instrument-decode-twice-identical.json" in written
    assert len(written) == 12  # 9 fixture items, 3 instrument items
    assert "conform" in capsys.readouterr().out


def test_default_run_directory_is_under_hopbound_runs() -> None:
    assert default_run_dir("conform").parts[0] == "hopbound-runs"
