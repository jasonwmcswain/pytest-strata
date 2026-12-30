"""Pre-pytest CLI launcher (`pytest-strata`) capturing Phase 1 bootstrap timings."""

from __future__ import annotations

import sys
import time
from collections.abc import Sequence

import pytest

from pytest_strata.collector import SessionClock
from pytest_strata.import_tracer import ImportTracer
from pytest_strata.plugin import BootstrapContext, set_bootstrap_context


def main(argv: Sequence[str] | None = None) -> int:
    """Install ``ImportTracer`` and bootstrap timing before launching pytest."""
    args = list(sys.argv[1:] if argv is None else argv)
    clock = SessionClock.now()
    bootstrap_start_ns = time.perf_counter_ns()
    import_tracer = ImportTracer(min_duration_ns=500_000)
    import_tracer.set_trigger("bootstrap")
    import_tracer.install()

    set_bootstrap_context(
        BootstrapContext(
            clock=clock,
            start_ns=bootstrap_start_ns,
            import_tracer=import_tracer,
        )
    )
    try:
        exit_code = pytest.main(args)
        return int(exit_code)
    finally:
        import_tracer.uninstall()
        set_bootstrap_context(None)


if __name__ == "__main__":
    raise SystemExit(main())
