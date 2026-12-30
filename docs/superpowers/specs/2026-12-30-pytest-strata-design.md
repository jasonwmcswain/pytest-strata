# `pytest-strata` Design Specification

**Date:** 2026-12-30
**Status:** Approved (auto-approved per user instruction)

## 1. Intent & Positioning

`pytest-strata` is a full-lifecycle pytest profiler and optimization advisor. The name reflects both the layered anatomy of a pytest run (bootstrap, imports, collection, fixtures, hooks, execution) and the stacked horizontal bands of a flamegraph—avoiding collisions with existing plugins (`pytest-profiling`, `pytest-monitor`, `pytest-timer`, `pytest-durations`, `pytest-duration-insights`).

Instead of relying on high-overhead `cProfile` / `sys.setprofile` tracing, `pytest-strata` instruments pytest's exact lifecycle boundaries with nanosecond monotonic timers (`time.perf_counter_ns()`), keeping runtime overhead under 2–3% even on large test suites while attributing every millisecond of startup and execution latency to a concrete owner.

## 2. Global Constraints

- **Python version:** `>=3.10` (tested on 3.10, 3.11, 3.12, 3.13).
- **Runtime dependencies:** `pytest>=8.0` only (standard library only; zero extra runtime dependencies).
- **Typing:** PEP 561 (`src/pytest_strata/py.typed`), strict type checking with `ty`.
- **Linting & formatting:** `ruff` (lint + format + security rules).
- **Package manager & test runner:** `uv` and `pytest`.
- **License:** Apache-2.0 (matching repository `LICENSE`).
- **xdist compatibility:** Optional `pytest-xdist` support without requiring `pytest-xdist` as a runtime dependency.

## 3. Architecture & Approaches Considered

### Approaches Considered

1. **Pure `sys.setprofile` / `cProfile` sampling:** Too much overhead (>15–40%), obscures pytest lifecycle boundaries, cannot attribute fixture teardown or pluggy hook wrappers cleanly. Rejected.
2. **Pluggy-only plugin (`pytest_configure` onward):** Low overhead, but blind to Phase 1 (`pytest11` entry-point discovery and plugin module imports). Rejected as sole mechanism.
3. **Two-Tier Lifecycle Instrumentation (Chosen):**
   - **Zero-Config Plugin Mode (`pytest --strata`):** Automatically captures `conftest.py` loading, collection/imports, `pytest_generate_tests`, fixture setup/teardown, per-plugin hook tax, and test execution. Records a synthetic `"Pre-configure bootstrap"` span using process start time (`os.times()` / interpreter start) for everything prior to `pytest_configure`.
   - **Full-Bootstrap Launcher (`pytest-strata [pytest-args...]`):** Thin CLI entry point that installs `ImportTracer` and `pluggy` instrumentation before invoking `pytest.console_main()`, eliminating the bootstrap blind spot and capturing exact `importlib.metadata` entry-point scanning and per-plugin import times.

## 4. The Four Lifecycle Strata

| Stratum | Measured Events | Primary Bottlenecks Exposed |
|---|---|---|
| 1. Bootstrap & Plugins (`bootstrap`) | Entry-point discovery, plugin module imports, `pytest_load_initial_conftests`, `pytest_configure`, `pytest_sessionstart` | Slow transitive plugins, eager SDK initialization, heavy root `conftest.py` files |
| 2. Collection & Imports (`collection`, `import`) | `pytest_collect_file`, `pytest_pycollect_makemodule`, transitive Python import trees, `pytest_generate_tests`, `pytest_collection_modifyitems` | Heavy top-level imports (`pandas`, `torch`, ORM models), expensive parametrization, deselected-test import waste |
| 3. Fixture Graph (`fixture`) | Per-fixture setup and teardown (exclusive and inclusive time), cache hits vs. misses, scope lifespans | Narrowly scoped expensive fixtures, slow teardowns, redundant xdist session setups |
| 4. Execution & Hook Tax (`test`, `hook`) | Test setup/call/teardown spans plus per-plugin `pluggy` hook execution time across all phases | Hidden per-test overhead from coverage, async, or reporting plugins; xdist worker stragglers |

## 5. Package Layout

- `src/pytest_strata/__init__.py` — Public package metadata & exports.
- `src/pytest_strata/py.typed` — PEP 561 marker.
- `src/pytest_strata/collector.py` — `Span` dataclass, `Stratum` literal, `SessionClock` (wall/monotonic anchor), thread-safe append-only `SpanCollector`, and NDJSON streaming buffer.
- `src/pytest_strata/import_tracer.py` — Stack-aware `builtins.__import__` timer computing inclusive and exclusive module import times tagged with active collection trigger file.
- `src/pytest_strata/fixture_tracer.py` — `FixtureStats` and `FixtureGraphTracker` for nested exclusive fixture setup time, `FixtureDef.finish` teardown timing, and dependency DAG capture.
- `src/pytest_strata/hooks_profiler.py` — Per-plugin `HookImpl` wrapper registered via `pytest_plugin_registered` for exact plugin hook attribution (supporting regular hooks and `hookwrapper`/`wrapper` generators without blaming wrappers for yielded inner execution).
- `src/pytest_strata/xdist_merge.py` — Multi-worker NDJSON serialization, clock-offset alignment, and controller-side merging for `pytest-xdist`.
- `src/pytest_strata/advisor.py` — Optimization advisor engine (`STR001`–`STR005`) generating ranked, quantified recommendations.
- `src/pytest_strata/exporters/__init__.py` — Exporter registry/helpers.
- `src/pytest_strata/exporters/perfetto.py` — Chrome/Perfetto Trace Event JSON (`ph: "X"`, `ph: "M"` virtual tracks, multi-process pids for xdist).
- `src/pytest_strata/exporters/speedscope.py` — Official Speedscope evented profile (`https://www.speedscope.app/file-format-schema.json`) with `O`/`C` events.
- `src/pytest_strata/exporters/report.py` — CI JSON summary (`summary.json`), baseline comparison (`--strata-compare`), and regression threshold check (`--strata-fail-regression`).
- `src/pytest_strata/plugin.py` — Pytest CLI options, INI settings, lifecycle hooks, and terminal summary renderer.
- `src/pytest_strata/cli.py` — Pre-pytest bootstrap wrapper (`pytest-strata` command) capturing Phase 1 before `pytest.console_main()`.

## 6. Core Data Model & Algorithms

### 6.1 Unified Span Model (`collector.py`)

```python
Stratum = Literal["bootstrap", "collection", "import", "fixture", "hook", "test"]

@dataclass(slots=True)
class Span:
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
        return self.end_ns - self.start_ns
```

`SessionClock` anchors `wall_origin_ns = time.time_ns()` paired with `mono_origin_ns = time.perf_counter_ns()`, converting monotonic timestamps to relative session nanoseconds or aligned wall-clock nanoseconds without floating-point drift.

### 6.2 Import Tracer (`import_tracer.py`)

Wraps `builtins.__import__` during bootstrap and collection. Maintains `_stack: list[_ActiveImport]` to subtract child import durations (`child_ns`) from parent imports. Fast-paths already-loaded top-level absolute imports (`level == 0 and not fromlist and name in sys.modules`). Emits spans when new modules are loaded (`len(sys.modules) > before_count`) or `inclusive_ns >= 500_000` (0.5 ms), tagged with `trigger_file`.

### 6.3 Fixture Graph Tracker (`fixture_tracer.py`)

Maintains `_setup_stack` to compute exclusive vs. inclusive setup time for nested fixture dependencies, records `dependencies = tuple(fixturedef.argnames)`, tracks `seen_modules` and `seen_classes`, and wraps `fixturedef.finish` once (`_strata_finish_wrapped`) to measure exact finalizer teardown time.

### 6.4 Per-Plugin Hook Profiler (`hooks_profiler.py`)

Hooks `pytest_plugin_registered(plugin, plugin_name, manager)`. Wraps newly registered `HookImpl.function` instances (excluding `pytest-strata` itself). Handles both regular functions and `hookwrapper=True` / `wrapper=True` generators (timing pre-yield `next(gen)` and post-yield `gen.send()`/`gen.throw()` separately, excluding the yielded inner execution). Aggregates `(plugin_name, hook_name) -> HookStats(call_count, total_ns, max_ns)`.

### 6.5 pytest-xdist Merging (`xdist_merge.py`)

- Workers (`hasattr(config, "workerinput")`) record spans with `worker_id = config.workerinput["workerid"]` and write spans to a temporary per-worker NDJSON file.
- Workers send `{ "trace_path": ..., "worker_id": ..., "wall_origin_ns": ..., "mono_origin_ns": ..., "fixture_stats": ..., "hook_stats": ..., "import_events": ..., "collected_count": ..., "executed_count": ... }` via `config.workeroutput["strata_worker_trace"]`.
- Controller merges worker traces in `pytest_sessionfinish`, aligning timestamps via each worker's `wall_origin_ns` offset relative to controller's `wall_origin_ns` and assigning distinct `pid`s per worker in Perfetto output.

### 6.6 Optimization Advisor (`advisor.py`)

1. **STR001 — Fixture Scope Widening:** Function/class fixtures with `setup_count >= 3` and estimated module or session savings `>= min_savings_ms` (default `250.0`). Checks dependency DAG for narrower-scoped blockers (excluding `"request"`), classifying as `"safe_candidate"` or `"needs_refactor"`.
2. **STR002 — Heavy Collection Imports:** Modules whose exclusive or inclusive import time during collection exceeds `import_threshold_ms` (default `50.0` ms in INI), reporting import chain / trigger file and whether tests in that file were deselected.
3. **STR003 — Plugin Hook Tax:** Plugins consuming `> 5%` of total wall time or `> 1.0 s` across hook invocations, breaking down hottest hooks and suggesting `-p no:<plugin>`.
4. **STR004 — Parametrization & Deselection Waste:** `pytest_generate_tests` hooks taking `> 200 ms`, or modules with collection/import cost `> 100 ms` that produced 0 executed tests after deselection.
5. **STR005 — Teardown Asymmetry:** Fixtures where teardown time is `> 60%` of total fixture lifecycle time and `> 500 ms` cumulatively.

## 7. CLI, Configuration & Outputs

### INI Options (`[tool.pytest.ini_options]`)
- `strata_enabled` (bool, default `false`)
- `strata_out_dir` (string, default `".pytest_strata"`)
- `strata_formats` (linelist, default `["perfetto", "speedscope", "json"]`)
- `strata_min_span_ms` (string/float, default `"0.5"`)
- `strata_import_threshold_ms` (string/float, default `"50.0"`)
- `strata_hook_profiling` (string/bool, default `"true"`)
- `strata_advisor_top` (string/int, default `"8"`)

### CLI Options
- `--strata`
- `--strata-format=<comma-separated: perfetto,speedscope,json>`
- `--strata-out=<dir>`
- `--strata-compare=<baseline.json>`
- `--strata-fail-regression=<percent>` (e.g. `15%` or `15`)
- `--strata-no-hooks`
- `pytest-strata [pytest args...]` (console script)

### Exporters
- **Perfetto (`*.perfetto.json`):** `{"traceEvents": [...], "displayTimeUnit": "ms"}` with virtual tracks `1: Lifecycle Phases`, `2: Collection & Imports`, `3: Fixture Graph`, `4: Plugin Hooks`, `5: Test Execution`.
- **Speedscope (`*.speedscope.json`):** `$schema: "https://www.speedscope.app/file-format-schema.json"`, `shared.frames`, `profiles` with `type: "evented"`, `unit: "nanoseconds"`, `O`/`C` events.
- **CI JSON (`*.summary.json`):** Structured summary with `version`, `wall_time_ns`, `collected`, `executed`, `workers`, `phases`, `imports`, `fixtures`, `hooks`, `recommendations`, and optional `comparison` diff.
