"""Chrome/Perfetto Trace Event JSON exporter."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from pytest_strata.collector import SessionClock, Span, Stratum

_VIRTUAL_TRACKS: tuple[tuple[int, str], ...] = (
    (1, "1: Lifecycle Phases"),
    (2, "2: Collection & Imports"),
    (3, "3: Fixture Graph"),
    (4, "4: Plugin Hooks"),
    (5, "5: Test Execution"),
)

_STRATUM_TO_TID: dict[Stratum, int] = {
    "bootstrap": 1,
    "collection": 2,
    "import": 2,
    "fixture": 3,
    "hook": 4,
    "test": 5,
}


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


def _ns_to_us(delta_ns: int) -> float:
    return round(delta_ns / 1_000, 3)


def build_perfetto_trace(spans: Sequence[Span], clock: SessionClock) -> dict[str, Any]:
    """Build a Chrome/Perfetto Trace Event JSON payload from collected spans."""
    workers = _ordered_workers(span.worker_id for span in spans)
    worker_pids = {worker_id: idx for idx, worker_id in enumerate(workers, start=1)}
    origin_ns = _resolve_origin_ns(spans, clock)

    trace_events: list[dict[str, Any]] = []

    for worker_id in workers:
        pid = worker_pids[worker_id]
        trace_events.append(
            {
                "name": "process_name",
                "ph": "M",
                "pid": pid,
                "args": {"name": worker_id},
            }
        )
        trace_events.append(
            {
                "name": "process_sort_index",
                "ph": "M",
                "pid": pid,
                "args": {"sort_index": pid},
            }
        )
        for tid, track_name in _VIRTUAL_TRACKS:
            trace_events.append(
                {
                    "name": "thread_name",
                    "ph": "M",
                    "pid": pid,
                    "tid": tid,
                    "args": {"name": track_name},
                }
            )
            trace_events.append(
                {
                    "name": "thread_sort_index",
                    "ph": "M",
                    "pid": pid,
                    "tid": tid,
                    "args": {"sort_index": tid},
                }
            )

    sorted_spans = sorted(
        spans,
        key=lambda span: (span.start_ns, span.end_ns, span.worker_id, span.span_id),
    )
    for span in sorted_spans:
        end_ns = max(span.start_ns, span.end_ns)
        tid = _STRATUM_TO_TID.get(span.stratum, 5)
        pid = worker_pids[span.worker_id]
        args: dict[str, Any] = {
            **span.metadata,
            "span_id": span.span_id,
            "parent_id": span.parent_id,
            "stratum": span.stratum,
            "worker_id": span.worker_id,
            "exclusive_us": _ns_to_us(max(0, span.exclusive_ns)),
        }
        trace_events.append(
            {
                "name": span.name,
                "cat": span.stratum,
                "ph": "X",
                "ts": _ns_to_us(span.start_ns - origin_ns),
                "dur": _ns_to_us(end_ns - span.start_ns),
                "pid": pid,
                "tid": tid,
                "args": args,
            }
        )

    return {
        "traceEvents": trace_events,
        "displayTimeUnit": "ms",
    }


def export_perfetto(spans: Sequence[Span], clock: SessionClock, out_path: Path) -> Path:
    """Write a Chrome/Perfetto Trace Event JSON file to ``out_path``."""
    payload = build_perfetto_trace(spans, clock)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return out_path
