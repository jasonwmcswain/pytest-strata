from __future__ import annotations

import pytest

from pytest_strata.advisor import (
    ModuleCollectionStats,
    Recommendation,
    generate_recommendations,
    recommend_deselection_waste,
    recommend_heavy_imports,
    recommend_hook_tax,
    recommend_scope_widening,
    recommend_teardown_asymmetry,
)
from pytest_strata.collector import Span
from pytest_strata.fixture_tracer import FixtureStats
from pytest_strata.hooks_profiler import HookStats
from pytest_strata.import_tracer import ImportEvent

MS = 1_000_000


def test_str001_safe_candidate_ignores_request_and_session_deps() -> None:
    stats = [
        FixtureStats(
            name="db_schema",
            scope="session",
            location="tests/conftest.py:5",
            dependencies=(),
            setup_count=1,
            total_setup_exclusive_ns=500 * MS,
        ),
        FixtureStats(
            name="db_session",
            scope="function",
            location="tests/conftest.py:15",
            dependencies=("request", "db_schema"),
            setup_count=10,
            teardown_count=10,
            total_setup_exclusive_ns=400 * MS,
            total_setup_inclusive_ns=900 * MS,
            total_teardown_ns=100 * MS,
            seen_modules={"tests/test_a.py"},
        ),
    ]

    recs = recommend_scope_widening(
        stats,
        scope_by_name={"db_schema": "session", "db_session": "function"},
    )

    assert len(recs) == 1
    rec = recs[0]
    assert isinstance(rec, Recommendation)
    assert rec.code == "STR001"
    assert rec.metadata["fixture"] == "db_session"
    assert rec.metadata["current_scope"] == "function"
    assert rec.metadata["suggested_scope"] == "module"
    assert rec.metadata["classification"] == "safe_candidate"
    assert rec.metadata["blockers"] == []
    # (10 - 1) / 10 * (400 + 100) ms = 450.0 ms
    assert rec.est_savings_ms == pytest.approx(450.0)


def test_str001_blocked_by_function_scoped_dependency_and_transitive_dag() -> None:
    stats = {
        ("helper_fn", "tests/conftest.py:5"): FixtureStats(
            name="helper_fn",
            scope="function",
            location="tests/conftest.py:5",
            dependencies=(),
            setup_count=5,
            total_setup_exclusive_ns=20 * MS,
        ),
        ("mid_fixture", "tests/conftest.py:10"): FixtureStats(
            name="mid_fixture",
            scope="function",
            location="tests/conftest.py:10",
            dependencies=("helper_fn",),
            setup_count=5,
            total_setup_exclusive_ns=50 * MS,
        ),
        ("api_client", "tests/conftest.py:20"): FixtureStats(
            name="api_client",
            scope="function",
            location="tests/conftest.py:20",
            dependencies=("request", "mid_fixture"),
            setup_count=5,
            total_setup_exclusive_ns=500 * MS,
            seen_modules={"tests/test_a.py", "tests/test_b.py"},
        ),
    }

    recs = recommend_scope_widening(
        stats,
        scope_by_name={
            "helper_fn": "function",
            "mid_fixture": "function",
            "api_client": "function",
        },
    )

    assert len(recs) == 1
    rec = recs[0]
    assert rec.code == "STR001"
    assert rec.metadata["fixture"] == "api_client"
    assert rec.metadata["suggested_scope"] == "session"
    assert rec.metadata["classification"] == "needs_refactor"
    assert "mid_fixture" in rec.metadata["blockers"]
    assert "helper_fn" in rec.metadata["blockers"]
    assert "request" not in rec.metadata["blockers"]
    # (5 - 1) / 5 * 500 ms = 400.0 ms
    assert rec.est_savings_ms == pytest.approx(400.0)


def test_str001_skips_low_setup_count_or_low_savings_or_already_wide_scope() -> None:
    stats = [
        FixtureStats(
            name="too_few_setups",
            scope="function",
            location="tests/conftest.py:1",
            dependencies=(),
            setup_count=2,
            total_setup_exclusive_ns=1000 * MS,
        ),
        FixtureStats(
            name="cheap_fixture",
            scope="function",
            location="tests/conftest.py:2",
            dependencies=(),
            setup_count=10,
            total_setup_exclusive_ns=100 * MS,
        ),
        FixtureStats(
            name="module_fixture",
            scope="module",
            location="tests/conftest.py:3",
            dependencies=(),
            setup_count=10,
            total_setup_exclusive_ns=2000 * MS,
            seen_modules={f"tests/test_{i}.py" for i in range(10)},
        ),
    ]

    recs = recommend_scope_widening(stats)
    assert recs == []


def test_str002_heavy_imports_and_deselected_waste() -> None:
    events = [
        ImportEvent(
            module_name="pandas",
            trigger_file="tests/test_analytics.py",
            start_ns=0,
            inclusive_ns=180 * MS,
            exclusive_ns=70 * MS,
        ),
        ImportEvent(
            module_name="helper_wrapper",
            trigger_file="tests/test_api.py",
            start_ns=10,
            inclusive_ns=95 * MS,
            exclusive_ns=5 * MS,
        ),
        ImportEvent(
            module_name="json",
            trigger_file="tests/test_api.py",
            start_ns=20,
            inclusive_ns=10 * MS,
            exclusive_ns=10 * MS,
        ),
    ]

    recs = recommend_heavy_imports(
        events,
        import_threshold_ms=50.0,
        deselected_files={"tests/test_analytics.py"},
    )

    assert len(recs) == 2
    by_mod = {r.metadata["module"]: r for r in recs}

    pandas_rec = by_mod["pandas"]
    assert pandas_rec.code == "STR002"
    assert pandas_rec.est_savings_ms == pytest.approx(180.0)
    assert pandas_rec.metadata["trigger_file"] == "tests/test_analytics.py"
    assert pandas_rec.metadata["deselected"] is True
    assert "deselected" in pandas_rec.detail.lower()

    wrapper_rec = by_mod["helper_wrapper"]
    assert wrapper_rec.code == "STR002"
    assert wrapper_rec.est_savings_ms == pytest.approx(95.0)
    assert wrapper_rec.metadata["deselected"] is False


def test_str003_plugin_hook_tax_by_percentage_or_absolute_time() -> None:
    hook_stats = [
        # 12% of 2000ms wall time -> triggers > 5% rule
        HookStats(
            plugin_name="cov_plugin",
            hook_name="pytest_runtest_call",
            call_count=50,
            total_ns=200 * MS,
            max_ns=15 * MS,
        ),
        HookStats(
            plugin_name="cov_plugin",
            hook_name="pytest_sessionfinish",
            call_count=1,
            total_ns=40 * MS,
            max_ns=40 * MS,
        ),
        # 3% of 2000ms wall time, 60ms -> does not trigger
        HookStats(
            plugin_name="fast_plugin",
            hook_name="pytest_runtest_setup",
            call_count=50,
            total_ns=60 * MS,
            max_ns=2 * MS,
        ),
    ]

    recs = recommend_hook_tax(hook_stats, wall_time_ns=2000 * MS)
    assert len(recs) == 1
    rec = recs[0]
    assert rec.code == "STR003"
    assert rec.metadata["plugin"] == "cov_plugin"
    assert rec.metadata["total_ms"] == pytest.approx(240.0)
    assert rec.metadata["pct_wall_time"] == pytest.approx(12.0)
    assert rec.metadata["hottest_hooks"][0]["hook"] == "pytest_runtest_call"
    assert "-p no:cov_plugin" in rec.detail

    # Absolute threshold (> 1.0 s) triggers even when percentage <= 5%
    large_wall_ns = 100_000 * MS  # 100 s
    slow_abs = [
        HookStats(
            plugin_name="heavy_reporter",
            hook_name="pytest_runtest_logreport",
            call_count=100,
            total_ns=1500 * MS,
            max_ns=50 * MS,
        )
    ]
    abs_recs = recommend_hook_tax(slow_abs, wall_time_ns=large_wall_ns)
    assert len(abs_recs) == 1
    assert abs_recs[0].metadata["plugin"] == "heavy_reporter"
    assert abs_recs[0].est_savings_ms == pytest.approx(1500.0)


def test_str003_handles_zero_wall_time_without_division_error() -> None:
    hook_stats = [
        HookStats(
            plugin_name="slow_plugin",
            hook_name="pytest_configure",
            call_count=1,
            total_ns=1200 * MS,
            max_ns=1200 * MS,
        )
    ]
    recs = recommend_hook_tax(hook_stats, wall_time_ns=0)
    assert len(recs) == 1
    assert recs[0].metadata["pct_wall_time"] == 0.0


def test_str004_slow_generate_tests_and_costly_deselected_module() -> None:
    hook_stats = [
        HookStats(
            plugin_name="param_plugin",
            hook_name="pytest_generate_tests",
            call_count=12,
            total_ns=350 * MS,
            max_ns=60 * MS,
        )
    ]
    module_stats = [
        ModuleCollectionStats(
            module_path="tests/test_heavy_deselected.py",
            collection_ns=45 * MS,
            import_ns=120 * MS,
            collected_count=20,
            executed_count=0,
        ),
        ModuleCollectionStats(
            module_path="tests/test_executed.py",
            collection_ns=80 * MS,
            import_ns=80 * MS,
            collected_count=10,
            executed_count=10,
        ),
        ModuleCollectionStats(
            module_path="tests/test_cheap_deselected.py",
            collection_ns=20 * MS,
            import_ns=30 * MS,
            collected_count=5,
            executed_count=0,
        ),
    ]

    recs = recommend_deselection_waste(
        module_stats=module_stats,
        hook_stats=hook_stats,
    )

    assert len(recs) == 2
    assert all(r.code == "STR004" for r in recs)
    kinds = {r.metadata["kind"]: r for r in recs}
    assert "slow_generate_tests" in kinds
    assert kinds["slow_generate_tests"].est_savings_ms == pytest.approx(350.0)
    assert "deselected_module" in kinds
    assert kinds["deselected_module"].metadata["module_path"] == "tests/test_heavy_deselected.py"
    assert kinds["deselected_module"].est_savings_ms == pytest.approx(165.0)


def test_str004_detects_slow_generate_tests_from_collection_spans_when_no_hooks() -> None:
    spans = [
        Span(
            span_id=1,
            parent_id=None,
            stratum="collection",
            name="pytest_generate_tests:tests/test_matrix.py",
            start_ns=0,
            end_ns=260 * MS,
            exclusive_ns=260 * MS,
        )
    ]

    recs = recommend_deselection_waste(spans=spans)
    assert len(recs) == 1
    assert recs[0].code == "STR004"
    assert recs[0].est_savings_ms == pytest.approx(260.0)


def test_str005_teardown_asymmetry_requires_ratio_and_min_ms() -> None:
    stats = [
        # Teardown is 75% (750 / 1000) and > 500 ms -> triggers
        FixtureStats(
            name="slow_cleanup",
            scope="function",
            location="tests/conftest.py:30",
            dependencies=(),
            setup_count=5,
            teardown_count=5,
            total_setup_exclusive_ns=250 * MS,
            total_teardown_ns=750 * MS,
        ),
        # Teardown is 80% (400 / 500) but <= 500 ms -> ignored
        FixtureStats(
            name="small_cleanup",
            scope="function",
            location="tests/conftest.py:40",
            dependencies=(),
            setup_count=5,
            teardown_count=5,
            total_setup_exclusive_ns=100 * MS,
            total_teardown_ns=400 * MS,
        ),
        # Teardown is 600 ms but only 50% (600 / 1200) -> ignored
        FixtureStats(
            name="balanced_cleanup",
            scope="function",
            location="tests/conftest.py:50",
            dependencies=(),
            setup_count=5,
            teardown_count=5,
            total_setup_exclusive_ns=600 * MS,
            total_teardown_ns=600 * MS,
        ),
    ]

    recs = recommend_teardown_asymmetry(stats)
    assert len(recs) == 1
    rec = recs[0]
    assert rec.code == "STR005"
    assert rec.metadata["fixture"] == "slow_cleanup"
    assert rec.metadata["teardown_ms"] == pytest.approx(750.0)
    assert rec.metadata["teardown_pct"] == pytest.approx(75.0)
    assert rec.est_savings_ms == pytest.approx(750.0)


def test_generate_recommendations_sorts_desc_and_truncates_top_n() -> None:
    fixture_stats = [
        FixtureStats(
            name="heavy_fn",
            scope="function",
            location="tests/conftest.py:1",
            dependencies=(),
            setup_count=10,
            teardown_count=10,
            total_setup_exclusive_ns=200 * MS,
            total_teardown_ns=700 * MS,
        ),
    ]
    hook_stats = [
        HookStats(
            plugin_name="slow_plugin",
            hook_name="pytest_runtest_call",
            call_count=20,
            total_ns=1200 * MS,
            max_ns=100 * MS,
        )
    ]
    import_events = [
        ImportEvent(
            module_name="numpy",
            trigger_file="tests/test_unused.py",
            start_ns=0,
            inclusive_ns=150 * MS,
            exclusive_ns=150 * MS,
        )
    ]

    all_recs = generate_recommendations(
        fixture_stats=fixture_stats,
        hook_stats=hook_stats,
        import_events=import_events,
        wall_time_ns=5000 * MS,
        deselected_files={"tests/test_unused.py"},
        top_n=None,
    )

    # Should include STR003 (1200ms), STR001 (810ms), STR005 (700ms), STR002 (150ms), STR004 (150ms)
    assert [r.code for r in all_recs] == ["STR003", "STR001", "STR005", "STR002", "STR004"]
    assert all_recs == sorted(all_recs, key=lambda r: -r.est_savings_ms)

    top_2 = generate_recommendations(
        fixture_stats=fixture_stats,
        hook_stats=hook_stats,
        import_events=import_events,
        wall_time_ns=5000 * MS,
        deselected_files={"tests/test_unused.py"},
        top_n=2,
    )
    assert [r.code for r in top_2] == ["STR003", "STR001"]

    top_0 = generate_recommendations(
        fixture_stats=fixture_stats,
        hook_stats=hook_stats,
        import_events=import_events,
        wall_time_ns=5000 * MS,
        top_n=0,
    )
    assert top_0 == []


def test_str001_builtin_blocker_and_module_safe_fallback() -> None:
    stats = [
        # Depends on builtin 'tmp_path' without explicit scope_by_name
        FixtureStats(
            name="temp_workspace",
            scope="class",
            location="tests/conftest.py:60",
            dependencies=("tmp_path",),
            setup_count=4,
            total_setup_exclusive_ns=400 * MS,
            seen_modules={"tests/test_ws.py"},
            seen_classes={"TestA", "TestB", "TestC", "TestD"},
        ),
        # Module dependency blocks 'session', so module scope is chosen as safe_candidate
        FixtureStats(
            name="mod_dep",
            scope="module",
            location="tests/conftest.py:70",
            dependencies=(),
            setup_count=2,
            total_setup_exclusive_ns=50 * MS,
        ),
        FixtureStats(
            name="service_client",
            scope="function",
            location="tests/conftest.py:80",
            dependencies=("mod_dep",),
            setup_count=10,
            total_setup_exclusive_ns=500 * MS,
            seen_modules={"tests/test_a.py", "tests/test_b.py"},
        ),
    ]

    recs = recommend_scope_widening(stats)
    by_fixture = {r.metadata["fixture"]: r for r in recs}

    temp_rec = by_fixture["temp_workspace"]
    assert temp_rec.metadata["classification"] == "needs_refactor"
    assert temp_rec.metadata["blockers"] == ["tmp_path"]
    assert temp_rec.metadata["blocker_scopes"]["tmp_path"] == "function"

    svc_rec = by_fixture["service_client"]
    assert svc_rec.metadata["classification"] == "safe_candidate"
    assert svc_rec.metadata["suggested_scope"] == "module"
    assert svc_rec.est_savings_ms == pytest.approx(400.0)


def test_str001_handles_dependency_cycle_and_recommendation_to_dict() -> None:
    stats = [
        FixtureStats(
            name="cyc_a",
            scope="function",
            location="tests/conftest.py:90",
            dependencies=("cyc_b",),
            setup_count=4,
            total_setup_exclusive_ns=400 * MS,
        ),
        FixtureStats(
            name="cyc_b",
            scope="function",
            location="tests/conftest.py:95",
            dependencies=("cyc_a",),
            setup_count=4,
            total_setup_exclusive_ns=20 * MS,
        ),
    ]

    recs = recommend_scope_widening(stats)
    assert len(recs) == 1
    payload = recs[0].to_dict()
    assert payload["code"] == "STR001"
    assert payload["metadata"]["fixture"] == "cyc_a"
    assert payload["metadata"]["blockers"] == ["cyc_b"]
