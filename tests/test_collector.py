from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from pytest_strata.collector import SessionClock, Span, SpanCollector, Stratum


def test_span_duration_ns_and_defaults() -> None:
    stratum: Stratum = "test"
    span = Span(
        span_id=1,
        parent_id=None,
        stratum=stratum,
        name="tests/test_example.py::test_one",
        start_ns=1_000,
        end_ns=5_500,
        exclusive_ns=4_500,
    )

    assert span.duration_ns == 4_500
    assert span.worker_id == "master"
    assert span.metadata == {}


def test_session_clock_conversions() -> None:
    clock = SessionClock(
        wall_origin_ns=1_700_000_000_000_000_000,
        mono_origin_ns=50_000_000_000,
    )

    assert clock.to_rel_ns(50_000_000_000) == 0
    assert clock.to_rel_ns(50_002_500_000) == 2_500_000
    assert clock.to_wall_ns(50_002_500_000) == 1_700_000_000_002_500_000

    live_clock = SessionClock.now()
    assert live_clock.wall_origin_ns > 0
    assert live_clock.mono_origin_ns > 0


def test_collector_min_span_filtering_and_force() -> None:
    collector = SpanCollector(min_span_ns=500_000)

    dropped = collector.record(
        stratum="import",
        name="tiny_mod",
        start_ns=100,
        end_ns=200_100,
    )
    meta = {"trigger": "tests/test_a.py"}
    kept = collector.record(
        stratum="import",
        name="heavy_mod",
        start_ns=300_000,
        end_ns=900_000,
        exclusive_ns=450_000,
        metadata=meta,
    )
    meta["trigger"] = "mutated"
    forced = collector.record(
        stratum="bootstrap",
        name="quick_bootstrap",
        start_ns=0,
        end_ns=10_000,
        force=True,
    )

    assert dropped is None
    assert kept is not None
    assert kept.duration_ns == 600_000
    assert kept.exclusive_ns == 450_000
    assert kept.metadata == {"trigger": "tests/test_a.py"}
    assert forced is not None
    assert forced.exclusive_ns == 10_000

    spans = collector.spans()
    assert len(spans) == 2
    assert [s.name for s in spans] == ["heavy_mod", "quick_bootstrap"]
    assert [s.span_id for s in spans] == [1, 2]
    spans.clear()
    assert len(collector.spans()) == 2


def test_collector_thread_safe_incremental_ids() -> None:
    collector = SpanCollector()
    total_threads = 8
    spans_per_thread = 50

    def worker(worker_idx: int) -> None:
        for idx in range(spans_per_thread):
            collector.record(
                stratum="hook",
                name=f"hook_{worker_idx}_{idx}",
                start_ns=idx * 100,
                end_ns=(idx + 1) * 100,
            )

    with ThreadPoolExecutor(max_workers=total_threads) as pool:
        list(pool.map(worker, range(total_threads)))

    spans = collector.spans()
    expected_count = total_threads * spans_per_thread
    assert len(spans) == expected_count
    assert [s.span_id for s in spans] == list(range(1, expected_count + 1))


def test_collector_ndjson_round_trip(tmp_path: Path) -> None:
    clock = SessionClock(wall_origin_ns=10_000, mono_origin_ns=5_000)
    collector = SpanCollector(clock=clock, worker_id="gw0")

    parent = collector.record(
        stratum="fixture",
        name="db_session",
        start_ns=100,
        end_ns=1_100,
        exclusive_ns=600,
        metadata={"scope": "session"},
    )
    assert parent is not None
    collector.record(
        stratum="fixture",
        name="db_engine",
        start_ns=200,
        end_ns=700,
        parent_id=parent.span_id,
        metadata={"scope": "session"},
    )

    ndjson_path = tmp_path / "nested" / "trace.ndjson"
    collector.write_ndjson(ndjson_path)
    ndjson_path.write_text(ndjson_path.read_text(encoding="utf-8") + "\n\n", encoding="utf-8")

    loaded = SpanCollector.read_ndjson(ndjson_path)
    assert loaded == collector.spans()
    assert loaded[0].worker_id == "gw0"
    assert loaded[1].parent_id == parent.span_id


def test_span_from_dict_rejects_invalid_stratum() -> None:
    with pytest.raises(ValueError, match="Invalid stratum"):
        Span.from_dict(
            {
                "span_id": 1,
                "parent_id": None,
                "stratum": "unknown",
                "name": "bad",
                "start_ns": 0,
                "end_ns": 10,
                "exclusive_ns": 10,
            }
        )
