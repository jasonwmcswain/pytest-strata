"""Core span data model, session clock, and thread-safe span collector."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

Stratum = Literal["bootstrap", "collection", "import", "fixture", "hook", "test"]

_VALID_STRATA: frozenset[str] = frozenset(
    {"bootstrap", "collection", "import", "fixture", "hook", "test"}
)


@dataclass(slots=True)
class Span:
    """Single lifecycle timing span measured in integer nanoseconds."""

    span_id: int
    parent_id: int | None
    stratum: Stratum
    name: str
    start_ns: int
    end_ns: int
    exclusive_ns: int
    worker_id: str = "master"
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def duration_ns(self) -> int:
        """Total inclusive span duration in nanoseconds."""
        return self.end_ns - self.start_ns

    def to_dict(self) -> dict[str, Any]:
        """Serialize the span to a JSON-compatible dictionary."""
        return {
            "span_id": self.span_id,
            "parent_id": self.parent_id,
            "stratum": self.stratum,
            "name": self.name,
            "start_ns": self.start_ns,
            "end_ns": self.end_ns,
            "exclusive_ns": self.exclusive_ns,
            "worker_id": self.worker_id,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Span:
        """Deserialize a span from a dictionary."""
        stratum_raw = str(data["stratum"])
        if stratum_raw not in _VALID_STRATA:
            raise ValueError(f"Invalid stratum: {stratum_raw!r}")
        parent_raw = data.get("parent_id")
        metadata_raw = data.get("metadata")
        return cls(
            span_id=int(data["span_id"]),
            parent_id=int(parent_raw) if parent_raw is not None else None,
            stratum=cast(Stratum, stratum_raw),
            name=str(data["name"]),
            start_ns=int(data["start_ns"]),
            end_ns=int(data["end_ns"]),
            exclusive_ns=int(data["exclusive_ns"]),
            worker_id=str(data.get("worker_id", "master")),
            metadata=dict(metadata_raw) if isinstance(metadata_raw, dict) else {},
        )


@dataclass(slots=True)
class SessionClock:
    """Pairs wall-clock and monotonic origins in integer nanoseconds."""

    wall_origin_ns: int = field(default_factory=time.time_ns)
    mono_origin_ns: int = field(default_factory=time.perf_counter_ns)

    @classmethod
    def now(cls) -> SessionClock:
        """Capture a synchronized wall and monotonic origin timestamp."""
        return cls(
            wall_origin_ns=time.time_ns(),
            mono_origin_ns=time.perf_counter_ns(),
        )

    def to_rel_ns(self, mono_ns: int) -> int:
        """Convert a monotonic timestamp to nanoseconds relative to session start."""
        return mono_ns - self.mono_origin_ns

    def to_wall_ns(self, mono_ns: int) -> int:
        """Convert a monotonic timestamp to wall-clock nanoseconds."""
        return self.wall_origin_ns + (mono_ns - self.mono_origin_ns)


class SpanCollector:
    """Thread-safe append-only collector for lifecycle spans with NDJSON I/O."""

    def __init__(
        self,
        clock: SessionClock | None = None,
        worker_id: str = "master",
        min_span_ns: int = 0,
    ) -> None:
        self.clock: SessionClock = clock if clock is not None else SessionClock.now()
        self.worker_id: str = worker_id
        self.min_span_ns: int = min_span_ns
        self._lock = threading.Lock()
        self._spans: list[Span] = []
        self._next_id: int = 1

    def record(
        self,
        stratum: Stratum,
        name: str,
        start_ns: int,
        end_ns: int,
        exclusive_ns: int | None = None,
        parent_id: int | None = None,
        worker_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        force: bool = False,
    ) -> Span | None:
        """Record a span unless its duration is below ``min_span_ns`` (unless ``force=True``)."""
        duration_ns = end_ns - start_ns
        if not force and duration_ns < self.min_span_ns:
            return None

        resolved_exclusive = duration_ns if exclusive_ns is None else exclusive_ns
        resolved_worker = self.worker_id if worker_id is None else worker_id
        resolved_metadata = dict(metadata) if metadata is not None else {}

        with self._lock:
            span_id = self._next_id
            self._next_id += 1
            span = Span(
                span_id=span_id,
                parent_id=parent_id,
                stratum=stratum,
                name=name,
                start_ns=start_ns,
                end_ns=end_ns,
                exclusive_ns=resolved_exclusive,
                worker_id=resolved_worker,
                metadata=resolved_metadata,
            )
            self._spans.append(span)
            return span

    def spans(self) -> list[Span]:
        """Return a snapshot list of all recorded spans."""
        with self._lock:
            return list(self._spans)

    def write_ndjson(self, path: Path) -> None:
        """Write all recorded spans to an NDJSON file."""
        snapshot = self.spans()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            for span in snapshot:
                fh.write(json.dumps(span.to_dict(), separators=(",", ":")) + "\n")

    @classmethod
    def read_ndjson(cls, path: Path) -> list[Span]:
        """Read spans from an NDJSON file."""
        loaded: list[Span] = []
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                payload = json.loads(stripped)
                if not isinstance(payload, dict):
                    raise ValueError(f"Expected JSON object in NDJSON line, got {type(payload)}")
                loaded.append(Span.from_dict(payload))
        return loaded
