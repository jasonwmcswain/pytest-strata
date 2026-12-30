"""Tests for the pytest-strata CLI launcher (`pytest_strata.cli`)."""

from __future__ import annotations

import json
from pathlib import Path

from pytest_strata import cli


def test_cli_version_exits_zero(capsys: object) -> None:
    """`cli.main(['--version'])` runs cleanly and returns exit code 0."""
    exit_code = cli.main(["--version"])
    assert exit_code == 0


def test_cli_records_phase1_bootstrap_spans(tmp_path: Path) -> None:
    """`cli.main(['-q', ...])` installs ImportTracer and records Phase 1 bootstrap spans."""
    test_file = tmp_path / "test_cli_sample.py"
    test_file.write_text(
        "def test_cli_ok():\n    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "cli_out"

    exit_code = cli.main(
        [
            "-q",
            str(test_file),
            "--strata-format=json",
            f"--strata-out={out_dir}",
        ]
    )
    assert exit_code == 0

    summary_path = out_dir / "strata.summary.json"
    assert summary_path.is_file()
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["executed"] == 1
    assert summary["phases"]["bootstrap"]["span_count"] >= 1
