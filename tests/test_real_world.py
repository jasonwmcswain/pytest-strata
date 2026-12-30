from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

pytest_plugins = ["pytester"]


def test_ini_configuration_enables_strata_without_cli_flag(pytester: pytest.Pytester) -> None:
    pytester.makepyprojecttoml(
        """
        [tool.pytest.ini_options]
        strata_enabled = true
        strata_out_dir = "custom_ini_strata"
        strata_formats = ["json"]
        strata_min_span_ms = "0.0"
        strata_import_threshold_ms = "10.0"
        strata_hook_profiling = true
        strata_advisor_top = "5"
        """
    )
    pytester.makepyfile(
        test_sample="""
        def test_ok():
            assert 1 + 1 == 2
        """
    )

    result = pytester.runpytest()
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*pytest-strata: Lifecycle Profile*"])

    out_dir = pytester.path / "custom_ini_strata"
    summaries = list(out_dir.glob("*.summary.json"))
    assert len(summaries) == 1
    assert not list(out_dir.glob("*.perfetto.json"))
    assert not list(out_dir.glob("*.speedscope.json"))


def test_end_to_end_slow_fixture_and_teardown_trigger_str001_and_str005(
    pytester: pytest.Pytester,
) -> None:
    pytester.makepyfile(
        test_fixtures="""
        import time
        import pytest

        @pytest.fixture
        def seeded_db():
            time.sleep(0.09)
            return {"ok": True}

        @pytest.fixture
        def slow_cleanup():
            yield "conn"
            time.sleep(0.28)

        @pytest.mark.parametrize("i", [1, 2, 3, 4])
        def test_uses_seeded_db(seeded_db, i):
            assert seeded_db["ok"]

        @pytest.mark.parametrize("j", [1, 2])
        def test_uses_slow_cleanup(slow_cleanup, j):
            assert slow_cleanup == "conn"
        """
    )

    out_dir = pytester.path / "out_fixtures"
    result = pytester.runpytest("--strata", "--strata-format=json", f"--strata-out={out_dir}")
    assert result.ret == 0
    stdout_text = result.stdout.str()
    assert "Top Optimization Recommendations:" in stdout_text
    assert "[STR001]" in stdout_text and "seeded_db" in stdout_text
    assert "[STR005]" in stdout_text and "slow_cleanup" in stdout_text

    summary = json.loads(next(out_dir.glob("*.summary.json")).read_text(encoding="utf-8"))
    codes = {rec["code"] for rec in summary["recommendations"]}
    assert "STR001" in codes
    assert "STR005" in codes


def test_end_to_end_heavy_import_and_deselected_file_trigger_str002_and_str004(
    pytester: pytest.Pytester,
) -> None:
    pytester.makepyfile(
        heavy_child="""
        import time
        time.sleep(0.08)
        VALUE = 42
        """,
        heavy_parent="""
        import time
        import heavy_child
        time.sleep(0.04)
        ANSWER = heavy_child.VALUE
        """,
        test_fast="""
        def test_fast_only():
            assert True
        """,
        test_heavy="""
        import heavy_parent

        def test_heavy_unused():
            assert heavy_parent.ANSWER == 42
        """,
    )

    out_dir = pytester.path / "out_imports"
    result = pytester.runpytest(
        "-k",
        "test_fast_only",
        "--strata",
        "--strata-format=json",
        f"--strata-out={out_dir}",
    )
    assert result.ret == 0
    stdout_text = result.stdout.str()
    assert "[STR002]" in stdout_text
    assert "[STR004]" in stdout_text

    summary = json.loads(next(out_dir.glob("*.summary.json")).read_text(encoding="utf-8"))
    codes = {rec["code"] for rec in summary["recommendations"]}
    assert "STR002" in codes
    assert "STR004" in codes


def test_fail_regression_percent_suffix_and_invalid_value(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        test_work="""
        import time

        def test_sleep():
            time.sleep(0.02)
        """
    )
    baseline_path = pytester.path / "tiny_baseline.json"
    baseline_path.write_text(
        json.dumps(
            {
                "wall_time_ns": 1_000_000,  # 1 ms -> guaranteed >15% regression
                "phases": {},
                "imports": [],
                "fixtures": [],
                "hooks": [],
            }
        ),
        encoding="utf-8",
    )

    out_dir = pytester.path / "out_reg"
    fail_res = pytester.runpytest(
        "--strata",
        "--strata-format=json",
        f"--strata-out={out_dir}",
        f"--strata-compare={baseline_path}",
        "--strata-fail-regression=15%",
    )
    assert fail_res.ret != 0
    assert "Baseline comparison [FAILED]:" in fail_res.stdout.str()

    bad_res = pytester.runpytest(
        "--strata",
        "--strata-fail-regression=not-a-number",
    )
    assert bad_res.ret == 4  # pytest.ExitCode.USAGE_ERROR


def test_cli_end_to_end_subprocess(tmp_path: Path) -> None:
    test_file = tmp_path / "test_subproc.py"
    test_file.write_text("def test_pass():\n    assert True\n", encoding="utf-8")
    out_dir = tmp_path / "strata_out"

    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-c",
            "import sys; from pytest_strata.cli import main; sys.exit(main())",
            str(test_file),
            "-q",
            "--strata-format=json",
            f"--strata-out={out_dir}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    summaries = list(out_dir.glob("*.summary.json"))
    assert len(summaries) == 1
    summary = json.loads(summaries[0].read_text(encoding="utf-8"))
    assert summary["executed"] == 1
    assert summary["collected"] == 1
