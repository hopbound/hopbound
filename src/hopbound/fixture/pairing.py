# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Live clock pairing through the fixture's ``pair <clock>`` action.

The action prints ``{"status": "ok", "pairs": [{"t_ref_send", "t_other", "t_ref_recv"}, ...]}``,
integer ns, its reference stamps on the profile's reference clock. ``capture`` asks for it before
and after the window. A profile that does not offer it keeps the replayed pairs file. An action that
fails, or returns anything else, leaves the clock unaligned with the reason; it never stops a
capture.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from hopbound.fixture.runner import ActionResult, Fixture, FixtureError
from hopbound.instrument.capture import PairingFailed, Seams, pair_source
from hopbound.instrument.clocks import Pair
from hopbound.instrument.decode import domain_clocks

FIELDS = ("t_ref_send", "t_other", "t_ref_recv")
Act = Callable[..., ActionResult]


def _pair(value: object) -> Pair:
    numbers = [value.get(name) for name in FIELDS] if isinstance(value, dict) else []
    whole = [n for n in numbers if isinstance(n, int) and not isinstance(n, bool)]
    if len(whole) != len(FIELDS):
        raise PairingFailed(f"not a pair: {value!r}")
    return Pair(*whole)


def with_live_pairs(
    seams: Seams, fixture: Fixture | None, probes: Mapping[str, Any], act: Act
) -> Seams:
    """The same seams, pairing through ``act("pair", <clock>)`` when the profile offers it."""
    if fixture is None or not fixture.offers("pair") or seams.pairs is not pair_source:
        return seams
    clocks = domain_clocks(probes)

    def live(probe: Mapping[str, Any], _path: Path | None, _phase: str) -> list[Pair]:
        clock = clocks[probe["id"]]
        try:
            result = act("pair", clock)
        except FixtureError as exc:
            raise PairingFailed(str(exc)) from exc
        pairs = result.data.get("pairs")
        if not result.ok or not isinstance(pairs, list):
            raise PairingFailed(f"pair {clock}: {result.data.get('error', 'no pairs returned')}")
        return [_pair(p) for p in pairs]

    return dataclasses.replace(seams, pairs=live)
