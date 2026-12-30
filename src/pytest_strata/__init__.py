"""pytest-strata: Full-lifecycle pytest profiler and optimization advisor."""

from __future__ import annotations

from pytest_strata.collector import SessionClock, Span, SpanCollector, Stratum

__version__ = "1.0.1"
__all__ = [
    "SessionClock",
    "Span",
    "SpanCollector",
    "Stratum",
    "__version__",
]
