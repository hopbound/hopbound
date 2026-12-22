# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Runs an integration profile's fixture scripts (TIP verbs).

Each action is an executable ``scripts/<verb>`` declared in ``fixture.yaml``. The core runs it
with no shell, the profile directory as working directory, a minimal environment and a timeout;
the script prints one JSON object with ``status`` and writes files only into ``$HOPBOUND_RUN_DIR``.
A missing action makes the dependent step unavailable; it is never faked.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hopbound.instrument.files import HopboundFileError, check, load

DEFAULT_TIMEOUT_S = 60
BASE_PATH = "/usr/local/bin:/usr/bin:/bin"
PASSED_THROUGH = ("HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")


class FixtureError(Exception):
    """A fixture action that could not run or returned something other than one JSON object."""


class ActionUnavailable(FixtureError):
    """The profile does not offer the action."""


@dataclass(frozen=True)
class ActionResult:
    """One fixture action: what ran and what it returned."""

    verb: str
    args: tuple[str, ...]
    returncode: int
    data: dict[str, Any]
    stderr: str
    elapsed_s: float

    @property
    def ok(self) -> bool:
        """True when the script exited 0 and reported ``status: ok``."""
        return self.returncode == 0 and self.data.get("status") == "ok"


def says_running(status: Mapping[str, Any]) -> bool | str | None:
    """What a ``status`` result reports about the target: None when it has no ``running``, and
    what is wrong with it when that is neither true nor false."""
    if "running" not in status:
        return None
    running = status["running"]
    if isinstance(running, bool):
        return running
    return f"the fixture's status reports running: {json.dumps(running)}, neither true nor false"


def revertible(injection: Mapping[str, Any]) -> bool:
    """Whether ``revert`` can undo a declared injection (the default)."""
    return bool(injection.get("revertible", True))


@dataclass(frozen=True)
class Fixture:
    """The fixture of one integration profile."""

    profile_dir: Path
    spec: dict[str, Any] = field(repr=False)

    @classmethod
    def load(cls, profile_dir: Path) -> Fixture | None:
        """Read ``fixture.yaml``; ``None`` when the profile declares no fixture."""
        path = profile_dir / "fixture.yaml"
        if not path.exists():
            return None
        return cls(profile_dir.resolve(), load(path, expect="fixture").data)

    @property
    def verbs(self) -> tuple[str, ...]:
        """The actions the profile declares."""
        return tuple(self.spec["actions"])

    def offers(self, verb: str) -> bool:
        """True when the profile declares ``verb``."""
        return verb in self.spec["actions"]

    def script(self, verb: str) -> Path:
        """The executable for ``verb``; refuse one outside the profile or not executable."""
        if not self.offers(verb):
            raise ActionUnavailable(f"{self.profile_dir}: action '{verb}' is not offered")
        relative = str(self.spec["actions"][verb]["script"])
        path = (self.profile_dir / relative).resolve()
        if not path.is_relative_to(self.profile_dir):
            raise FixtureError(f"{path}: script outside the profile directory")
        if not path.is_file() or not os.access(path, os.X_OK):
            raise FixtureError(f"{path}: script missing or not executable")
        return path

    def environment(self, run_dir: Path) -> dict[str, str]:
        """The minimal environment a script runs with."""
        names = (*PASSED_THROUGH, *self.spec.get("environment", ()))
        env = {name: os.environ[name] for name in names if name in os.environ}
        env.update(
            {
                "PATH": BASE_PATH,
                "LANG": "C.UTF-8",
                "HOPBOUND_RUN_DIR": str(run_dir.resolve()),
                # a profile script must not write into its profile: that is the profile's identity
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        return env

    def run(self, verb: str, args: tuple[str, ...], run_dir: Path) -> ActionResult:
        """Run one action and parse its JSON result; raise FixtureError when that is impossible."""
        script = self.script(verb)
        timeout = int(self.spec["actions"][verb].get("timeout_s", DEFAULT_TIMEOUT_S))
        run_dir.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        try:
            done = subprocess.run(  # noqa: S603 -- DEV-001
                [str(script), *args],
                cwd=self.profile_dir,
                env=self.environment(run_dir),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise FixtureError(f"{script} {' '.join(args)}: timed out after {timeout} s") from exc
        except OSError as exc:
            raise FixtureError(f"{script}: cannot run: {exc.strerror}") from exc
        elapsed = time.monotonic() - started
        try:
            data = json.loads(done.stdout)
            check(data, "fixture", script, "result")
        except (json.JSONDecodeError, HopboundFileError) as exc:
            raise FixtureError(
                f"{script} {' '.join(args)}: exit {done.returncode}, output is not one JSON object "
                f"with a status: {done.stdout[:200]!r} {done.stderr[-400:]!r}"
            ) from exc
        return ActionResult(verb, args, done.returncode, data, done.stderr, elapsed)
