"""Pytest plugin entry point and lifecycle hooks for pytest-strata."""

from __future__ import annotations

import json
import time
from collections.abc import Generator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest

from pytest_strata.advisor import (
    ModuleCollectionStats,
    Recommendation,
    generate_recommendations,
)
from pytest_strata.collector import SessionClock, Span, SpanCollector
from pytest_strata.exporters import (
    build_summary_report,
    compare_reports,
    export_perfetto,
    export_speedscope,
    export_summary_report,
)
from pytest_strata.fixture_tracer import FixtureGraphTracker, FixtureStats
from pytest_strata.hooks_profiler import HookProfiler, HookStats
from pytest_strata.import_tracer import ImportEvent, ImportTracer
from pytest_strata.xdist_merge import merge_worker_payloads, serialize_worker_payload

_VALID_FORMATS: frozenset[str] = frozenset({"perfetto", "speedscope", "json"})


@dataclass(slots=True)
class BootstrapContext:
    """Pre-pytest bootstrap state captured by ``pytest_strata.cli.main``."""

    clock: SessionClock
    start_ns: int
    import_tracer: ImportTracer


_BOOTSTRAP_CONTEXT: BootstrapContext | None = None


def set_bootstrap_context(ctx: BootstrapContext | None) -> None:
    """Register or clear the Phase 1 bootstrap context from ``cli.main``."""
    global _BOOTSTRAP_CONTEXT
    _BOOTSTRAP_CONTEXT = ctx


def get_bootstrap_context() -> BootstrapContext | None:
    """Return the active Phase 1 bootstrap context, if launched via ``cli.main``."""
    return _BOOTSTRAP_CONTEXT


@dataclass
class StrataSession:
    """Per-session profiling state attached to ``config._strata_session``."""

    config: pytest.Config
    clock: SessionClock
    collector: SpanCollector
    import_tracer: ImportTracer
    fixture_tracker: FixtureGraphTracker
    hook_profiler: HookProfiler | None
    out_dir: Path
    formats: tuple[str, ...]
    import_threshold_ms: float
    advisor_top: int
    compare_path: Path | None
    fail_regression_pct: float | None
    is_worker: bool
    worker_id: str
    owns_import_tracer: bool
    module_stats: dict[str, ModuleCollectionStats] = field(default_factory=dict)
    deselected_files: set[str] = field(default_factory=set)
    collected_count: int = 0
    executed_count: int = 0
    worker_payloads: list[dict[str, Any]] = field(default_factory=list)
    recommendations: list[Recommendation] = field(default_factory=list)
    summary_report: dict[str, Any] | None = None
    comparison: dict[str, Any] | None = None
    compare_error: str | None = None
    written_files: list[Path] = field(default_factory=list)
    wall_time_ns: int = 0
    _orig_fixturedef_finish: Any = None

    def get_module_stat(self, module_path: str) -> ModuleCollectionStats:
        """Return or create ``ModuleCollectionStats`` for ``module_path``."""
        stat = self.module_stats.get(module_path)
        if stat is None:
            stat = ModuleCollectionStats(module_path=module_path)
            self.module_stats[module_path] = stat
        return stat


def _get_session(config: pytest.Config) -> StrataSession | None:
    return getattr(config, "_strata_session", None)


def _parse_formats(raw_cli: str | None, raw_ini: Any) -> tuple[str, ...]:
    if raw_cli is not None:
        candidates = [part.strip().lower() for part in raw_cli.split(",") if part.strip()]
    elif isinstance(raw_ini, (list, tuple)):
        candidates = [str(part).strip().lower() for part in raw_ini if str(part).strip()]
    else:
        candidates = ["perfetto", "speedscope", "json"]
    resolved = tuple(dict.fromkeys(fmt for fmt in candidates if fmt in _VALID_FORMATS))
    return resolved or ("perfetto", "speedscope", "json")


def _safe_float(raw: Any, default: float) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _safe_int(raw: Any, default: int) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _fixture_location(fixturedef: Any) -> str:
    func = getattr(fixturedef, "func", None)
    code = getattr(func, "__code__", None)
    if code is not None:
        return f"{code.co_filename}:{code.co_firstlineno}"
    baseid = getattr(fixturedef, "baseid", "")
    return str(baseid) if baseid else "<unknown>"


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register pytest-strata CLI flags and INI configuration options."""
    group = parser.getgroup("strata", "pytest-strata lifecycle profiling")
    group.addoption(
        "--strata",
        action="store_true",
        default=False,
        help="Enable pytest-strata lifecycle profiling",
    )
    group.addoption(
        "--strata-format",
        action="store",
        default=None,
        help="Comma-separated output formats (perfetto,speedscope,json)",
    )
    group.addoption(
        "--strata-out",
        action="store",
        default=None,
        help="Output directory for trace and report artifacts",
    )
    group.addoption(
        "--strata-compare",
        action="store",
        default=None,
        help="Path to baseline strata.summary.json for regression comparison",
    )
    group.addoption(
        "--strata-fail-regression",
        action="store",
        default=None,
        help="Fail run if wall time regresses by more than this percentage (e.g. 15 or 15%)",
    )
    group.addoption(
        "--strata-no-hooks",
        action="store_true",
        default=False,
        help="Disable per-plugin pluggy hook profiling",
    )

    parser.addini(
        "strata_enabled",
        "Enable pytest-strata by default",
        type="bool",
        default=False,
    )
    parser.addini(
        "strata_out_dir",
        "Default output directory for strata artifacts",
        type="string",
        default=".pytest_strata",
    )
    parser.addini(
        "strata_formats",
        "Default output formats",
        type="linelist",
        default=["perfetto", "speedscope", "json"],
    )
    parser.addini(
        "strata_min_span_ms",
        "Minimum span duration in milliseconds",
        type="string",
        default="0.5",
    )
    parser.addini(
        "strata_import_threshold_ms",
        "Import duration threshold in milliseconds for STR002",
        type="string",
        default="50.0",
    )
    parser.addini(
        "strata_hook_profiling",
        "Enable per-plugin hook profiling",
        type="bool",
        default=True,
    )
    parser.addini(
        "strata_advisor_top",
        "Maximum number of optimization recommendations to show",
        type="string",
        default="8",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Initialize StrataSession when enabled via CLI, INI, or ``pytest-strata``."""
    configure_start_ns = time.perf_counter_ns()
    bootstrap_ctx = get_bootstrap_context()
    enabled = bool(
        config.getoption("strata") or config.getini("strata_enabled") or bootstrap_ctx is not None
    )
    if not enabled:
        return

    workerinput = getattr(config, "workerinput", None)
    is_worker = workerinput is not None
    worker_id = (
        str(workerinput.get("workerid", "gw0")) if isinstance(workerinput, Mapping) else "master"
    )

    min_span_ms = _safe_float(config.getini("strata_min_span_ms"), 0.5)
    min_span_ns = max(0, int(min_span_ms * 1_000_000))
    import_threshold_ms = _safe_float(config.getini("strata_import_threshold_ms"), 50.0)
    advisor_top = _safe_int(config.getini("strata_advisor_top"), 8)

    cli_out = config.getoption("strata_out")
    out_dir = Path(
        str(cli_out)
        if cli_out is not None
        else str(config.getini("strata_out_dir") or ".pytest_strata")
    )
    formats = _parse_formats(config.getoption("strata_format"), config.getini("strata_formats"))
    cli_compare = config.getoption("strata_compare")
    compare_path = Path(str(cli_compare)) if cli_compare is not None else None
    fail_regression_raw = config.getoption("strata_fail_regression")
    fail_regression_pct: float | None = None
    if fail_regression_raw is not None:
        cleaned = str(fail_regression_raw).strip().rstrip("%").strip()
        try:
            fail_regression_pct = float(cleaned)
        except ValueError as exc:
            raise pytest.UsageError(
                f"Invalid --strata-fail-regression value: {fail_regression_raw!r}"
            ) from exc

    hook_profiling = bool(config.getini("strata_hook_profiling")) and not bool(
        config.getoption("strata_no_hooks")
    )

    if bootstrap_ctx is not None and not is_worker:
        clock = bootstrap_ctx.clock
        import_tracer = bootstrap_ctx.import_tracer
        owns_import_tracer = False
    else:
        clock = SessionClock.now()
        import_tracer = ImportTracer(min_duration_ns=max(min_span_ns, 500_000))
        import_tracer.set_trigger("bootstrap")
        import_tracer.install()
        owns_import_tracer = True

    collector = SpanCollector(clock=clock, worker_id=worker_id, min_span_ns=min_span_ns)

    def _on_import_complete(
        module_name: str,
        trigger_file: str,
        start_ns: int,
        inclusive_ns: int,
        exclusive_ns: int,
    ) -> None:
        collector.record(
            stratum="import",
            name=f"import {module_name}",
            start_ns=start_ns,
            end_ns=start_ns + inclusive_ns,
            exclusive_ns=exclusive_ns,
            metadata={"module": module_name, "trigger_file": trigger_file},
        )

    if bootstrap_ctx is not None and not is_worker:
        for ev in list(import_tracer.events):
            _on_import_complete(
                ev.module_name,
                ev.trigger_file,
                ev.start_ns,
                ev.inclusive_ns,
                ev.exclusive_ns,
            )
        collector.record(
            stratum="bootstrap",
            name="Pre-configure bootstrap",
            start_ns=bootstrap_ctx.start_ns,
            end_ns=configure_start_ns,
            force=True,
            metadata={"synthetic": False, "source": "cli"},
        )
    else:
        collector.record(
            stratum="bootstrap",
            name="Pre-configure bootstrap",
            start_ns=clock.mono_origin_ns,
            end_ns=configure_start_ns,
            force=True,
            metadata={"synthetic": True, "source": "plugin"},
        )

    import_tracer.on_import_complete = _on_import_complete

    def _on_teardown_complete(stat: FixtureStats, start_ns: int, end_ns: int) -> None:
        collector.record(
            stratum="fixture",
            name=f"teardown {stat.name} ({stat.scope})",
            start_ns=start_ns,
            end_ns=end_ns,
            metadata={"fixture": stat.name, "scope": stat.scope, "location": stat.location},
        )

    fixture_tracker = FixtureGraphTracker(on_teardown_complete=_on_teardown_complete)

    hook_profiler: HookProfiler | None = None
    if hook_profiling:

        def _on_hook_span(plugin_name: str, hook_name: str, start_ns: int, end_ns: int) -> None:
            collector.record(
                stratum="hook",
                name=f"{plugin_name}:{hook_name}",
                start_ns=start_ns,
                end_ns=end_ns,
                metadata={"plugin": plugin_name, "hook": hook_name},
            )

        hook_profiler = HookProfiler(on_hook_span=_on_hook_span)

    state = StrataSession(
        config=config,
        clock=clock,
        collector=collector,
        import_tracer=import_tracer,
        fixture_tracker=fixture_tracker,
        hook_profiler=hook_profiler,
        out_dir=out_dir,
        formats=formats,
        import_threshold_ms=import_threshold_ms,
        advisor_top=advisor_top,
        compare_path=compare_path,
        fail_regression_pct=fail_regression_pct,
        is_worker=is_worker,
        worker_id=worker_id,
        owns_import_tracer=owns_import_tracer,
    )
    cast(Any, config)._strata_session = state
    cast(Any, config.pluginmanager)._strata_session = state
    _install_fixturedef_finish_hook(state)

    if hook_profiler is not None:
        for name, plugin in config.pluginmanager.list_name_plugin():
            if name:
                hook_profiler.wrap_plugin(plugin, name, config.pluginmanager)

    collector.record(
        stratum="bootstrap",
        name="pytest_configure",
        start_ns=configure_start_ns,
        end_ns=time.perf_counter_ns(),
        force=True,
    )


def pytest_plugin_registered(plugin: Any, manager: Any) -> None:
    """Wrap newly registered plugins when hook profiling is active."""
    state: StrataSession | None = getattr(manager, "_strata_session", None)
    if state is None or state.hook_profiler is None:
        return
    plugin_name = manager.get_name(plugin)
    if plugin_name:
        state.hook_profiler.wrap_plugin(plugin, plugin_name, manager)


def pytest_sessionstart(session: pytest.Session) -> None:
    """Record session start span."""
    state = _get_session(session.config)
    if state is None:
        return
    now = time.perf_counter_ns()
    state.collector.record(
        stratum="bootstrap",
        name="pytest_sessionstart",
        start_ns=now,
        end_ns=now,
        force=True,
    )


def pytest_collect_file(file_path: Path, parent: pytest.Collector) -> None:
    """Attribute imports triggered during file collection to ``file_path``."""
    state = _get_session(parent.config)
    if state is not None:
        state.import_tracer.set_trigger(str(file_path))


@pytest.hookimpl(wrapper=True)
def pytest_pycollect_makemodule(
    module_path: Path, parent: pytest.Collector
) -> Generator[None, Any, Any]:
    """Time module collection and attribute imports to ``module_path``."""
    state = _get_session(parent.config)
    if state is None:
        return (yield)

    path_str = str(module_path)
    state.import_tracer.set_trigger(path_str)
    start_ns = time.perf_counter_ns()
    try:
        return (yield)
    finally:
        end_ns = time.perf_counter_ns()
        elapsed_ns = max(0, end_ns - start_ns)
        state.collector.record(
            stratum="collection",
            name=f"collect {module_path.name}",
            start_ns=start_ns,
            end_ns=end_ns,
            metadata={"module_path": path_str},
        )
        mod_stat = state.get_module_stat(path_str)
        mod_stat.collection_ns += elapsed_ns


@pytest.hookimpl(wrapper=True)
def pytest_generate_tests(metafunc: pytest.Metafunc) -> Generator[None, Any, Any]:
    """Time test parametrization generation."""
    state = _get_session(metafunc.config)
    if state is None:
        return (yield)

    start_ns = time.perf_counter_ns()
    try:
        return (yield)
    finally:
        end_ns = time.perf_counter_ns()
        elapsed_ns = max(0, end_ns - start_ns)
        func_name = getattr(metafunc.function, "__name__", "<test>")
        state.collector.record(
            stratum="collection",
            name=f"generate_tests {func_name}",
            start_ns=start_ns,
            end_ns=end_ns,
            metadata={"function": func_name},
        )
        mod_path = str(metafunc.definition.path)
        mod_stat = state.get_module_stat(mod_path)
        mod_stat.generate_tests_ns += elapsed_ns


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(
    session: pytest.Session, config: pytest.Config, items: list[pytest.Item]
) -> Generator[None, Any, Any]:
    """Record collection totals and deselected modules."""
    state = _get_session(config)
    if state is None:
        return (yield)

    before_paths = {str(item.path) for item in items}
    before_counts: dict[str, int] = {}
    for item in items:
        p = str(item.path)
        before_counts[p] = before_counts.get(p, 0) + 1
    state.collected_count = len(items)

    start_ns = time.perf_counter_ns()
    try:
        return (yield)
    finally:
        end_ns = time.perf_counter_ns()
        state.collector.record(
            stratum="collection",
            name="pytest_collection_modifyitems",
            start_ns=start_ns,
            end_ns=end_ns,
            metadata={"before_count": len(before_paths), "after_count": len(items)},
        )
        after_paths = {str(item.path) for item in items}
        state.deselected_files.update(before_paths - after_paths)
        for mod_path, count in before_counts.items():
            mod_stat = state.get_module_stat(mod_path)
            mod_stat.collected_count = max(mod_stat.collected_count, count)


def _install_fixturedef_finish_hook(state: StrataSession) -> None:
    try:
        from _pytest.fixtures import FixtureDef  # type: ignore[import-not-found]
    except ImportError:
        return
    if getattr(FixtureDef.finish, "_strata_class_wrapped", False):
        return
    orig_finish = FixtureDef.finish
    state._orig_fixturedef_finish = orig_finish

    def timed_class_finish(self: Any, request: Any) -> Any:
        stat = getattr(self, "_strata_stat", None)
        if stat is None:
            return orig_finish(self, request)
        start_ns = time.perf_counter_ns()
        try:
            return orig_finish(self, request)
        finally:
            end_ns = time.perf_counter_ns()
            elapsed_ns = max(0, end_ns - start_ns)
            stat.teardown_count += 1
            stat.total_teardown_ns += elapsed_ns
            state.collector.record(
                stratum="fixture",
                name=f"teardown {stat.name} ({stat.scope})",
                start_ns=start_ns,
                end_ns=end_ns,
                metadata={
                    "fixture": stat.name,
                    "scope": stat.scope,
                    "location": stat.location,
                },
            )

    cast(Any, timed_class_finish)._strata_class_wrapped = True
    FixtureDef.finish = timed_class_finish  # type: ignore[method-assign]


def _uninstall_fixturedef_finish_hook(state: StrataSession) -> None:
    if state._orig_fixturedef_finish is None:
        return
    try:
        from _pytest.fixtures import FixtureDef  # type: ignore[import-not-found]
    except ImportError:
        return
    FixtureDef.finish = state._orig_fixturedef_finish  # type: ignore[method-assign]
    state._orig_fixturedef_finish = None


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef: Any, request: Any) -> Generator[None, Any, Any]:
    """Time nested fixture setup and attach stat for teardown attribution."""
    state = _get_session(request.config)
    if state is None:
        return (yield)

    name = str(getattr(fixturedef, "argname", "<fixture>"))
    scope = str(getattr(fixturedef, "scope", "function"))
    location = _fixture_location(fixturedef)
    argnames = tuple(str(arg) for arg in getattr(fixturedef, "argnames", ()))
    stat = state.fixture_tracker.record_fixture_meta(name, scope, location, argnames)
    try:
        fixturedef._strata_stat = stat
    except AttributeError:
        state.fixture_tracker.wrap_fixturedef_finish(fixturedef, stat)

    start_ns = state.fixture_tracker.enter_setup()
    try:
        return (yield)
    finally:
        module_obj = getattr(request, "module", None)
        module_id = str(getattr(module_obj, "__name__", "")) if module_obj is not None else ""
        cls_obj = getattr(request, "cls", None)
        class_id = str(getattr(cls_obj, "__name__", "")) if cls_obj is not None else None
        inclusive_ns, exclusive_ns = state.fixture_tracker.exit_setup(
            stat, start_ns, module_id, class_id
        )
        state.collector.record(
            stratum="fixture",
            name=f"setup {name} ({scope})",
            start_ns=start_ns,
            end_ns=start_ns + inclusive_ns,
            exclusive_ns=exclusive_ns,
            metadata={"fixture": name, "scope": scope, "location": location},
        )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None, Any, Any]:
    """Time test item setup phase."""
    state = _get_session(item.config)
    if state is None:
        return (yield)

    state.import_tracer.set_trigger(str(item.path))
    start_ns = time.perf_counter_ns()
    try:
        return (yield)
    finally:
        end_ns = time.perf_counter_ns()
        state.collector.record(
            stratum="test",
            name=f"{item.nodeid} [setup]",
            start_ns=start_ns,
            end_ns=end_ns,
            metadata={"nodeid": item.nodeid, "when": "setup"},
        )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, Any, Any]:
    """Time test item call phase and count executed items."""
    state = _get_session(item.config)
    if state is None:
        return (yield)

    start_ns = time.perf_counter_ns()
    try:
        return (yield)
    finally:
        end_ns = time.perf_counter_ns()
        state.executed_count += 1
        mod_stat = state.get_module_stat(str(item.path))
        mod_stat.executed_count += 1
        state.collector.record(
            stratum="test",
            name=f"{item.nodeid} [call]",
            start_ns=start_ns,
            end_ns=end_ns,
            metadata={"nodeid": item.nodeid, "when": "call"},
        )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Generator[None, Any, Any]:
    """Time test item teardown phase."""
    state = _get_session(item.config)
    if state is None:
        return (yield)

    start_ns = time.perf_counter_ns()
    try:
        return (yield)
    finally:
        end_ns = time.perf_counter_ns()
        state.collector.record(
            stratum="test",
            name=f"{item.nodeid} [teardown]",
            start_ns=start_ns,
            end_ns=end_ns,
            metadata={"nodeid": item.nodeid, "when": "teardown"},
        )


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: Any) -> None:
    """Collect worker trace payloads from finished xdist worker nodes."""
    config = getattr(node, "config", None)
    if config is None:
        return
    state = _get_session(config)
    if state is None:
        return
    workeroutput = getattr(node, "workeroutput", None)
    if isinstance(workeroutput, Mapping) and "strata_worker_trace" in workeroutput:
        payload = workeroutput["strata_worker_trace"]
        if isinstance(payload, Mapping):
            state.worker_payloads.append(dict(payload))


def _attribute_module_imports(state: StrataSession) -> None:
    for event in state.import_tracer.events:
        if event.trigger_file in state.module_stats:
            state.module_stats[event.trigger_file].import_ns += event.exclusive_ns


def _combine_with_workers(
    state: StrataSession,
) -> tuple[
    list[Span],
    dict[tuple[str, str], FixtureStats],
    dict[tuple[str, str], HookStats],
    list[ImportEvent],
    dict[str, ModuleCollectionStats],
    set[str],
    list[str],
    int,
    int,
]:
    local_spans = state.collector.spans()
    local_fixtures = dict(state.fixture_tracker.stats)
    local_hooks = dict(state.hook_profiler.stats) if state.hook_profiler is not None else {}
    local_imports = list(state.import_tracer.events)
    local_modules = dict(state.module_stats)
    local_deselected = set(state.deselected_files)

    if not state.worker_payloads:
        return (
            local_spans,
            local_fixtures,
            local_hooks,
            local_imports,
            local_modules,
            local_deselected,
            ["master"],
            state.collected_count,
            state.executed_count,
        )

    merged = merge_worker_payloads(state.clock, state.worker_payloads)

    all_spans = [*local_spans, *merged.spans]
    all_spans.sort(key=lambda s: (s.start_ns, s.end_ns, s.worker_id, s.span_id))

    for key, incoming in merged.fixture_stats.items():
        existing = local_fixtures.get(key)
        if existing is None:
            local_fixtures[key] = incoming
        else:
            existing.setup_count += incoming.setup_count
            existing.teardown_count += incoming.teardown_count
            existing.total_setup_exclusive_ns += incoming.total_setup_exclusive_ns
            existing.total_setup_inclusive_ns += incoming.total_setup_inclusive_ns
            existing.total_teardown_ns += incoming.total_teardown_ns
            existing.seen_modules |= incoming.seen_modules
            existing.seen_classes |= incoming.seen_classes

    for key, incoming_hook in merged.hook_stats.items():
        existing_hook = local_hooks.get(key)
        if existing_hook is None:
            local_hooks[key] = incoming_hook
        else:
            existing_hook.call_count += incoming_hook.call_count
            existing_hook.total_ns += incoming_hook.total_ns
            if incoming_hook.max_ns > existing_hook.max_ns:
                existing_hook.max_ns = incoming_hook.max_ns

    all_imports = [*local_imports, *merged.import_events]
    all_imports.sort(key=lambda ev: (ev.start_ns, ev.module_name, ev.trigger_file))

    for mod_path, incoming_mod in merged.module_stats.items():
        existing_mod = local_modules.get(mod_path)
        if existing_mod is None:
            local_modules[mod_path] = incoming_mod
        else:
            existing_mod.collection_ns += incoming_mod.collection_ns
            existing_mod.import_ns += incoming_mod.import_ns
            existing_mod.collected_count = max(
                existing_mod.collected_count, incoming_mod.collected_count
            )
            existing_mod.executed_count += incoming_mod.executed_count
            existing_mod.generate_tests_ns += incoming_mod.generate_tests_ns

    local_deselected |= merged.deselected_files
    workers = ["master", *[w for w in merged.worker_ids if w != "master"]]
    per_worker_collected = max(
        (int(p.get("collected_count", 0)) for p in state.worker_payloads),
        default=0,
    )
    collected = state.collected_count if state.collected_count > 0 else per_worker_collected
    executed = state.executed_count + merged.executed_count

    return (
        all_spans,
        local_fixtures,
        local_hooks,
        all_imports,
        local_modules,
        local_deselected,
        workers,
        collected,
        executed,
    )


@pytest.hookimpl(wrapper=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> Generator[None, Any, Any]:
    """Serialize worker traces or merge, analyze, compare, and export controller artifacts."""
    result = yield
    state = _get_session(session.config)
    if state is None:
        return result

    _attribute_module_imports(state)

    if state.is_worker:
        workeroutput = getattr(session.config, "workeroutput", None)
        if isinstance(workeroutput, dict):
            hook_stats = state.hook_profiler.stats if state.hook_profiler is not None else {}
            workeroutput["strata_worker_trace"] = serialize_worker_payload(
                collector=state.collector,
                fixture_stats=state.fixture_tracker.stats,
                hook_stats=hook_stats,
                import_events=state.import_tracer.events,
                collected_count=state.collected_count,
                executed_count=state.executed_count,
                module_stats=state.module_stats,
                deselected_files=state.deselected_files,
            )
        return result

    state.wall_time_ns = max(0, time.perf_counter_ns() - state.clock.mono_origin_ns)
    (
        spans,
        fixture_stats,
        hook_stats,
        import_events,
        module_stats,
        deselected_files,
        workers,
        collected,
        executed,
    ) = _combine_with_workers(state)

    scope_by_name = {stat.name: stat.scope for stat in fixture_stats.values()}
    recommendations = generate_recommendations(
        fixture_stats=fixture_stats,
        hook_stats=hook_stats,
        import_events=import_events,
        wall_time_ns=state.wall_time_ns,
        scope_by_name=scope_by_name,
        module_stats=module_stats,
        spans=spans,
        deselected_files=deselected_files,
        top_n=state.advisor_top,
        import_threshold_ms=state.import_threshold_ms,
    )
    state.recommendations = recommendations

    report = build_summary_report(
        spans=spans,
        wall_time_ns=state.wall_time_ns,
        collected=collected,
        executed=executed,
        workers=workers,
        import_events=import_events,
        fixture_stats=fixture_stats,
        hook_stats=hook_stats,
        recommendations=recommendations,
    )

    if state.compare_path is not None:
        if not state.compare_path.is_file():
            state.compare_error = f"baseline file not found: {state.compare_path}"
        else:
            try:
                baseline = json.loads(state.compare_path.read_text(encoding="utf-8"))
                if not isinstance(baseline, dict):
                    state.compare_error = f"invalid baseline JSON object in: {state.compare_path}"
                else:
                    comparison = compare_reports(
                        report,
                        baseline,
                        fail_regression_pct=state.fail_regression_pct,
                    )
                    state.comparison = comparison
                    report["comparison"] = comparison
                    if state.fail_regression_pct is not None and comparison.get("failed"):
                        session.exitstatus = int(pytest.ExitCode.TESTS_FAILED)
            except (OSError, json.JSONDecodeError) as exc:
                state.compare_error = f"failed to load baseline {state.compare_path}: {exc}"

    state.summary_report = report

    written: list[Path] = []
    if "perfetto" in state.formats:
        written.append(export_perfetto(spans, state.clock, state.out_dir / "strata.perfetto.json"))
    if "speedscope" in state.formats:
        written.append(
            export_speedscope(spans, state.clock, state.out_dir / "strata.speedscope.json")
        )
    if "json" in state.formats:
        written.append(export_summary_report(report, state.out_dir / "strata.summary.json"))
    state.written_files = written
    return result


def pytest_terminal_summary(
    terminalreporter: Any,
    exitstatus: int,
    config: pytest.Config,
) -> None:
    """Print the pytest-strata lifecycle profile summary to the terminal."""
    state = _get_session(config)
    if state is None or state.is_worker or state.summary_report is None:
        return

    report = state.summary_report
    terminalreporter.section("pytest-strata: Lifecycle Profile")
    workers_str = ", ".join(report["workers"])
    terminalreporter.write_line(
        f"Wall time: {report['wall_time_ms']:.2f} ms | "
        f"Collected: {report['collected']} | "
        f"Executed: {report['executed']} | "
        f"Workers: {workers_str}"
    )

    terminalreporter.write_line("")
    terminalreporter.write_line("Phase Breakdown:")
    terminalreporter.write_line(f"  {'Phase':<12} {'Duration (ms)':>14} {'% Wall':>8} {'Spans':>8}")
    for phase_name, phase_data in report["phases"].items():
        terminalreporter.write_line(
            f"  {phase_name:<12} "
            f"{phase_data['duration_ms']:>14.2f} "
            f"{phase_data['pct_wall_time']:>7.1f}% "
            f"{phase_data['span_count']:>8}"
        )

    terminalreporter.write_line("")
    terminalreporter.write_line("Top Optimization Recommendations:")
    if state.recommendations:
        for rec in state.recommendations:
            terminalreporter.write_line(
                f"  [{rec.code}] {rec.title} (est. savings: ~{rec.est_savings_ms:.1f} ms)"
            )
            terminalreporter.write_line(f"    {rec.detail}")
    else:
        terminalreporter.write_line("  None above configured thresholds.")

    if state.compare_error is not None:
        terminalreporter.write_line("")
        terminalreporter.write_line(f"Baseline comparison warning: {state.compare_error}")
    elif state.comparison is not None:
        comp = state.comparison
        pct = comp["pct_change"]
        pct_str = f"{pct:+.2f}%" if pct is not None else "n/a"
        status = "FAILED" if comp["failed"] else "OK"
        terminalreporter.write_line("")
        terminalreporter.write_line(
            f"Baseline comparison [{status}]: "
            f"current {comp['current_ms']:.2f} ms vs baseline {comp['baseline_ms']:.2f} ms "
            f"(delta {comp['delta_ms']:+.2f} ms, {pct_str})"
        )

    if state.written_files:
        terminalreporter.write_line("")
        terminalreporter.write_line("Artifacts written:")
        for path in state.written_files:
            terminalreporter.write_line(f"  {path}")


def pytest_unconfigure(config: pytest.Config) -> None:
    """Restore import hooks and clear session state."""
    state = _get_session(config)
    if state is None:
        return
    _uninstall_fixturedef_finish_hook(state)
    if state.owns_import_tracer:
        state.import_tracer.uninstall()
    try:
        delattr(config, "_strata_session")
    except AttributeError:
        pass
    try:
        delattr(config.pluginmanager, "_strata_session")
    except AttributeError:
        pass
