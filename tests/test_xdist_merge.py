"""Tests for xdist multi-worker trace serialization and controller merging."""

from __future__ import annotations

import json
from pathlib import Path

from pytest_strata.advisor import ModuleCollectionStats
from pytest_strata.collector import SessionClock, SpanCollector
from pytest_strata.exporters.perfetto import build_perfetto_trace
from pytest_strata.exporters.report import build_summary_report
from pytest_strata.fixture_tracer import FixtureStats
from pytest_strata.hooks_profiler import HookStats
from pytest_strata.import_tracer import ImportEvent
from pytest_strata.xdist_merge import (
    MergedWorkerData,
    merge_worker_payloads,
    serialize_worker_payload,
)


def test_serialize_and_merge_worker_ndjson_cleans_up_temp_files(tmp_path: Path) -> None:
    controller_clock = SessionClock(wall_origin_ns=1_000_000_000, mono_origin_ns=500_000)

    w0_clock = SessionClock(wall_origin_ns=1_000_000_000, mono_origin_ns=500_000)
    w0_collector = SpanCollector(clock=w0_clock, worker_id="gw0")
    parent = w0_collector.record(
        stratum="test",
        name="tests/test_a.py::test_one",
        start_ns=1_500_000,
        end_ns=4_500_000,
        exclusive_ns=1_000_000,
    )
    assert parent is not None
    w0_collector.record(
        stratum="fixture",
        name="db_session",
        start_ns=1_600_000,
        end_ns=3_600_000,
        exclusive_ns=2_000_000,
        parent_id=parent.span_id,
    )

    w1_clock = SessionClock(wall_origin_ns=1_000_000_000, mono_origin_ns=500_000)
    w1_collector = SpanCollector(clock=w1_clock, worker_id="gw1")
    w1_collector.record(
        stratum="test",
        name="tests/test_b.py::test_two",
        start_ns=2_000_000,
        end_ns=5_000_000,
    )

    w0_trace = tmp_path / "gw0.ndjson"
    w1_trace = tmp_path / "gw1.ndjson"

    p0 = serialize_worker_payload(
        collector=w0_collector,
        trace_path=w0_trace,
        collected_count=3,
        executed_count=2,
    )
    p1 = serialize_worker_payload(
        collector=w1_collector,
        trace_path=w1_trace,
        collected_count=4,
        executed_count=4,
    )

    # Payloads must be pure JSON/execnet-compatible primitives.
    roundtripped = [json.loads(json.dumps(p0)), json.loads(json.dumps(p1))]
    assert w0_trace.exists()
    assert w1_trace.exists()

    merged = merge_worker_payloads(controller_clock, roundtripped)
    assert isinstance(merged, MergedWorkerData)
    assert not w0_trace.exists()
    assert not w1_trace.exists()

    assert merged.worker_ids == ["gw0", "gw1"]
    assert merged.collected_count == 7
    assert merged.executed_count == 6
    assert len(merged.spans) == 3

    # Span IDs must be globally unique after merge while preserving parent-child links.
    span_ids = [s.span_id for s in merged.spans]
    assert len(set(span_ids)) == 3

    gw0_test = next(s for s in merged.spans if s.name == "tests/test_a.py::test_one")
    gw0_fix = next(s for s in merged.spans if s.name == "db_session")
    assert gw0_fix.parent_id == gw0_test.span_id
    assert gw0_test.worker_id == "gw0"
    assert gw0_fix.worker_id == "gw0"


def test_serialize_creates_temp_file_when_trace_path_omitted() -> None:
    clock = SessionClock(wall_origin_ns=2_000_000_000, mono_origin_ns=1_000_000)
    collector = SpanCollector(clock=clock, worker_id="gw0")
    collector.record(stratum="test", name="test_auto_tmp", start_ns=1_100_000, end_ns=2_100_000)

    payload = serialize_worker_payload(collector=collector, collected_count=1, executed_count=1)
    trace_path = Path(payload["trace_path"])
    assert trace_path.exists()

    merged = merge_worker_payloads(clock, [payload])
    assert not trace_path.exists()
    assert len(merged.spans) == 1
    assert merged.spans[0].name == "test_auto_tmp"


def test_clock_offset_alignment_same_and_different_mono_origins(tmp_path: Path) -> None:
    controller_clock = SessionClock(
        wall_origin_ns=10_000_000_000,
        mono_origin_ns=1_000_000,
    )

    # Worker 0 shares mono_origin_ns with controller, starts 50ms later in wall time.
    w0_clock = SessionClock(
        wall_origin_ns=10_050_000_000,
        mono_origin_ns=1_000_000,
    )
    w0_collector = SpanCollector(clock=w0_clock, worker_id="gw0")
    # 10ms after w0 start => 60ms after controller start.
    w0_collector.record(
        stratum="test",
        name="gw0_test",
        start_ns=11_000_000,
        end_ns=16_000_000,
        exclusive_ns=4_000_000,
    )

    # Worker 1 has a completely different mono_origin_ns and starts 120ms later in wall time.
    w1_clock = SessionClock(
        wall_origin_ns=10_120_000_000,
        mono_origin_ns=900_000_000,
    )
    w1_collector = SpanCollector(clock=w1_clock, worker_id="gw1")
    # 5ms after w1 start => 125ms after controller start.
    w1_collector.record(
        stratum="test",
        name="gw1_test",
        start_ns=905_000_000,
        end_ns=915_000_000,
        exclusive_ns=10_000_000,
    )
    w1_imports = [
        ImportEvent(
            module_name="numpy",
            trigger_file="tests/test_math.py",
            start_ns=901_000_000,
            inclusive_ns=2_000_000,
            exclusive_ns=2_000_000,
        )
    ]

    p0 = serialize_worker_payload(w0_collector, tmp_path / "w0.ndjson")
    p1 = serialize_worker_payload(
        w1_collector,
        tmp_path / "w1.ndjson",
        import_events=w1_imports,
    )

    merged = merge_worker_payloads(controller_clock, [p1, p0])

    s0 = next(s for s in merged.spans if s.name == "gw0_test")
    s1 = next(s for s in merged.spans if s.name == "gw1_test")

    # s0 shifted by +(10_050_000_000 - 10_000_000_000) = +50_000_000
    assert s0.start_ns == 61_000_000
    assert s0.end_ns == 66_000_000
    assert s0.duration_ns == 5_000_000
    assert s0.exclusive_ns == 4_000_000
    assert controller_clock.to_rel_ns(s0.start_ns) == 60_000_000
    assert controller_clock.to_wall_ns(s0.start_ns) == w0_clock.to_wall_ns(11_000_000)

    # s1 shifted into controller monotonic space: 1_000_000 + 125_000_000 = 126_000_000
    assert s1.start_ns == 126_000_000
    assert s1.end_ns == 136_000_000
    assert s1.duration_ns == 10_000_000
    assert controller_clock.to_rel_ns(s1.start_ns) == 125_000_000
    assert controller_clock.to_wall_ns(s1.start_ns) == w1_clock.to_wall_ns(905_000_000)

    # Chronological order: s0 (60ms) before s1 (125ms) even though p1 came first.
    assert [s.name for s in merged.spans] == ["gw0_test", "gw1_test"]

    # Import event timestamp is also aligned.
    assert len(merged.import_events) == 1
    assert controller_clock.to_rel_ns(merged.import_events[0].start_ns) == 121_000_000
    assert controller_clock.to_wall_ns(merged.import_events[0].start_ns) == w1_clock.to_wall_ns(
        901_000_000
    )


def test_aggregate_fixture_hook_module_stats_and_counts(tmp_path: Path) -> None:
    controller_clock = SessionClock(wall_origin_ns=5_000_000_000, mono_origin_ns=1_000_000)

    c0 = SpanCollector(clock=controller_clock, worker_id="gw0")
    c0.record(stratum="test", name="t0", start_ns=1_000_000, end_ns=2_000_000)

    c1 = SpanCollector(clock=controller_clock, worker_id="gw1")
    c1.record(stratum="test", name="t1", start_ns=1_500_000, end_ns=3_000_000)

    f0 = {
        ("db", "tests/conftest.py:10"): FixtureStats(
            name="db",
            scope="function",
            location="tests/conftest.py:10",
            dependencies=("config",),
            setup_count=3,
            teardown_count=3,
            total_setup_exclusive_ns=300_000_000,
            total_setup_inclusive_ns=400_000_000,
            total_teardown_ns=90_000_000,
            seen_modules={"tests/test_a.py"},
            seen_classes={"TestAlpha"},
        ),
        ("only_w0", "tests/test_a.py:5"): FixtureStats(
            name="only_w0",
            scope="module",
            location="tests/test_a.py:5",
            dependencies=(),
            setup_count=1,
            teardown_count=1,
            total_setup_exclusive_ns=50_000_000,
            total_setup_inclusive_ns=50_000_000,
            total_teardown_ns=10_000_000,
            seen_modules={"tests/test_a.py"},
        ),
    }
    f1 = {
        ("db", "tests/conftest.py:10"): FixtureStats(
            name="db",
            scope="function",
            location="tests/conftest.py:10",
            dependencies=("config",),
            setup_count=4,
            teardown_count=4,
            total_setup_exclusive_ns=450_000_000,
            total_setup_inclusive_ns=550_000_000,
            total_teardown_ns=110_000_000,
            seen_modules={"tests/test_b.py"},
            seen_classes={"TestBeta"},
        ),
    }

    h0 = {
        ("cov", "pytest_runtest_call"): HookStats(
            plugin_name="cov",
            hook_name="pytest_runtest_call",
            call_count=5,
            total_ns=250_000_000,
            max_ns=80_000_000,
        ),
        ("xdist", "pytest_runtest_logreport"): HookStats(
            plugin_name="xdist",
            hook_name="pytest_runtest_logreport",
            call_count=10,
            total_ns=20_000_000,
            max_ns=5_000_000,
        ),
    }
    h1 = {
        ("cov", "pytest_runtest_call"): HookStats(
            plugin_name="cov",
            hook_name="pytest_runtest_call",
            call_count=6,
            total_ns=300_000_000,
            max_ns=120_000_000,
        ),
    }

    m0 = {
        "tests/test_a.py": ModuleCollectionStats(
            module_path="tests/test_a.py",
            collection_ns=10_000_000,
            import_ns=20_000_000,
            collected_count=5,
            executed_count=5,
            generate_tests_ns=1_000_000,
        )
    }
    m1 = {
        "tests/test_a.py": ModuleCollectionStats(
            module_path="tests/test_a.py",
            collection_ns=8_000_000,
            import_ns=15_000_000,
            collected_count=5,
            executed_count=2,
            generate_tests_ns=500_000,
        )
    }

    p0 = serialize_worker_payload(
        c0,
        tmp_path / "w0.ndjson",
        fixture_stats=f0,
        hook_stats=h0,
        collected_count=5,
        executed_count=5,
        module_stats=m0,
        deselected_files=["tests/test_skip.py"],
    )
    p1 = serialize_worker_payload(
        c1,
        tmp_path / "w1.ndjson",
        fixture_stats=f1,
        hook_stats=h1,
        collected_count=6,
        executed_count=6,
        module_stats=m1,
        deselected_files=["tests/test_skip.py", "tests/test_other.py"],
    )

    merged = merge_worker_payloads(controller_clock, [p0, p1])

    assert merged.collected_count == 11
    assert merged.executed_count == 11
    assert merged.deselected_files == {"tests/test_skip.py", "tests/test_other.py"}

    db_stat = merged.fixture_stats[("db", "tests/conftest.py:10")]
    assert db_stat.setup_count == 7
    assert db_stat.teardown_count == 7
    assert db_stat.total_setup_exclusive_ns == 750_000_000
    assert db_stat.total_setup_inclusive_ns == 950_000_000
    assert db_stat.total_teardown_ns == 200_000_000
    assert db_stat.dependencies == ("config",)
    assert db_stat.seen_modules == {"tests/test_a.py", "tests/test_b.py"}
    assert db_stat.seen_classes == {"TestAlpha", "TestBeta"}
    assert ("only_w0", "tests/test_a.py:5") in merged.fixture_stats
    assert merged.scope_by_name == {"db": "function", "only_w0": "module"}

    cov_hook = merged.hook_stats[("cov", "pytest_runtest_call")]
    assert cov_hook.call_count == 11
    assert cov_hook.total_ns == 550_000_000
    assert cov_hook.max_ns == 120_000_000
    assert merged.hook_stats[("xdist", "pytest_runtest_logreport")].call_count == 10

    mod_stat = merged.module_stats["tests/test_a.py"]
    assert mod_stat.collection_ns == 18_000_000
    assert mod_stat.import_ns == 35_000_000
    assert mod_stat.collected_count == 5
    assert mod_stat.executed_count == 7
    assert mod_stat.generate_tests_ns == 1_500_000

    # Verify seamless compatibility with exporters.
    perfetto = build_perfetto_trace(merged.spans, controller_clock)
    pids = {
        ev["args"]["name"]: ev["pid"]
        for ev in perfetto["traceEvents"]
        if ev.get("name") == "process_name"
    }
    assert pids["gw0"] != pids["gw1"]

    report = build_summary_report(
        spans=merged.spans,
        collected=merged.collected_count,
        executed=merged.executed_count,
        workers=merged.worker_ids,
        fixture_stats=merged.fixture_stats,
        hook_stats=merged.hook_stats,
    )
    assert report["workers"] == ["gw0", "gw1"]
    assert report["collected"] == 11
    assert report["executed"] == 11


def test_merge_empty_or_missing_trace_path_is_safe(tmp_path: Path) -> None:
    controller_clock = SessionClock(wall_origin_ns=1_000_000, mono_origin_ns=100)

    empty = merge_worker_payloads(controller_clock, [])
    assert empty.spans == []
    assert empty.worker_ids == []
    assert empty.collected_count == 0
    assert empty.executed_count == 0

    missing_file_payload = {
        "trace_path": str(tmp_path / "does_not_exist.ndjson"),
        "worker_id": "gw0",
        "wall_origin_ns": 1_000_000,
        "mono_origin_ns": 100,
        "collected_count": 2,
        "executed_count": 0,
    }
    merged = merge_worker_payloads(controller_clock, [missing_file_payload])
    assert merged.spans == []
    assert merged.worker_ids == ["gw0"]
    assert merged.collected_count == 2
    assert merged.executed_count == 0
