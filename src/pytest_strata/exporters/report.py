"""CI JSON summary report builder, exporter, and baseline comparison utilities."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from pytest_strata import __version__
from pytest_strata.advisor import NS_PER_MS, Recommendation
from pytest_strata.collector import Span
from pytest_strata.fixture_tracer import FixtureStats
from pytest_strata.hooks_profiler import HookStats
from pytest_strata.import_tracer import ImportEvent

_CANONICAL_STRATA: tuple[str, ...] = (
    "bootstrap",
    "collection",
    "import",
    "fixture",
    "hook",
    "test",
)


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


def _iter_fixture_stats(
    fixture_stats: Sequence[FixtureStats] | Mapping[Any, FixtureStats],
) -> list[FixtureStats]:
    if isinstance(fixture_stats, Mapping):
        return list(fixture_stats.values())
    return list(fixture_stats)


def _iter_hook_stats(
    hook_stats: Sequence[HookStats] | Mapping[Any, HookStats],
) -> list[HookStats]:
    if isinstance(hook_stats, Mapping):
        return list(hook_stats.values())
    return list(hook_stats)


def _ns_to_ms(value_ns: int) -> float:
    return round(value_ns / NS_PER_MS, 3)


def build_summary_report(
    spans: Sequence[Span] = (),
    wall_time_ns: int | None = None,
    collected: int = 0,
    executed: int = 0,
    workers: Sequence[str] | None = None,
    import_events: Sequence[ImportEvent] = (),
    fixture_stats: Sequence[FixtureStats] | Mapping[Any, FixtureStats] = (),
    hook_stats: Sequence[HookStats] | Mapping[Any, HookStats] = (),
    recommendations: Sequence[Recommendation] = (),
    comparison: dict[str, Any] | None = None,
    version: str = __version__,
) -> dict[str, Any]:
    """Build a structured JSON summary report from collected profiling artifacts."""
    if wall_time_ns is not None:
        resolved_wall_ns = max(0, int(wall_time_ns))
    elif spans:
        min_start = min(span.start_ns for span in spans)
        max_end = max(max(span.start_ns, span.end_ns) for span in spans)
        resolved_wall_ns = max(0, max_end - min_start)
    else:
        resolved_wall_ns = 0

    resolved_workers = (
        list(workers) if workers is not None else _ordered_workers(s.worker_id for s in spans)
    )

    by_stratum: dict[str, list[Span]] = {name: [] for name in _CANONICAL_STRATA}
    for span in spans:
        by_stratum.setdefault(span.stratum, []).append(span)

    phases: dict[str, dict[str, Any]] = {}
    for stratum, stratum_spans in by_stratum.items():
        duration_ns = sum(max(0, span.exclusive_ns) for span in stratum_spans)
        inclusive_ns = sum(max(0, span.duration_ns) for span in stratum_spans)
        pct_wall = (
            round((duration_ns / resolved_wall_ns) * 100.0, 2) if resolved_wall_ns > 0 else 0.0
        )
        phases[stratum] = {
            "duration_ns": duration_ns,
            "duration_ms": _ns_to_ms(duration_ns),
            "inclusive_ns": inclusive_ns,
            "inclusive_ms": _ns_to_ms(inclusive_ns),
            "span_count": len(stratum_spans),
            "pct_wall_time": pct_wall,
        }

    imports_summary = [
        {
            "module": event.module_name,
            "trigger_file": event.trigger_file,
            "inclusive_ns": event.inclusive_ns,
            "exclusive_ns": event.exclusive_ns,
            "inclusive_ms": _ns_to_ms(event.inclusive_ns),
            "exclusive_ms": _ns_to_ms(event.exclusive_ns),
        }
        for event in sorted(
            import_events,
            key=lambda ev: (-ev.inclusive_ns, ev.module_name, ev.trigger_file),
        )
    ]

    fixtures_list = _iter_fixture_stats(fixture_stats)
    fixtures_summary = [
        {
            "name": stat.name,
            "scope": stat.scope,
            "location": stat.location,
            "setup_count": stat.setup_count,
            "teardown_count": stat.teardown_count,
            "setup_exclusive_ns": stat.total_setup_exclusive_ns,
            "setup_inclusive_ns": stat.total_setup_inclusive_ns,
            "teardown_ns": stat.total_teardown_ns,
            "setup_ms": _ns_to_ms(stat.total_setup_exclusive_ns),
            "teardown_ms": _ns_to_ms(stat.total_teardown_ns),
            "dependencies": list(stat.dependencies),
        }
        for stat in sorted(
            fixtures_list,
            key=lambda st: (
                -(st.total_setup_exclusive_ns + st.total_teardown_ns),
                st.name,
                st.location,
            ),
        )
    ]

    hooks_list = _iter_hook_stats(hook_stats)
    hooks_summary = [
        {
            "plugin": stat.plugin_name,
            "hook": stat.hook_name,
            "call_count": stat.call_count,
            "total_ns": stat.total_ns,
            "total_ms": _ns_to_ms(stat.total_ns),
            "max_ns": stat.max_ns,
            "max_ms": _ns_to_ms(stat.max_ns),
        }
        for stat in sorted(
            hooks_list,
            key=lambda hk: (-hk.total_ns, hk.plugin_name, hk.hook_name),
        )
    ]

    report: dict[str, Any] = {
        "version": version,
        "wall_time_ns": resolved_wall_ns,
        "wall_time_ms": _ns_to_ms(resolved_wall_ns),
        "collected": int(collected),
        "executed": int(executed),
        "workers": resolved_workers,
        "phases": phases,
        "imports": imports_summary,
        "fixtures": fixtures_summary,
        "hooks": hooks_summary,
        "recommendations": [rec.to_dict() for rec in recommendations],
    }
    if comparison is not None:
        report["comparison"] = comparison
    return report


def export_summary_report(report: dict[str, Any], out_path: Path) -> Path:
    """Write a CI summary report dictionary to ``out_path`` as formatted JSON."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return out_path


def _compare_metric(
    current_ns: int,
    baseline_ns: int,
    fail_regression_pct: float | None,
) -> dict[str, Any]:
    delta_ns = current_ns - baseline_ns
    raw_pct: float | None
    if baseline_ns > 0:
        raw_pct = (delta_ns / baseline_ns) * 100.0
        pct_change: float | None = round(raw_pct, 2)
    elif current_ns == 0:
        raw_pct = 0.0
        pct_change = 0.0
    else:
        raw_pct = None
        pct_change = None

    regressed = delta_ns > 0
    failed = (
        fail_regression_pct is not None and raw_pct is not None and raw_pct > fail_regression_pct
    )
    return {
        "current_ns": current_ns,
        "baseline_ns": baseline_ns,
        "current_ms": _ns_to_ms(current_ns),
        "baseline_ms": _ns_to_ms(baseline_ns),
        "delta_ns": delta_ns,
        "delta_ms": _ns_to_ms(delta_ns),
        "pct_change": pct_change,
        "regressed": regressed,
        "failed": failed,
    }


def compare_reports(
    current: dict[str, Any],
    baseline: dict[str, Any],
    fail_regression_pct: float | None = None,
) -> dict[str, Any]:
    """Compare ``current`` against ``baseline``, handling 0 ms baselines safely."""
    current_wall_ns = max(0, int(current.get("wall_time_ns", 0)))
    baseline_wall_ns = max(0, int(baseline.get("wall_time_ns", 0)))
    overall = _compare_metric(current_wall_ns, baseline_wall_ns, fail_regression_pct)

    current_phases_raw = current.get("phases")
    baseline_phases_raw = baseline.get("phases")
    current_phases = current_phases_raw if isinstance(current_phases_raw, Mapping) else {}
    baseline_phases = baseline_phases_raw if isinstance(baseline_phases_raw, Mapping) else {}

    phase_names = sorted(set(current_phases) | set(baseline_phases))
    phase_diffs: dict[str, dict[str, Any]] = {}
    for phase_name in phase_names:
        cur_phase = current_phases.get(phase_name)
        base_phase = baseline_phases.get(phase_name)
        cur_ns = max(
            0,
            int(cur_phase.get("duration_ns", 0)) if isinstance(cur_phase, Mapping) else 0,
        )
        base_ns = max(
            0,
            int(base_phase.get("duration_ns", 0)) if isinstance(base_phase, Mapping) else 0,
        )
        phase_diffs[phase_name] = _compare_metric(cur_ns, base_ns, fail_regression_pct)

    return {
        **overall,
        "threshold_pct": fail_regression_pct,
        "phases": phase_diffs,
    }
