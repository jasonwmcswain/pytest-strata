"""Integration tests for the pytest-strata pytest plugin."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]


def test_strata_flag_generates_default_artifacts_and_summary(pytester: pytest.Pytester) -> None:
    """`pytest --strata` writes all three default artifacts and prints the summary."""
    pytester.makepyfile(
        test_sample="""
        import pytest

        @pytest.fixture
        def sample_fix():
            return 42

        def test_ok(sample_fix):
            assert sample_fix == 42
        """
    )

    result = pytester.runpytest("--strata")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*pytest-strata: Lifecycle Profile*"])

    out_dir = pytester.path / ".pytest_strata"
    assert (out_dir / "strata.perfetto.json").is_file()
    assert (out_dir / "strata.speedscope.json").is_file()
    assert (out_dir / "strata.summary.json").is_file()

    summary = json.loads((out_dir / "strata.summary.json").read_text(encoding="utf-8"))
    assert summary["collected"] == 1
    assert summary["executed"] == 1
    assert "phases" in summary
    assert set(summary["phases"]) >= {
        "bootstrap",
        "collection",
        "import",
        "fixture",
        "hook",
        "test",
    }


def test_strata_format_json_and_custom_out_dir(pytester: pytest.Pytester, tmp_path: Path) -> None:
    """`--strata-format=json --strata-out=<custom>` writes only JSON to `<custom>`."""
    pytester.makepyfile(
        test_one="""
        def test_pass():
            assert True
        """
    )
    custom_out = tmp_path / "custom_strata_out"

    result = pytester.runpytest(
        "--strata",
        "--strata-format=json",
        f"--strata-out={custom_out}",
    )
    assert result.ret == 0
    assert (custom_out / "strata.summary.json").is_file()
    assert not (custom_out / "strata.perfetto.json").exists()
    assert not (custom_out / "strata.speedscope.json").exists()
    assert not (pytester.path / ".pytest_strata").exists()


def test_strata_compare_and_fail_regression(pytester: pytest.Pytester, tmp_path: Path) -> None:
    """`--strata-compare` + `--strata-fail-regression` fails when regression exceeds threshold."""
    pytester.makepyfile(
        test_slow="""
        import time

        def test_sleep():
            time.sleep(0.05)
            assert True
        """
    )
    baseline_path = tmp_path / "baseline.summary.json"
    baseline_path.write_text(
        json.dumps(
            {
                "version": "0.1.0",
                "wall_time_ns": 1_000_000,
                "phases": {
                    "test": {"duration_ns": 500_000},
                },
            }
        ),
        encoding="utf-8",
    )

    result = pytester.runpytest(
        "--strata",
        "--strata-format=json",
        f"--strata-compare={baseline_path}",
        "--strata-fail-regression=10.0",
    )
    assert result.ret != 0
    summary = json.loads(
        (pytester.path / ".pytest_strata" / "strata.summary.json").read_text(encoding="utf-8")
    )
    assert summary["comparison"]["regressed"] is True
    assert summary["comparison"]["failed"] is True


def test_strata_compare_missing_baseline_is_graceful(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    """Missing baseline file prints a warning without crashing."""
    pytester.makepyfile(
        test_ok="""
        def test_pass():
            assert True
        """
    )
    missing = tmp_path / "does_not_exist.json"
    result = pytester.runpytest("--strata", f"--strata-compare={missing}")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*baseline*"])


def test_strata_no_hooks_disables_hook_profiling(pytester: pytest.Pytester) -> None:
    """`--strata-no-hooks` disables per-plugin pluggy hook wrapping."""
    pytester.makepyfile(
        test_hooks="""
        def test_ok():
            assert 1 + 1 == 2
        """
    )

    result = pytester.runpytest("--strata", "--strata-no-hooks", "--strata-format=json")
    assert result.ret == 0

    summary = json.loads(
        (pytester.path / ".pytest_strata" / "strata.summary.json").read_text(encoding="utf-8")
    )
    assert summary["hooks"] == []
    assert summary["phases"]["hook"]["span_count"] == 0


def test_strata_xdist_merges_worker_traces(pytester: pytest.Pytester) -> None:
    """`pytest -n 2 --strata` merges worker traces without error."""
    pytest.importorskip("xdist")
    pytester.makepyfile(
        test_parallel="""
        def test_a():
            assert True

        def test_b():
            assert True

        def test_c():
            assert True

        def test_d():
            assert True
        """
    )

    result = pytester.runpytest("-n", "2", "--strata")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*pytest-strata: Lifecycle Profile*"])

    out_dir = pytester.path / ".pytest_strata"
    summary = json.loads((out_dir / "strata.summary.json").read_text(encoding="utf-8"))
    assert summary["executed"] == 4
    assert any(w.startswith("gw") for w in summary["workers"])
