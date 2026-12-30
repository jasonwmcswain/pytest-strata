# pytest-strata

[![CI](https://github.com/jasonwmcswain/pytest-strata/actions/workflows/ci.yml/badge.svg)](https://github.com/jasonwmcswain/pytest-strata/actions/workflows/ci.yml)
[![Publish to PyPI](https://github.com/jasonwmcswain/pytest-strata/actions/workflows/publish.yml/badge.svg)](https://github.com/jasonwmcswain/pytest-strata/actions/workflows/publish.yml)
[![PyPI](https://img.shields.io/pypi/v/pytest-strata)](https://pypi.org/project/pytest-strata/)
[![Python Versions](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue)](https://pypi.org/project/pytest-strata/)
[![Pytest Compatibility](https://img.shields.io/badge/pytest-%3E%3D8.0%20(8%20%26%209%2B)-0A9EDC)](https://docs.pytest.org/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
<!-- METRICS-BADGES:START -->
![Coverage](https://img.shields.io/badge/coverage-71%25-yellowgreen)
![Pass Rate](https://img.shields.io/badge/pass%20rate-100%25-brightgreen)
![Tests](https://img.shields.io/badge/tests-60%20passed-brightgreen)
<!-- METRICS-BADGES:END -->
[![Type Check](https://img.shields.io/badge/type%20check-ty--strict-blue)](https://docs.astral.sh/ty/)
[![Code Style & Security](https://img.shields.io/badge/code%20style%20%26%20security-ruff--lint%20%2B%20bandit-purple)](pyproject.toml)
[![Typing](https://img.shields.io/badge/typing-PEP%20561-blue)](src/pytest_strata/py.typed)
[![Runtime Dependencies](https://img.shields.io/badge/runtime%20deps-pytest%20only-brightgreen)](pyproject.toml)
[![Parallelism](https://img.shields.io/badge/parallelism-pytest--xdist%20compatible-blue)](https://pytest-xdist.readthedocs.io/)

`pytest-strata` is a full-lifecycle pytest profiler and optimization advisor. Instead of high-overhead sampling (`cProfile` / `sys.setprofile`), it instruments pytest's exact lifecycle boundaries with nanosecond monotonic timers (`time.perf_counter_ns()`), attributes startup and execution latency across every layer, exports Chrome/Perfetto, Speedscope, and CI JSON artifacts, and emits quantified optimization recommendations (`STR001`–`STR005`).

## Installation

```bash
uv add --dev pytest-strata
```

or with `pip`:

```bash
pip install pytest-strata
```

## Quick Start

Run directly with pytest's `--strata` flag (zero-config plugin mode):

```bash
pytest --strata
```

Or use the pre-pytest bootstrap launcher to also capture Phase 1 entry-point discovery and plugin imports before `pytest_configure`:

```bash
pytest-strata
```

Artifacts are written to `.pytest_strata/` by default:

- `strata.perfetto.json` — Open in [ui.perfetto.dev](https://ui.perfetto.dev/) or `chrome://tracing`
- `strata.speedscope.json` — Open in [speedscope.app](https://www.speedscope.app/)
- `strata.summary.json` — Machine-readable CI report for baseline diffs and regression gates

## The Four Lifecycle Strata

| Stratum | Measured Events | Primary Bottlenecks Exposed |
|---|---|---|
| **1. Bootstrap & Plugins** (`bootstrap`) | Entry-point discovery, plugin module imports, `pytest_load_initial_conftests`, `pytest_configure`, `pytest_sessionstart` | Slow transitive plugins, eager SDK initialization, heavy root `conftest.py` files |
| **2. Collection & Imports** (`collection`, `import`) | `pytest_collect_file`, `pytest_pycollect_makemodule`, transitive import trees, `pytest_generate_tests`, `pytest_collection_modifyitems` | Heavy top-level imports, expensive parametrization, deselected-test import waste |
| **3. Fixture Graph** (`fixture`) | Per-fixture setup and teardown (exclusive & inclusive time), cache reuse, dependency DAGs | Narrowly scoped expensive fixtures, slow teardowns, redundant `pytest-xdist` setups |
| **4. Execution & Hook Tax** (`test`, `hook`) | Test setup/call/teardown spans and per-plugin `pluggy` hook execution time across all phases | Per-test plugin overhead, wrapper hook tax, `pytest-xdist` worker stragglers |

## Optimization Rules (`STR001`–`STR005`)

| Rule | Focus | What It Detects |
|---|---|---|
| `STR001` | **Fixture Scope Widening** | Function/class fixtures called repeatedly whose transitive dependency DAG allows widening to `module` or `session` (or flags narrower blockers as needing refactor) |
| `STR002` | **Heavy Collection Imports** | Slow module imports triggered during collection (`>= strata_import_threshold_ms`), attributed to the triggering test file and flagged if tests were deselected |
| `STR003` | **Plugin Hook Tax** | Plugins consuming `> 5%` of wall time or `> 1.0 s` across `pluggy` hook invocations, highlighting the hottest hooks and `-p no:<plugin>` candidates |
| `STR004` | **Parametrization & Deselection Waste** | Slow `pytest_generate_tests` hooks (`> 200 ms`) or files with costly collection/imports (`> 100 ms`) that execute zero tests after deselection |
| `STR005` | **Teardown Asymmetry** | Fixtures where teardown accounts for `> 60%` of total fixture lifecycle time and `> 500 ms` cumulatively |

## Configuration

### CLI Options

| Flag | Description |
|---|---|
| `--strata` | Enable `pytest-strata` lifecycle profiling |
| `--strata-format <formats>` | Comma-separated output formats (`perfetto,speedscope,json`) |
| `--strata-out <dir>` | Output directory for trace and report artifacts (default: `.pytest_strata`) |
| `--strata-compare <path>` | Path to baseline `strata.summary.json` for regression comparison |
| `--strata-fail-regression <pct>` | Fail the run if wall time regresses by more than `<pct>` percent |
| `--strata-no-hooks` | Disable per-plugin `pluggy` hook profiling |

### `pyproject.toml` INI Options

```toml
[tool.pytest.ini_options]
strata_enabled = false
strata_out_dir = ".pytest_strata"
strata_formats = ["perfetto", "speedscope", "json"]
strata_min_span_ms = "0.5"
strata_import_threshold_ms = "50.0"
strata_hook_profiling = true
strata_advisor_top = "8"
```

### `pytest-xdist` & CI Regression Gates

When running with `pytest -n auto --strata`, each worker records spans and stats into an isolated NDJSON trace file and sends summary metadata back to the controller, which aligns worker clocks and merges everything into unified Perfetto/Speedscope/JSON artifacts.

Use `--strata-compare` and `--strata-fail-regression` in CI to catch startup or suite regressions against a saved baseline:

```bash
pytest --strata --strata-compare baseline/strata.summary.json --strata-fail-regression 15
```

## Sample Terminal Output

```text
======================= pytest-strata: Lifecycle Profile =======================
Wall time: 1089.68 ms | Collected: 60 | Executed: 60 | Workers: master

Phase Breakdown:
  Phase         Duration (ms)   % Wall    Spans
  bootstrap              2.16     0.2%        3
  collection             0.51     0.1%        1
  import                62.27     5.7%       40
  fixture                3.02     0.3%        4
  hook                4112.03   377.4%      155
  test                 986.37    90.5%       45

Top Optimization Recommendations:
  [STR003] Reduce hook overhead from plugin 'runner' (2063.3 ms) (est. savings: ~2063.3 ms)
    Plugin 'runner' spent 2063.3 ms (189.3% of wall time) across 613 hook invocations. Hottest hooks: pytest_runtest_protocol (1037.2 ms / 60x), pytest_runtest_call (976.8 ms / 60x), pytest_make_collect_report (29.0 ms / 12x). Evaluate disabling when unneeded via '-p no:runner'.

Artifacts written:
  .pytest_strata/strata.perfetto.json
  .pytest_strata/strata.speedscope.json
  .pytest_strata/strata.summary.json
```
