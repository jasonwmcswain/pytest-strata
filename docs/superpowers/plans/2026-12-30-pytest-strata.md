# `pytest-strata` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `pytest-strata`, a low-overhead full-lifecycle pytest profiler and optimization advisor with Perfetto, Speedscope, and CI JSON exporters, xdist worker merging, and a pre-pytest bootstrap CLI.

**Architecture:** Two-tier lifecycle instrumentation: zero-config pytest plugin (`--strata`) plus a thin CLI wrapper (`pytest-strata`) that installs `ImportTracer` and `pluggy` instrumentation before `pytest.console_main()`. All events flow into a thread-safe `SpanCollector` anchored to a shared `SessionClock`, feeding `advisor.py` and `exporters/`.

**Tech Stack:** Python >= 3.10, `pytest >= 8.0` (zero other runtime dependencies), `uv`, `ruff`, `ty`, `pytest`.

**Spec:** `docs/superpowers/specs/2026-12-30-pytest-strata-design.md`

## Global Constraints

- Python version `>=3.10`, zero runtime dependencies beyond `pytest>=8.0`.
- PEP 561 `py.typed` marker; strict `ty` type checking must pass with 0 errors.
- `ruff check src tests` and `ruff format --check src tests` must pass with 0 errors.
- All spans use integer nanoseconds (`time.perf_counter_ns()` / `time.time_ns()`) to avoid floating-point drift.
- Entry points: `pytest11` -> `strata = "pytest_strata.plugin"`, `console_scripts` -> `pytest-strata = "pytest_strata.cli:main"`.

## Review Focus

- `ImportTracer` re-entrancy and exception safety: if an imported module raises `ImportError`, the `_stack` frame must still pop and `builtins.__import__` must never remain corrupted.
- `HookProfiler` generator wrapper (`hookwrapper=True` / `wrapper=True`) exception propagation: `gen.throw(exc)` and `StopIteration` must behave identically to unwrapped pluggy hooks.
- `FixtureGraphTracker` `FixtureDef.finish` wrapping: must be idempotent (`_strata_finish_wrapped`) and must still record teardown time even if a finalizer raises an exception.
- `SpanCollector` thread safety & `min_span_ms` filtering: concurrent threads (e.g. background threads in tests) must not corrupt span IDs, and micro-span filtering must not drop `bootstrap` or `test` phase spans if needed for phase totals.
- `--strata-compare` and `--strata-fail-regression` edge cases: missing baseline file or 0 ms baseline must not crash with `ZeroDivisionError`.

---

### Task 1: Project Scaffolding & `collector.py`

**Files:**
- Create: `pyproject.toml`
- Create: `src/pytest_strata/__init__.py`
- Create: `src/pytest_strata/py.typed`
- Create: `src/pytest_strata/collector.py`
- Test: `tests/test_collector.py`

**Interfaces:**
- Produces:
  - `Stratum = Literal["bootstrap", "collection", "import", "fixture", "hook", "test"]`
  - `Span(span_id: int, parent_id: int | None, stratum: Stratum, name: str, start_ns: int, end_ns: int, exclusive_ns: int, worker_id: str = "master", metadata: dict[str, Any] = ...)` with `@property def duration_ns(self) -> int`
  - `SessionClock(wall_origin_ns: int, mono_origin_ns: int)` with `to_rel_ns(mono_ns: int) -> int`, `to_wall_ns(mono_ns: int) -> int`
  - `SpanCollector(clock: SessionClock | None = None, worker_id: str = "master", min_span_ns: int = 0)` with `record(...) -> Span | None`, `spans() -> list[Span]`, `write_ndjson(path: Path) -> None`, `read_ndjson(path: Path) -> list[Span]` (classmethod)

- [ ] **Step 1: Create `pyproject.toml`, `src/pytest_strata/__init__.py`, and `src/pytest_strata/py.typed`**

Set up `pyproject.toml` with `hatchling` build backend, `requires-python = ">=3.10"`, `dependencies = ["pytest>=8.0"]`, `[project.optional-dependencies] dev = ["pytest-xdist>=3.5", "ruff>=0.8", "ty>=0.0.1a1"]`, `[project.entry-points.pytest11] strata = "pytest_strata.plugin"`, `[project.scripts] pytest-strata = "pytest_strata.cli:main"`, ruff config (including `B`, `S`, `UP`, `I`, `E`, `F` with `S101` ignored in `tests/**`), and `uv sync`.

- [ ] **Step 2: Write failing tests in `tests/test_collector.py`**

Test `Span.duration_ns`, `SessionClock` nanosecond offset conversion, `SpanCollector.record()` thread-safe incremental `span_id`, `min_span_ns` filtering (dropping spans below threshold unless `force=True`), and `write_ndjson` / `read_ndjson` round-trip.

- [ ] **Step 3: Run tests to verify failure**

Run: `uv run pytest tests/test_collector.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'pytest_strata.collector'`).

- [ ] **Step 4: Implement `src/pytest_strata/collector.py`**

Implement `Stratum`, `Span`, `SessionClock`, and `SpanCollector` using `threading.Lock()` for thread-safe appends and `json.dumps` / `json.loads` for NDJSON.

- [ ] **Step 5: Run tests, ruff, and ty**

Run: `uv run pytest tests/test_collector.py -v && uv run ruff check src tests && uvx ty check src`
Expected: PASS, 0 lint/type errors.

- [ ] **Step 6: Commit**

```bash
git add pyproject.toml src/pytest_strata/__init__.py src/pytest_strata/py.typed src/pytest_strata/collector.py tests/test_collector.py
git commit -m "feat: scaffold package and implement SpanCollector"
```

---

### Task 2: Stack-Aware Import Tracer (`import_tracer.py`)

**Files:**
- Create: `src/pytest_strata/import_tracer.py`
- Test: `tests/test_import_tracer.py`

**Interfaces:**
- Produces:
  - `ImportEvent(module_name: str, trigger_file: str, start_ns: int, inclusive_ns: int, exclusive_ns: int)`
  - `ImportTracer(on_import_complete: Callable[[str, str, int, int, int], None], min_duration_ns: int = 500_000)` with `install() -> None`, `uninstall() -> None`, `set_trigger(path_label: str) -> None`, `events: list[ImportEvent]`

- [ ] **Step 1: Write failing tests in `tests/test_import_tracer.py`**

Test:
1. Installing and uninstalling restores original `builtins.__import__`.
2. Nested imports (`parent_mod` imports `child_mod` which sleeps briefly) attribute `inclusive_ns` to `parent_mod` and subtract `child_mod`'s duration for `exclusive_ns`.
3. `set_trigger("tests/test_a.py")` tags emitted imports with `trigger_file == "tests/test_a.py"`.
4. Exception safety: if an imported module raises `ImportError`, `_stack` is cleaned up and subsequent imports work normally.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_import_tracer.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `src/pytest_strata/import_tracer.py`**

Implement `ImportEvent` and `ImportTracer` with fast-path for already-loaded top-level absolute imports, `_stack` tracking, and `try...finally` cleanup.

- [ ] **Step 4: Run tests, ruff, and ty**

Run: `uv run pytest tests/test_import_tracer.py -v && uv run ruff check src tests && uvx ty check src`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/pytest_strata/import_tracer.py tests/test_import_tracer.py
git commit -m "feat: add stack-aware ImportTracer"
```

---

### Task 3: Fixture Graph & Teardown Tracker (`fixture_tracer.py`)

**Files:**
- Create: `src/pytest_strata/fixture_tracer.py`
- Test: `tests/test_fixture_tracer.py`

**Interfaces:**
- Produces:
  - `FixtureStats(name: str, scope: str, location: str, dependencies: tuple[str, ...], setup_count: int = 0, teardown_count: int = 0, total_setup_exclusive_ns: int = 0, total_setup_inclusive_ns: int = 0, total_teardown_ns: int = 0, seen_modules: set[str] = ..., seen_classes: set[str] = ...)`
  - `FixtureGraphTracker` with `stats: dict[tuple[str, str], FixtureStats]`, `scope_by_name: dict[str, str]`, `record_fixture_meta(name: str, scope: str, location: str, argnames: tuple[str, ...]) -> FixtureStats`, `enter_setup() -> int`, `exit_setup(stat: FixtureStats, start_ns: int, module_id: str, class_id: str | None) -> tuple[int, int]`, `wrap_fixturedef_finish(fixturedef: Any, stat: FixtureStats) -> None`

- [ ] **Step 1: Write failing tests in `tests/test_fixture_tracer.py`**

Test:
1. Nested fixture setup (`api_client` depends on `db_session`): `api_client` `exclusive_ns` excludes `db_session`'s `inclusive_ns`.
2. `wrap_fixturedef_finish` is idempotent (calling twice does not double-wrap) and records `teardown_count` and `total_teardown_ns` even when `orig_finish` raises an exception.
3. `seen_modules` and `seen_classes` track distinct buckets accurately.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_fixture_tracer.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `src/pytest_strata/fixture_tracer.py`**

Implement `FixtureStats` and `FixtureGraphTracker`.

- [ ] **Step 4: Run tests, ruff, and ty**

Run: `uv run pytest tests/test_fixture_tracer.py -v && uv run ruff check src tests && uvx ty check src`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/pytest_strata/fixture_tracer.py tests/test_fixture_tracer.py
git commit -m "feat: add FixtureGraphTracker for setup/teardown attribution"
```

---

### Task 4: Per-Plugin Hook Profiler (`hooks_profiler.py`)

**Files:**
- Create: `src/pytest_strata/hooks_profiler.py`
- Test: `tests/test_hooks_profiler.py`

**Interfaces:**
- Produces:
  - `HookStats(plugin_name: str, hook_name: str, call_count: int = 0, total_ns: int = 0, max_ns: int = 0)`
  - `HookProfiler(on_hook_span: Callable[[str, str, int, int], None] | None = None, excluded_plugins: set[str] | None = None)` with `wrap_plugin(plugin: Any, plugin_name: str, manager: Any) -> None`, `stats: dict[tuple[str, str], HookStats]`, `plugin_totals() -> dict[str, int]`

- [ ] **Step 1: Write failing tests in `tests/test_hooks_profiler.py`**

Test using a real `pluggy.PluginManager`:
1. Regular hook implementation is timed and attributed to `(plugin_name, hook_name)`.
2. `hookwrapper=True` / `wrapper=True` generator hook is timed for pre-yield and post-yield only, excluding the inner hook execution duration!
3. Exception raised inside inner hook propagates cleanly through `gen.throw()` in wrapper and still records wrapper timing.
4. Excluded plugins (e.g. `strata`) are not wrapped; wrapping is idempotent.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_hooks_profiler.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `src/pytest_strata/hooks_profiler.py`**

Implement `HookStats` and `HookProfiler` inspecting `manager.get_hookcallers(plugin)` or `manager._name2hookcaller` / `hookimpls` to wrap `hookimpl.function` cleanly for both regular functions and generator wrappers (`hookimpl.hookwrapper` or `hookimpl.wrapper`).

- [ ] **Step 4: Run tests, ruff, and ty**

Run: `uv run pytest tests/test_hooks_profiler.py -v && uv run ruff check src tests && uvx ty check src`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/pytest_strata/hooks_profiler.py tests/test_hooks_profiler.py
git commit -m "feat: add per-plugin HookProfiler with wrapper exclusion"
```

---

### Task 5: Optimization Advisor Engine (`advisor.py`)

**Files:**
- Create: `src/pytest_strata/advisor.py`
- Test: `tests/test_advisor.py`

**Interfaces:**
- Consumes: `FixtureStats` from `fixture_tracer.py`, `HookStats` from `hooks_profiler.py`, `ImportEvent` from `import_tracer.py`
- Produces:
  - `Recommendation(code: str, title: str, detail: str, est_savings_ms: float, metadata: dict[str, Any])`
  - `recommend_scope_widening(...) -> list[Recommendation]` (`STR001`)
  - `recommend_heavy_imports(...) -> list[Recommendation]` (`STR002`)
  - `recommend_hook_tax(...) -> list[Recommendation]` (`STR003`)
  - `recommend_deselection_waste(...) -> list[Recommendation]` (`STR004`)
  - `recommend_teardown_asymmetry(...) -> list[Recommendation]` (`STR005`)
  - `generate_recommendations(...) -> list[Recommendation]` (sorted by `est_savings_ms` desc, truncated to `top_n`)

- [ ] **Step 1: Write failing tests in `tests/test_advisor.py`**

Test all 5 rules (`STR001`–`STR005`), including:
- `STR001` safe candidate vs. blocked by `function`-scoped dependency (and ignoring `"request"`).
- `STR002` heavy import > threshold, plus flagging deselected test waste.
- `STR003` plugin consuming > 5% wall time or > 1.0 s.
- `STR004` slow `pytest_generate_tests` (> 200 ms) or costly module (> 100 ms) with 0 executed tests.
- `STR005` fixture where teardown > 60% of lifecycle and > 500 ms.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_advisor.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `src/pytest_strata/advisor.py`**

Implement `Recommendation` and the 5 rule functions + `generate_recommendations`.

- [ ] **Step 4: Run tests, ruff, and ty**

Run: `uv run pytest tests/test_advisor.py -v && uv run ruff check src tests && uvx ty check src`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/pytest_strata/advisor.py tests/test_advisor.py
git commit -m "feat: implement optimization advisor rules STR001-STR005"
```

---

### Task 6: Exporters (`perfetto.py`, `speedscope.py`, `report.py`)

**Files:**
- Create: `src/pytest_strata/exporters/__init__.py`
- Create: `src/pytest_strata/exporters/perfetto.py`
- Create: `src/pytest_strata/exporters/speedscope.py`
- Create: `src/pytest_strata/exporters/report.py`
- Test: `tests/test_exporters.py`

**Interfaces:**
- Consumes: `Span`, `SessionClock` from `collector.py`, `Recommendation` from `advisor.py`
- Produces:
  - `export_perfetto(spans: Sequence[Span], clock: SessionClock, out_path: Path) -> Path`
  - `export_speedscope(spans: Sequence[Span], clock: SessionClock, out_path: Path) -> Path`
  - `build_summary_report(...) -> dict[str, Any]`
  - `export_summary_report(report: dict[str, Any], out_path: Path) -> Path`
  - `compare_reports(current: dict[str, Any], baseline: dict[str, Any], fail_regression_pct: float | None = None) -> dict[str, Any]`

- [ ] **Step 1: Write failing tests in `tests/test_exporters.py`**

Test:
1. Perfetto JSON has `traceEvents` with `ph: "M"` track metadata (`1: Lifecycle Phases`..`5: Test Execution`) and `ph: "X"` events in microseconds, plus distinct `pid` per `worker_id`.
2. Speedscope JSON matches `https://www.speedscope.app/file-format-schema.json` structure (`$schema`, `shared.frames`, `profiles` with `type: "evented"`, `O`/`C` events in ascending `at` order).
3. CI JSON report and `compare_reports` detect regressions and handle 0 ms baseline safely.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_exporters.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `exporters/__init__.py`, `perfetto.py`, `speedscope.py`, `report.py`**

Implement all three exporters cleanly with deterministic output.

- [ ] **Step 4: Run tests, ruff, and ty**

Run: `uv run pytest tests/test_exporters.py -v && uv run ruff check src tests && uvx ty check src`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/pytest_strata/exporters/ tests/test_exporters.py
git commit -m "feat: add Perfetto, Speedscope, and CI JSON report exporters"
```

---

### Task 7: xdist Multi-Worker Merging (`xdist_merge.py`)

**Files:**
- Create: `src/pytest_strata/xdist_merge.py`
- Test: `tests/test_xdist_merge.py`

**Interfaces:**
- Consumes: `Span`, `SpanCollector`, `SessionClock`, `FixtureStats`, `HookStats`
- Produces:
  - `serialize_worker_payload(...) -> dict[str, Any]`
  - `merge_worker_payloads(controller_clock: SessionClock, payloads: Sequence[dict[str, Any]]) -> MergedWorkerData`

- [ ] **Step 1: Write failing tests in `tests/test_xdist_merge.py`**

Test:
1. Worker NDJSON + metadata payload serialization and controller merge.
2. Clock offset alignment: worker spans shifted by `(worker_wall_origin_ns - controller_wall_origin_ns)` so timelines align accurately.
3. Aggregation of `fixture_stats`, `hook_stats`, `collected_count`, and `executed_count` across workers.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_xdist_merge.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `src/pytest_strata/xdist_merge.py`**

Implement `MergedWorkerData`, `serialize_worker_payload`, and `merge_worker_payloads` (cleaning up temporary worker NDJSON files after reading).

- [ ] **Step 4: Run tests, ruff, and ty**

Run: `uv run pytest tests/test_xdist_merge.py -v && uv run ruff check src tests && uvx ty check src`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/pytest_strata/xdist_merge.py tests/test_xdist_merge.py
git commit -m "feat: add pytest-xdist worker trace serialization and merging"
```

---

### Task 8: Pytest Plugin & CLI Wrapper (`plugin.py`, `cli.py`)

**Files:**
- Create: `src/pytest_strata/plugin.py`
- Create: `src/pytest_strata/cli.py`
- Test: `tests/test_plugin.py`
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: all core modules (`collector`, `import_tracer`, `fixture_tracer`, `hooks_profiler`, `advisor`, `xdist_merge`, `exporters`)
- Produces:
  - Pytest plugin hooks (`pytest_addoption`, `pytest_configure`, `pytest_plugin_registered`, `pytest_sessionstart`, `pytest_collect_file`, `pytest_pycollect_makemodule`, `pytest_generate_tests`, `pytest_collection_modifyitems`, `pytest_fixture_setup`, `pytest_runtest_setup`, `pytest_runtest_call`, `pytest_runtest_teardown`, `pytest_sessionfinish`, `pytest_terminal_summary`, `pytest_unconfigure`)
  - `cli.main(argv: list[str] | None = None) -> int`

- [ ] **Step 1: Write failing tests in `tests/test_plugin.py` and `tests/test_cli.py`**

Use `pytester` in `tests/test_plugin.py` to test:
1. `pytest --strata` generates `.pytest_strata/*.perfetto.json`, `*.speedscope.json`, `*.summary.json` and prints the `pytest-strata: Lifecycle Profile` terminal summary.
2. `--strata-format=json --strata-out=<custom>` writes only JSON to `<custom>`.
3. `--strata-compare` + `--strata-fail-regression` fails the run (exit code != 0) when regression exceeds threshold.
4. `--strata-no-hooks` disables per-plugin hook wrapping.
5. `pytest -n 2 --strata` (xdist integration test) merges worker traces without error.
6. `cli.main(["--version"])` / `cli.main(["-q", ...])` installs `ImportTracer` before `pytest.console_main()` and records Phase 1 bootstrap spans.

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest tests/test_plugin.py tests/test_cli.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `src/pytest_strata/plugin.py` and `src/pytest_strata/cli.py`**

Implement `StrataSession` state object attached to `config._strata_session`, all lifecycle hooks, terminal summary formatting, regression exit status, and `cli.main()` pre-pytest launcher.

- [ ] **Step 4: Run full test suite, ruff, and ty**

Run: `uv run pytest -v && uv run ruff check src tests && uvx ty check src`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/pytest_strata/plugin.py src/pytest_strata/cli.py tests/test_plugin.py tests/test_cli.py
git commit -m "feat: implement pytest plugin and pytest-strata CLI launcher"
```

---

### Task 9: Documentation, Badging & GitHub Actions Workflows

**Files:**
- Modify: `README.md`
- Create: `.github/workflows/ci.yml`
- Create: `.github/workflows/publish.yml`

- [ ] **Step 1: Update `README.md` with project badging matching `pytest-async-diag` style**

Include CI, Publish to PyPI, PyPI version, Python Versions (3.10-3.13), Pytest Compatibility (>=8.0), License (Apache-2.0), METRICS-BADGES block (Coverage, Pass Rate, Tests), Type Check (`ty`), Code Style & Security (`ruff`), Typing (PEP 561), Runtime Dependencies (`pytest only`), Parallelism (`pytest-xdist compatible`), plus concise usage, CLI options, INI config, and sample output.

- [ ] **Step 2: Create `.github/workflows/ci.yml` and `.github/workflows/publish.yml`**

- `ci.yml`: `uv` + `ruff check src tests` + `ruff format --check src tests` + `uvx ty check src` + `pytest -v` matrix (Python 3.10, 3.11, 3.12, 3.13; pytest 8.x & latest) + `uv build` & `twine check --strict dist/*`.
- `publish.yml`: matches `pytest-async-diag` (`release: types: [published]` and `workflow_dispatch`, `pypa/gh-action-pypi-publish@release/v1` with `id-token: write`, `environment: pypi`).

- [ ] **Step 3: Run final verification (`ruff`, `ty`, `pytest`, `uv build`)**

Run: `uv run ruff check src tests && uv run ruff format --check src tests && uvx ty check src && uv run pytest -v && uv build`
Expected: PASS.

- [ ] **Step 4: Commit**

```bash
git add README.md .github/workflows/ci.yml .github/workflows/publish.yml
git commit -m "docs: add README with badges and CI/publish workflows"
```
