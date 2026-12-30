from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pytest_strata.advisor import Recommendation
from pytest_strata.collector import SessionClock, Span
from pytest_strata.exporters import (
    build_summary_report,
    compare_reports,
    export_perfetto,
    export_speedscope,
    export_summary_report,
)
from pytest_strata.fixture_tracer import FixtureStats
from pytest_strata.hooks_profiler import HookStats
from pytest_strata.import_tracer import ImportEvent


def _make_sample_spans() -> list[Span]:
    base = 1_000_000_000
    return [
        Span(
            span_id=1,
            parent_id=None,
            stratum="bootstrap",
            name="pytest_configure",
            start_ns=base + 0,
            end_ns=base + 2_000_000,
            exclusive_ns=2_000_000,
            worker_id="master",
            metadata={"phase": "configure"},
        ),
        Span(
            span_id=2,
            parent_id=None,
            stratum="collection",
            name="tests/test_alpha.py",
            start_ns=base + 2_000_000,
            end_ns=base + 6_000_000,
            exclusive_ns=1_000_000,
            worker_id="master",
        ),
        Span(
            span_id=3,
            parent_id=2,
            stratum="import",
            name="pandas",
            start_ns=base + 2_500_000,
            end_ns=base + 5_500_000,
            exclusive_ns=3_000_000,
            worker_id="master",
            metadata={"trigger": "tests/test_alpha.py"},
        ),
        Span(
            span_id=4,
            parent_id=None,
            stratum="test",
            name="tests/test_alpha.py::test_one",
            start_ns=base + 6_000_000,
            end_ns=base + 12_000_000,
            exclusive_ns=3_000_000,
            worker_id="gw0",
        ),
        Span(
            span_id=5,
            parent_id=4,
            stratum="fixture",
            name="db_session",
            start_ns=base + 6_500_000,
            end_ns=base + 9_500_000,
            exclusive_ns=2_000_000,
            worker_id="gw0",
        ),
        Span(
            span_id=6,
            parent_id=5,
            stratum="hook",
            name="cov:pytest_runtest_call",
            start_ns=base + 7_000_000,
            end_ns=base + 8_000_000,
            exclusive_ns=1_000_000,
            worker_id="gw1",
        ),
    ]


def _validate_speedscope_events(events: list[dict[str, Any]]) -> dict[int, int]:
    """Verify ascending `at` order and strict LIFO balance; return total time per frame."""
    stack: list[tuple[int, int]] = []
    totals: dict[int, int] = {}
    prev_at = -1
    for ev in events:
        at = ev["at"]
        assert isinstance(at, int)
        assert at >= 0
        assert at >= prev_at
        prev_at = at
        frame = ev["frame"]
        if ev["type"] == "O":
            stack.append((frame, at))
        elif ev["type"] == "C":
            assert stack, f"Unexpected close for frame {frame} at {at} with empty stack"
            top_frame, open_at = stack.pop()
            assert top_frame == frame, f"Expected close for {top_frame}, got {frame}"
            totals[frame] = totals.get(frame, 0) + (at - open_at)
        else:
            raise AssertionError(f"Unknown event type: {ev['type']}")
    assert stack == [], f"Unclosed frames remaining: {stack}"
    return totals


def test_export_perfetto_tracks_microseconds_and_worker_pids(tmp_path: Path) -> None:
    clock = SessionClock(wall_origin_ns=1_700_000_000_000_000_000, mono_origin_ns=1_000_000_000)
    spans = _make_sample_spans()
    out_path = tmp_path / "artifacts" / "trace.perfetto.json"

    returned = export_perfetto(spans, clock, out_path)
    assert returned == out_path
    assert out_path.exists()

    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["displayTimeUnit"] == "ms"
    events = data["traceEvents"]
    assert isinstance(events, list)

    meta_events = [e for e in events if e["ph"] == "M"]
    x_events = [e for e in events if e["ph"] == "X"]
    assert len(x_events) == len(spans)

    process_names = {
        e["args"]["name"]: e["pid"] for e in meta_events if e["name"] == "process_name"
    }
    assert set(process_names) == {"master", "gw0", "gw1"}
    assert len(set(process_names.values())) == 3

    expected_tracks = {
        1: "1: Lifecycle Phases",
        2: "2: Collection & Imports",
        3: "3: Fixture Graph",
        4: "4: Plugin Hooks",
        5: "5: Test Execution",
    }
    for pid in process_names.values():
        thread_names = {
            e["tid"]: e["args"]["name"]
            for e in meta_events
            if e["name"] == "thread_name" and e["pid"] == pid
        }
        assert thread_names == expected_tracks

    by_name = {e["name"]: e for e in x_events}
    assert by_name["pytest_configure"]["tid"] == 1
    assert by_name["pytest_configure"]["ts"] == 0.0
    assert by_name["pytest_configure"]["dur"] == 2000.0
    assert by_name["pytest_configure"]["pid"] == process_names["master"]

    assert by_name["tests/test_alpha.py"]["tid"] == 2
    assert by_name["pandas"]["tid"] == 2
    assert by_name["pandas"]["ts"] == 2500.0
    assert by_name["pandas"]["dur"] == 3000.0

    assert by_name["db_session"]["tid"] == 3
    assert by_name["db_session"]["pid"] == process_names["gw0"]
    assert by_name["cov:pytest_runtest_call"]["tid"] == 4
    assert by_name["cov:pytest_runtest_call"]["pid"] == process_names["gw1"]
    assert by_name["tests/test_alpha.py::test_one"]["tid"] == 5

    # Deterministic output
    out_path_2 = tmp_path / "artifacts" / "trace2.perfetto.json"
    export_perfetto(spans, clock, out_path_2)
    assert out_path.read_text(encoding="utf-8") == out_path_2.read_text(encoding="utf-8")


def test_export_perfetto_empty_and_pre_origin_spans(tmp_path: Path) -> None:
    clock = SessionClock(wall_origin_ns=5_000_000_000, mono_origin_ns=1_000_000_000)

    empty_path = tmp_path / "empty.perfetto.json"
    export_perfetto([], clock, empty_path)
    empty_data = json.loads(empty_path.read_text(encoding="utf-8"))
    assert any(e["ph"] == "M" and e["name"] == "thread_name" for e in empty_data["traceEvents"])

    pre_span = Span(
        span_id=1,
        parent_id=None,
        stratum="bootstrap",
        name="pre_configure",
        start_ns=900_000_000,
        end_ns=1_100_000_000,
        exclusive_ns=200_000_000,
    )
    shifted_path = tmp_path / "shifted.perfetto.json"
    export_perfetto([pre_span], clock, shifted_path)
    shifted_data = json.loads(shifted_path.read_text(encoding="utf-8"))
    x_events = [e for e in shifted_data["traceEvents"] if e["ph"] == "X"]
    assert x_events[0]["ts"] == 0.0
    assert x_events[0]["dur"] == 200_000.0


def test_export_speedscope_schema_and_nested_events(tmp_path: Path) -> None:
    clock = SessionClock(wall_origin_ns=1_700_000_000_000_000_000, mono_origin_ns=1_000_000_000)
    spans = _make_sample_spans()
    out_path = tmp_path / "nested" / "profile.speedscope.json"

    returned = export_speedscope(spans, clock, out_path)
    assert returned == out_path
    assert out_path.exists()

    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["$schema"] == "https://www.speedscope.app/file-format-schema.json"
    frames = data["shared"]["frames"]
    assert isinstance(frames, list)
    frame_names = [f["name"] for f in frames]
    assert len(frame_names) == len(set(frame_names))

    profiles = data["profiles"]
    assert [p["name"] for p in profiles] == ["master", "gw0", "gw1"]
    for profile in profiles:
        assert profile["type"] == "evented"
        assert profile["unit"] == "nanoseconds"
        assert profile["startValue"] <= profile["endValue"]
        events = profile["events"]
        assert events[0]["at"] >= profile["startValue"]
        assert events[-1]["at"] <= profile["endValue"]
        _validate_speedscope_events(events)


def test_export_speedscope_handles_crossing_and_zero_duration_spans(tmp_path: Path) -> None:
    clock = SessionClock(wall_origin_ns=10_000, mono_origin_ns=0)
    spans = [
        Span(
            span_id=1,
            parent_id=None,
            stratum="hook",
            name="outer_or_left",
            start_ns=100,
            end_ns=300,
            exclusive_ns=200,
        ),
        Span(
            span_id=2,
            parent_id=None,
            stratum="fixture",
            name="crossing_right",
            start_ns=150,
            end_ns=400,
            exclusive_ns=250,
        ),
        Span(
            span_id=3,
            parent_id=None,
            stratum="test",
            name="zero_len",
            start_ns=150,
            end_ns=150,
            exclusive_ns=0,
        ),
        Span(
            span_id=4,
            parent_id=None,
            stratum="bootstrap",
            name="same_start_longer",
            start_ns=100,
            end_ns=500,
            exclusive_ns=500,
        ),
    ]
    out_path = tmp_path / "crossing.speedscope.json"
    export_speedscope(spans, clock, out_path)

    data = json.loads(out_path.read_text(encoding="utf-8"))
    frames = {f["name"]: idx for idx, f in enumerate(data["shared"]["frames"])}
    profile = data["profiles"][0]
    totals = _validate_speedscope_events(profile["events"])

    assert totals[frames["outer_or_left"]] == 200
    assert totals[frames["crossing_right"]] == 250
    assert totals[frames["zero_len"]] == 0
    assert totals[frames["same_start_longer"]] == 400


def test_export_speedscope_empty_spans(tmp_path: Path) -> None:
    clock = SessionClock.now()
    out_path = tmp_path / "empty.speedscope.json"
    export_speedscope([], clock, out_path)
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["$schema"] == "https://www.speedscope.app/file-format-schema.json"
    assert data["shared"]["frames"] == []
    assert len(data["profiles"]) == 1
    assert data["profiles"][0]["events"] == []


def test_build_and_export_summary_report_and_compare_regressions(tmp_path: Path) -> None:
    spans = _make_sample_spans()
    imports = [
        ImportEvent(
            module_name="pandas",
            trigger_file="tests/test_alpha.py",
            start_ns=1_002_500_000,
            inclusive_ns=3_000_000,
            exclusive_ns=3_000_000,
        )
    ]
    fixtures = [
        FixtureStats(
            name="db_session",
            scope="function",
            location="tests/conftest.py:10",
            dependencies=(),
            setup_count=3,
            teardown_count=3,
            total_setup_exclusive_ns=2_000_000,
            total_setup_inclusive_ns=2_000_000,
            total_teardown_ns=500_000,
        )
    ]
    hooks = [
        HookStats(
            plugin_name="cov",
            hook_name="pytest_runtest_call",
            call_count=1,
            total_ns=1_000_000,
            max_ns=1_000_000,
        )
    ]
    recs = [
        Recommendation(
            code="STR001",
            title="Widen fixture 'db_session'",
            detail="Detail",
            est_savings_ms=1.5,
            metadata={"fixture": "db_session"},
        )
    ]

    baseline = build_summary_report(
        spans=spans,
        wall_time_ns=100_000_000,
        collected=10,
        executed=8,
        import_events=imports,
        fixture_stats=fixtures,
        hook_stats=hooks,
        recommendations=recs,
    )
    assert baseline["wall_time_ns"] == 100_000_000
    assert baseline["collected"] == 10
    assert baseline["executed"] == 8
    assert baseline["workers"] == ["master", "gw0", "gw1"]
    assert set(baseline["phases"]) >= {
        "bootstrap",
        "collection",
        "import",
        "fixture",
        "hook",
        "test",
    }
    assert baseline["imports"][0]["module"] == "pandas"
    assert baseline["fixtures"][0]["name"] == "db_session"
    assert baseline["hooks"][0]["plugin"] == "cov"
    assert baseline["recommendations"][0]["code"] == "STR001"
    assert "comparison" not in baseline

    current_fast = build_summary_report(spans=spans, wall_time_ns=110_000_000)
    diff_ok = compare_reports(current_fast, baseline, fail_regression_pct=15.0)
    assert diff_ok["regressed"] is True
    assert diff_ok["failed"] is False
    assert diff_ok["pct_change"] == 10.0

    current_slow = build_summary_report(spans=spans, wall_time_ns=125_000_000)
    diff_fail = compare_reports(current_slow, baseline, fail_regression_pct=15.0)
    assert diff_fail["regressed"] is True
    assert diff_fail["failed"] is True
    assert diff_fail["delta_ns"] == 25_000_000
    assert diff_fail["delta_ms"] == 25.0
    assert diff_fail["pct_change"] == 25.0

    current_improved = build_summary_report(spans=spans, wall_time_ns=80_000_000)
    diff_better = compare_reports(current_improved, baseline, fail_regression_pct=15.0)
    assert diff_better["regressed"] is False
    assert diff_better["failed"] is False
    assert diff_better["pct_change"] == -20.0

    report_with_cmp = build_summary_report(
        spans=spans,
        wall_time_ns=125_000_000,
        comparison=diff_fail,
    )
    out_path = tmp_path / "reports" / "summary.json"
    assert export_summary_report(report_with_cmp, out_path) == out_path
    loaded = json.loads(out_path.read_text(encoding="utf-8"))
    assert loaded["comparison"]["failed"] is True


def test_compare_reports_handles_zero_ms_baseline_safely() -> None:
    zero_baseline = build_summary_report(wall_time_ns=0)
    nonzero_current = build_summary_report(wall_time_ns=50_000_000)
    zero_current = build_summary_report(wall_time_ns=0)

    diff_nonzero = compare_reports(nonzero_current, zero_baseline, fail_regression_pct=15.0)
    assert diff_nonzero["delta_ns"] == 50_000_000
    assert diff_nonzero["delta_ms"] == 50.0
    assert diff_nonzero["pct_change"] is None
    assert diff_nonzero["regressed"] is True
    assert diff_nonzero["failed"] is False
    json.dumps(diff_nonzero, allow_nan=False)

    diff_both_zero = compare_reports(zero_current, zero_baseline, fail_regression_pct=15.0)
    assert diff_both_zero["delta_ns"] == 0
    assert diff_both_zero["pct_change"] == 0.0
    assert diff_both_zero["regressed"] is False
    assert diff_both_zero["failed"] is False


def test_build_summary_report_mapping_inputs_and_inferred_wall_time() -> None:
    spans = _make_sample_spans()
    fixture = FixtureStats(
        name="db_session",
        scope="session",
        location="tests/conftest.py:1",
        dependencies=("base_cfg",),
        setup_count=1,
        teardown_count=1,
        total_setup_exclusive_ns=1_000_000,
        total_setup_inclusive_ns=1_000_000,
        total_teardown_ns=200_000,
    )
    hook = HookStats(
        plugin_name="cov",
        hook_name="pytest_runtest_call",
        call_count=2,
        total_ns=1_000_000,
        max_ns=600_000,
    )

    report = build_summary_report(
        spans=spans,
        fixture_stats={("db_session", "tests/conftest.py:1"): fixture},
        hook_stats={("cov", "pytest_runtest_call"): hook},
    )
    assert report["wall_time_ns"] == 12_000_000
    assert report["fixtures"][0]["dependencies"] == ["base_cfg"]
    assert report["hooks"][0]["call_count"] == 2

    empty_baseline = build_summary_report()
    assert empty_baseline["wall_time_ns"] == 0
    assert empty_baseline["workers"] == ["master"]

    phase_diff = compare_reports(report, empty_baseline, fail_regression_pct=10.0)
    assert phase_diff["phases"]["fixture"]["pct_change"] is None
    assert phase_diff["phases"]["fixture"]["regressed"] is True
    assert phase_diff["phases"]["fixture"]["failed"] is False
