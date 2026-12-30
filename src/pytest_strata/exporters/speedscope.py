"""Official Speedscope evented flamegraph exporter."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pytest_strata import __version__
from pytest_strata.collector import SessionClock, Span

SPEEDSCOPE_SCHEMA = "https://www.speedscope.app/file-format-schema.json"


@dataclass(slots=True)
class _ActiveFrame:
    frame_idx: int
    end_ns: int
    span_id: int


def _ordered_workers(worker_ids: Iterable[str]) -> list[str]:
    unique = set(worker_ids)
    if not unique:
        return ["master"]
    ordered: list[str] = []
    if "master" in unique:
        ordered.append("master")
        unique.remove("master")
    ordered.extend(sorted(unique))
    return ordered


def _resolve_origin_ns(spans: Sequence[Span], clock: SessionClock) -> int:
    if not spans:
        return clock.mono_origin_ns
    min_start = min(span.start_ns for span in spans)
    return min(clock.mono_origin_ns, min_start)


def _close_frames_up_to(
    stack: list[_ActiveFrame],
    limit_ns: int,
    events: list[dict[str, Any]],
) -> None:
    """Close frames ending at or before ``limit_ns`` while preserving strict LIFO nesting."""
    while stack:
        min_end = min(frame.end_ns for frame in stack)
        if min_end > limit_ns:
            break

        # Find the deepest stack entry ending at min_end; any frames above it with a later
        # end time are temporarily closed and immediately reopened so the stack stays LIFO.
        lowest_idx = 0
        for idx, frame in enumerate(stack):
            if frame.end_ns == min_end:
                lowest_idx = idx
                break

        reopen: list[_ActiveFrame] = []
        while len(stack) > lowest_idx:
            top = stack.pop()
            events.append({"type": "C", "frame": top.frame_idx, "at": min_end})
            if top.end_ns > min_end:
                reopen.append(top)

        for frame in reversed(reopen):
            events.append({"type": "O", "frame": frame.frame_idx, "at": min_end})
            stack.append(frame)


def _build_worker_events(
    worker_spans: Sequence[Span],
    origin_ns: int,
    frame_index: dict[str, int],
    frames: list[dict[str, str]],
) -> tuple[int, int, list[dict[str, Any]]]:
    if not worker_spans:
        return (0, 0, [])

    normalized: list[tuple[int, int, int, int]] = []
    for span in worker_spans:
        idx = frame_index.get(span.name)
        if idx is None:
            idx = len(frames)
            frame_index[span.name] = idx
            frames.append({"name": span.name})
        start_rel = span.start_ns - origin_ns
        end_rel = max(start_rel, span.end_ns - origin_ns)
        normalized.append((start_rel, end_rel, idx, span.span_id))

    # Outer spans with the same start_ns must open before shorter inner spans.
    normalized.sort(key=lambda item: (item[0], -item[1], item[3]))

    events: list[dict[str, Any]] = []
    stack: list[_ActiveFrame] = []
    for start_rel, end_rel, idx, span_id in normalized:
        _close_frames_up_to(stack, start_rel, events)
        events.append({"type": "O", "frame": idx, "at": start_rel})
        stack.append(_ActiveFrame(frame_idx=idx, end_ns=end_rel, span_id=span_id))

    if stack:
        max_end = max(frame.end_ns for frame in stack)
        _close_frames_up_to(stack, max_end, events)

    start_value = events[0]["at"] if events else 0
    end_value = events[-1]["at"] if events else 0
    return (start_value, end_value, events)


def build_speedscope_profile(spans: Sequence[Span], clock: SessionClock) -> dict[str, Any]:
    """Build an official Speedscope evented profile payload from collected spans."""
    origin_ns = _resolve_origin_ns(spans, clock)
    workers = _ordered_workers(span.worker_id for span in spans)

    by_worker: dict[str, list[Span]] = {worker_id: [] for worker_id in workers}
    for span in spans:
        by_worker[span.worker_id].append(span)

    frames: list[dict[str, str]] = []
    frame_index: dict[str, int] = {}
    profiles: list[dict[str, Any]] = []

    for worker_id in workers:
        start_value, end_value, events = _build_worker_events(
            by_worker[worker_id],
            origin_ns,
            frame_index,
            frames,
        )
        profiles.append(
            {
                "type": "evented",
                "name": worker_id,
                "unit": "nanoseconds",
                "startValue": start_value,
                "endValue": end_value,
                "events": events,
            }
        )

    return {
        "$schema": SPEEDSCOPE_SCHEMA,
        "shared": {"frames": frames},
        "profiles": profiles,
        "name": "pytest-strata",
        "exporter": f"pytest-strata@{__version__}",
    }


def export_speedscope(spans: Sequence[Span], clock: SessionClock, out_path: Path) -> Path:
    """Write a Speedscope evented profile JSON file to ``out_path``."""
    payload = build_speedscope_profile(spans, clock)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return out_path
