"""Multi-worker NDJSON serialization, clock alignment, and merging for pytest-xdist."""

from __future__ import annotations

import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pytest_strata.advisor import ModuleCollectionStats
from pytest_strata.collector import SessionClock, Span, SpanCollector
from pytest_strata.fixture_tracer import FixtureStats
from pytest_strata.hooks_profiler import HookStats
from pytest_strata.import_tracer import ImportEvent


@dataclass(slots=True)
class MergedWorkerData:
    """Aggregated spans, stats, and execution counts merged from xdist workers."""

    spans: list[Span] = field(default_factory=list)
    fixture_stats: dict[tuple[str, str], FixtureStats] = field(default_factory=dict)
    hook_stats: dict[tuple[str, str], HookStats] = field(default_factory=dict)
    import_events: list[ImportEvent] = field(default_factory=list)
    module_stats: dict[str, ModuleCollectionStats] = field(default_factory=dict)
    deselected_files: set[str] = field(default_factory=set)
    worker_ids: list[str] = field(default_factory=list)
    collected_count: int = 0
    executed_count: int = 0

    @property
    def scope_by_name(self) -> dict[str, str]:
        """Return a mapping of fixture name to declared scope."""
        return {stat.name: stat.scope for stat in self.fixture_stats.values()}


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


def _iter_module_stats(
    module_stats: Sequence[ModuleCollectionStats] | Mapping[str, ModuleCollectionStats],
) -> list[ModuleCollectionStats]:
    if isinstance(module_stats, Mapping):
        return list(module_stats.values())
    return list(module_stats)


def _ordered_workers(worker_ids: Iterable[str]) -> list[str]:
    unique = set(worker_ids)
    if not unique:
        return []
    ordered: list[str] = []
    if "master" in unique:
        ordered.append("master")
        unique.remove("master")
    ordered.extend(sorted(unique))
    return ordered


def _safe_filename_part(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in value)
    return cleaned or "worker"


def _create_temp_trace_path(worker_id: str) -> Path:
    prefix = f"pytest-strata-{_safe_filename_part(worker_id)}-"
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix=prefix,
        suffix=".ndjson",
        delete=False,
    ) as fh:
        return Path(fh.name)


def _serialize_fixture_stat(stat: FixtureStats) -> dict[str, Any]:
    return {
        "name": stat.name,
        "scope": stat.scope,
        "location": stat.location,
        "dependencies": list(stat.dependencies),
        "setup_count": stat.setup_count,
        "teardown_count": stat.teardown_count,
        "total_setup_exclusive_ns": stat.total_setup_exclusive_ns,
        "total_setup_inclusive_ns": stat.total_setup_inclusive_ns,
        "total_teardown_ns": stat.total_teardown_ns,
        "seen_modules": sorted(stat.seen_modules),
        "seen_classes": sorted(stat.seen_classes),
    }


def _deserialize_fixture_stat(raw: FixtureStats | Mapping[str, Any]) -> FixtureStats:
    if isinstance(raw, FixtureStats):
        return FixtureStats(
            name=raw.name,
            scope=raw.scope,
            location=raw.location,
            dependencies=tuple(raw.dependencies),
            setup_count=raw.setup_count,
            teardown_count=raw.teardown_count,
            total_setup_exclusive_ns=raw.total_setup_exclusive_ns,
            total_setup_inclusive_ns=raw.total_setup_inclusive_ns,
            total_teardown_ns=raw.total_teardown_ns,
            seen_modules=set(raw.seen_modules),
            seen_classes=set(raw.seen_classes),
        )
    deps_raw = raw.get("dependencies", ())
    modules_raw = raw.get("seen_modules", ())
    classes_raw = raw.get("seen_classes", ())
    return FixtureStats(
        name=str(raw["name"]),
        scope=str(raw["scope"]),
        location=str(raw["location"]),
        dependencies=tuple(str(dep) for dep in deps_raw),
        setup_count=int(raw.get("setup_count", 0)),
        teardown_count=int(raw.get("teardown_count", 0)),
        total_setup_exclusive_ns=int(raw.get("total_setup_exclusive_ns", 0)),
        total_setup_inclusive_ns=int(raw.get("total_setup_inclusive_ns", 0)),
        total_teardown_ns=int(raw.get("total_teardown_ns", 0)),
        seen_modules={str(item) for item in modules_raw},
        seen_classes={str(item) for item in classes_raw},
    )


def _serialize_hook_stat(stat: HookStats) -> dict[str, Any]:
    return {
        "plugin_name": stat.plugin_name,
        "hook_name": stat.hook_name,
        "call_count": stat.call_count,
        "total_ns": stat.total_ns,
        "max_ns": stat.max_ns,
    }


def _deserialize_hook_stat(raw: HookStats | Mapping[str, Any]) -> HookStats:
    if isinstance(raw, HookStats):
        return HookStats(
            plugin_name=raw.plugin_name,
            hook_name=raw.hook_name,
            call_count=raw.call_count,
            total_ns=raw.total_ns,
            max_ns=raw.max_ns,
        )
    return HookStats(
        plugin_name=str(raw["plugin_name"]),
        hook_name=str(raw["hook_name"]),
        call_count=int(raw.get("call_count", 0)),
        total_ns=int(raw.get("total_ns", 0)),
        max_ns=int(raw.get("max_ns", 0)),
    )


def _serialize_import_event(event: ImportEvent) -> dict[str, Any]:
    return {
        "module_name": event.module_name,
        "trigger_file": event.trigger_file,
        "start_ns": event.start_ns,
        "inclusive_ns": event.inclusive_ns,
        "exclusive_ns": event.exclusive_ns,
    }


def _deserialize_import_event(
    raw: ImportEvent | Mapping[str, Any],
    delta_ns: int,
) -> ImportEvent:
    if isinstance(raw, ImportEvent):
        return ImportEvent(
            module_name=raw.module_name,
            trigger_file=raw.trigger_file,
            start_ns=raw.start_ns + delta_ns,
            inclusive_ns=raw.inclusive_ns,
            exclusive_ns=raw.exclusive_ns,
        )
    return ImportEvent(
        module_name=str(raw["module_name"]),
        trigger_file=str(raw["trigger_file"]),
        start_ns=int(raw["start_ns"]) + delta_ns,
        inclusive_ns=int(raw["inclusive_ns"]),
        exclusive_ns=int(raw["exclusive_ns"]),
    )


def _serialize_module_stat(stat: ModuleCollectionStats) -> dict[str, Any]:
    return {
        "module_path": stat.module_path,
        "collection_ns": stat.collection_ns,
        "import_ns": stat.import_ns,
        "collected_count": stat.collected_count,
        "executed_count": stat.executed_count,
        "generate_tests_ns": stat.generate_tests_ns,
    }


def _deserialize_module_stat(
    raw: ModuleCollectionStats | Mapping[str, Any],
) -> ModuleCollectionStats:
    if isinstance(raw, ModuleCollectionStats):
        return ModuleCollectionStats(
            module_path=raw.module_path,
            collection_ns=raw.collection_ns,
            import_ns=raw.import_ns,
            collected_count=raw.collected_count,
            executed_count=raw.executed_count,
            generate_tests_ns=raw.generate_tests_ns,
        )
    return ModuleCollectionStats(
        module_path=str(raw["module_path"]),
        collection_ns=int(raw.get("collection_ns", 0)),
        import_ns=int(raw.get("import_ns", 0)),
        collected_count=int(raw.get("collected_count", 0)),
        executed_count=int(raw.get("executed_count", 0)),
        generate_tests_ns=int(raw.get("generate_tests_ns", 0)),
    )


def serialize_worker_payload(
    collector: SpanCollector,
    trace_path: Path | str | None = None,
    fixture_stats: Sequence[FixtureStats] | Mapping[Any, FixtureStats] = (),
    hook_stats: Sequence[HookStats] | Mapping[Any, HookStats] = (),
    import_events: Sequence[ImportEvent] = (),
    collected_count: int = 0,
    executed_count: int = 0,
    module_stats: Sequence[ModuleCollectionStats] | Mapping[str, ModuleCollectionStats] = (),
    deselected_files: Iterable[str] = (),
) -> dict[str, Any]:
    """Write worker spans to NDJSON and return an execnet-safe metadata payload."""
    resolved_path = (
        Path(trace_path) if trace_path is not None else _create_temp_trace_path(collector.worker_id)
    )
    collector.write_ndjson(resolved_path)

    return {
        "trace_path": str(resolved_path),
        "worker_id": collector.worker_id,
        "wall_origin_ns": collector.clock.wall_origin_ns,
        "mono_origin_ns": collector.clock.mono_origin_ns,
        "fixture_stats": [_serialize_fixture_stat(s) for s in _iter_fixture_stats(fixture_stats)],
        "hook_stats": [_serialize_hook_stat(s) for s in _iter_hook_stats(hook_stats)],
        "import_events": [_serialize_import_event(ev) for ev in import_events],
        "module_stats": [_serialize_module_stat(s) for s in _iter_module_stats(module_stats)],
        "deselected_files": sorted(set(deselected_files)),
        "collected_count": int(collected_count),
        "executed_count": int(executed_count),
    }


def _read_and_cleanup_spans(payload: Mapping[str, Any]) -> list[Span]:
    trace_path_raw = payload.get("trace_path")
    if trace_path_raw:
        trace_path = Path(str(trace_path_raw))
        if trace_path.exists():
            try:
                return SpanCollector.read_ndjson(trace_path)
            finally:
                trace_path.unlink(missing_ok=True)
        return []

    raw_spans = payload.get("spans")
    if isinstance(raw_spans, Sequence) and not isinstance(raw_spans, (str, bytes)):
        return [
            item if isinstance(item, Span) else Span.from_dict(item)
            for item in raw_spans
            if isinstance(item, (Span, Mapping))
        ]
    return []


def _clock_delta_ns(
    controller_clock: SessionClock,
    worker_clock: SessionClock,
) -> int:
    """Return the integer offset shifting worker monotonic timestamps into controller space."""
    return (worker_clock.wall_origin_ns - controller_clock.wall_origin_ns) + (
        controller_clock.mono_origin_ns - worker_clock.mono_origin_ns
    )


def merge_worker_payloads(
    controller_clock: SessionClock,
    payloads: Sequence[Mapping[str, Any]],
) -> MergedWorkerData:
    """Merge worker NDJSON traces and stats into controller clock coordinates.

    Reads each worker's temporary NDJSON file, removes it after reading, aligns
    worker monotonic timestamps into ``controller_clock`` coordinates via wall/monotonic
    origin offsets, remaps span IDs to avoid collisions across workers, and aggregates
    fixture stats, hook stats, module collection stats, import events, and counts.
    """
    merged_spans: list[Span] = []
    merged_fixtures: dict[tuple[str, str], FixtureStats] = {}
    merged_hooks: dict[tuple[str, str], HookStats] = {}
    merged_imports: list[ImportEvent] = []
    merged_modules: dict[str, ModuleCollectionStats] = {}
    deselected_files: set[str] = set()
    seen_workers: set[str] = set()
    collected_total = 0
    executed_total = 0
    next_span_id = 1

    for payload in payloads:
        worker_id = str(payload.get("worker_id", "master"))
        seen_workers.add(worker_id)

        worker_wall_ns = int(payload.get("wall_origin_ns", controller_clock.wall_origin_ns))
        worker_mono_ns = int(payload.get("mono_origin_ns", controller_clock.mono_origin_ns))
        worker_clock = SessionClock(
            wall_origin_ns=worker_wall_ns,
            mono_origin_ns=worker_mono_ns,
        )
        delta_ns = _clock_delta_ns(controller_clock, worker_clock)

        worker_spans = _read_and_cleanup_spans(payload)
        id_map: dict[int, int] = {}
        for span in worker_spans:
            new_id = next_span_id
            next_span_id += 1
            id_map[span.span_id] = new_id

        for span in worker_spans:
            if span.worker_id == "master" and worker_id != "master":
                resolved_worker = worker_id
            else:
                resolved_worker = span.worker_id
            seen_workers.add(resolved_worker)
            remapped_parent = id_map.get(span.parent_id) if span.parent_id is not None else None
            merged_spans.append(
                Span(
                    span_id=id_map[span.span_id],
                    parent_id=remapped_parent,
                    stratum=span.stratum,
                    name=span.name,
                    start_ns=span.start_ns + delta_ns,
                    end_ns=span.end_ns + delta_ns,
                    exclusive_ns=span.exclusive_ns,
                    worker_id=resolved_worker,
                    metadata=dict(span.metadata),
                )
            )

        for raw_fixture in payload.get("fixture_stats", ()):
            incoming = _deserialize_fixture_stat(raw_fixture)
            key = (incoming.name, incoming.location)
            existing = merged_fixtures.get(key)
            if existing is None:
                merged_fixtures[key] = incoming
            else:
                existing.setup_count += incoming.setup_count
                existing.teardown_count += incoming.teardown_count
                existing.total_setup_exclusive_ns += incoming.total_setup_exclusive_ns
                existing.total_setup_inclusive_ns += incoming.total_setup_inclusive_ns
                existing.total_teardown_ns += incoming.total_teardown_ns
                existing.seen_modules |= incoming.seen_modules
                existing.seen_classes |= incoming.seen_classes
                if incoming.dependencies:
                    existing.dependencies = tuple(
                        dict.fromkeys((*existing.dependencies, *incoming.dependencies))
                    )

        for raw_hook in payload.get("hook_stats", ()):
            incoming_hook = _deserialize_hook_stat(raw_hook)
            hook_key = (incoming_hook.plugin_name, incoming_hook.hook_name)
            existing_hook = merged_hooks.get(hook_key)
            if existing_hook is None:
                merged_hooks[hook_key] = incoming_hook
            else:
                existing_hook.call_count += incoming_hook.call_count
                existing_hook.total_ns += incoming_hook.total_ns
                if incoming_hook.max_ns > existing_hook.max_ns:
                    existing_hook.max_ns = incoming_hook.max_ns

        for raw_import in payload.get("import_events", ()):
            merged_imports.append(_deserialize_import_event(raw_import, delta_ns))

        for raw_module in payload.get("module_stats", ()):
            incoming_mod = _deserialize_module_stat(raw_module)
            existing_mod = merged_modules.get(incoming_mod.module_path)
            if existing_mod is None:
                merged_modules[incoming_mod.module_path] = incoming_mod
            else:
                existing_mod.collection_ns += incoming_mod.collection_ns
                existing_mod.import_ns += incoming_mod.import_ns
                existing_mod.collected_count = max(
                    existing_mod.collected_count, incoming_mod.collected_count
                )
                existing_mod.executed_count += incoming_mod.executed_count
                existing_mod.generate_tests_ns += incoming_mod.generate_tests_ns

        deselected_files.update(str(item) for item in payload.get("deselected_files", ()))
        collected_total += int(payload.get("collected_count", 0))
        executed_total += int(payload.get("executed_count", 0))

    merged_spans.sort(key=lambda s: (s.start_ns, s.end_ns, s.worker_id, s.span_id))
    merged_imports.sort(key=lambda ev: (ev.start_ns, ev.module_name, ev.trigger_file))

    return MergedWorkerData(
        spans=merged_spans,
        fixture_stats=merged_fixtures,
        hook_stats=merged_hooks,
        import_events=merged_imports,
        module_stats=merged_modules,
        deselected_files=deselected_files,
        worker_ids=_ordered_workers(seen_workers),
        collected_count=collected_total,
        executed_count=executed_total,
    )
