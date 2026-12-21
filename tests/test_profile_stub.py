# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The stub's integration profile: every file validates; every declared verb has an executable."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hopbound.cli import main
from hopbound.fixture.runner import Fixture

PROFILE = Path(__file__).resolve().parent.parent / "profiles" / "stub"
FILES = sorted(PROFILE.glob("*.yaml"))


def test_profile_has_every_file() -> None:
    assert [f.name for f in FILES] == [
        "chain.yaml",
        "contracts.yaml",
        "fixture.yaml",
        "manifest-fail.yaml",
        "manifest-loop.yaml",
        "manifest-no-violation.yaml",
        "manifest-outcomes.yaml",
        "manifest-selftest-neighbour.yaml",
        "manifest-selftest-quota.yaml",
        "manifest-selftest-slight.yaml",
        "manifest.yaml",
        "port.yaml",
        "probes.yaml",
    ]


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_validate_accepts_each_example(path: Path) -> None:
    assert main(["validate", str(path)]) == 0


def test_every_tip_verb_is_declared_and_executable() -> None:
    fixture = Fixture.load(PROFILE)
    assert fixture is not None
    assert set(fixture.verbs) == {
        "describe",
        "start",
        "stop",
        "status",
        "reset",
        "load",
        "stimulate",
        "inject",
        "revert",
        "apply",
        "collect",
    }
    for verb in fixture.verbs:
        assert os.access(fixture.script(verb), os.X_OK)
