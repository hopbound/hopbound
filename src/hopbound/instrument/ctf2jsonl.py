# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Convert a ros2_tracing CTF trace to JSON Lines (runs inside the target's container).

Usage: ``python3 ctf2jsonl.py <trace dir> <out.jsonl>``. Standard library and the babeltrace2
Python bindings (``bt2``) only; it imports nothing from Hopbound, so it runs where the trace is.

First line, the header: the converter's name, the trace's default clock class (name, frequency,
offset in seconds and cycles, whether the origin is the Unix epoch), and the CTF directory it read
(path relative to the output file, and a sha256 over its files: sorted lines
``<relative path>\\0<file sha256>\\n``). Then one line per event of the names in ``FIELDS``:
``{"cycles", "name", "vtid", "vpid", "procname", "f"}``, where ``cycles`` is the event's default
clock snapshot value and ``f`` holds the payload fields listed for that name. ``ns_from_origin``
is never written: it adds the clock class offset, an epoch-based origin, not the monotonic clock.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, TextIO

try:
    import bt2  # type: ignore[import-not-found]  # DEV-005 python3-bt2, in the container only
except ImportError:  # on the host: the converter's pure parts are imported by tests
    bt2 = None

FIELDS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "ros2:rcl_node_init": ("node_handle", "node_name", "namespace"),
        "ros2:rcl_publisher_init": ("rmw_publisher_handle", "node_handle", "topic_name"),
        "ros2:rcl_subscription_init": (
            "subscription_handle",
            "rmw_subscription_handle",
            "node_handle",
            "topic_name",
        ),
        "ros2:rclcpp_subscription_init": ("subscription_handle", "subscription"),
        "ros2:rclcpp_subscription_callback_added": ("subscription", "callback"),
        "ros2:rclcpp_timer_callback_added": ("timer_handle", "callback"),
        "ros2:rclcpp_timer_link_node": ("timer_handle", "node_handle"),
        "ros2:callback_start": ("callback", "is_intra_process"),
        "ros2:callback_end": ("callback",),
        "ros2:rmw_publish": ("rmw_publisher_handle", "timestamp"),
        "ros2:rmw_take": ("rmw_subscription_handle", "source_timestamp", "taken"),
    }
)
CONTEXT = ("vtid", "vpid", "procname")
ARGUMENTS = 2  # <trace dir> <out.jsonl>


def directory_sha256(root: Path) -> str:
    """sha256 over every regular file under ``root``: sorted ``<relpath>\\0<sha256>\\n`` lines."""
    entries = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        entries.append(f"{path.relative_to(root).as_posix()}\0{digest}\n")
    return hashlib.sha256("".join(sorted(entries)).encode("utf-8")).hexdigest()


def _value(field: Any) -> int | str:
    """An integer field as int, anything else as its string."""
    try:
        return int(field)
    except (TypeError, ValueError):
        return str(field)


def clock_entry(clock_class: Any) -> dict[str, Any]:
    """The header's clock object from a bt2 clock class."""
    return {
        "name": None if clock_class.name is None else str(clock_class.name),
        "frequency": int(clock_class.frequency),
        "offset_seconds": int(clock_class.offset.seconds),
        "offset_cycles": int(clock_class.offset.cycles),
        "origin_is_unix_epoch": bool(clock_class.origin_is_unix_epoch),
    }


def event_line(message: Any) -> dict[str, Any] | None:
    """One output line for an event message of a listed name, else None."""
    event = message.event
    name = str(event.name)
    wanted = FIELDS.get(name)
    if wanted is None:
        return None
    line: dict[str, Any] = {"cycles": int(message.default_clock_snapshot.value), "name": name}
    context = event.common_context_field
    for key in CONTEXT:
        line[key] = _value(context[key]) if context is not None and key in context else None
    payload = event.payload_field
    line["f"] = {k: _value(payload[k]) for k in wanted if payload is not None and k in payload}
    return line


def _clock_class_of(message: Any) -> Any:
    """The default clock class of a message's stream, or None."""
    stream = getattr(message, "stream", None)
    if stream is None:
        event = getattr(message, "event", None)
        stream = getattr(event, "stream", None)
    cls = getattr(stream, "cls", None)
    return getattr(cls, "default_clock_class", None)


def convert(messages: Iterable[Any], is_event: Any, header: dict[str, Any], out: TextIO) -> int:
    """Write the header (with the first clock class seen), then event lines; return the count.

    ``is_event`` tells event messages apart (``bt2._EventMessageConst`` in the container).
    Lines are buffered until the clock class is known, so the header is always first.
    """
    pending: list[dict[str, Any]] = []
    clock: dict[str, Any] | None = None
    count = 0

    def flush() -> None:
        out.write(json.dumps({**header, "clock": clock}, sort_keys=True) + "\n")

    for message in messages:
        if clock is None:
            cls = _clock_class_of(message)
            if cls is not None:
                clock = clock_entry(cls)
                flush()
                for held in pending:
                    out.write(json.dumps(held, sort_keys=True) + "\n")
                pending.clear()
        if not is_event(message):
            continue
        written = event_line(message)
        if written is None:
            continue
        count += 1
        if clock is None:
            pending.append(written)
        else:
            out.write(json.dumps(written, sort_keys=True) + "\n")
    if clock is None:
        flush()  # no clock class seen: the header says so (clock null), the adapter refuses
        for line in pending:
            out.write(json.dumps(line, sort_keys=True) + "\n")
    return count


def bindings_available() -> bool:
    """True where the babeltrace2 Python bindings import (the target's container)."""
    return bt2 is not None


def _messages(trace: Path) -> tuple[Iterator[Any], Any]:
    if bt2 is None:
        raise RuntimeError("bt2 (python3-bt2) not found: run inside the target's container")

    def is_event(message: Any) -> bool:
        return type(message) is bt2._EventMessageConst

    return iter(bt2.TraceCollectionMessageIterator(str(trace))), is_event


def main(argv: list[str]) -> int:
    """Convert one trace directory; exit 2 on usage errors."""
    if len(argv) != ARGUMENTS:
        print("usage: ctf2jsonl.py <trace dir> <out.jsonl>", file=sys.stderr)
        return 2
    trace, out_path = Path(argv[0]), Path(argv[1])
    if not trace.is_dir():
        print(f"ctf2jsonl: {trace}: not a directory", file=sys.stderr)
        return 2
    header = {
        "converter": "ctf2jsonl",
        "ctf": {
            "path": os.path.relpath(trace.resolve(), out_path.resolve().parent),
            "sha256": directory_sha256(trace),
        },
    }
    messages, is_event = _messages(trace)
    with out_path.open("w", encoding="utf-8") as out:
        count = convert(messages, is_event, header, out)
    print(f"ctf2jsonl: {count} events -> {out_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
