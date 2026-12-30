"""Fixture dependency graph, nested setup, and teardown timing tracker."""

from __future__ import annotations

import functools
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeAlias, cast

TeardownCallback: TypeAlias = Callable[["FixtureStats", int, int], None]


@dataclass(slots=True)
class FixtureStats:
    """Aggregated setup, teardown, dependency, and scope-bucket stats for a fixture."""

    name: str
    scope: str
    location: str
    dependencies: tuple[str, ...]
    setup_count: int = 0
    teardown_count: int = 0
    total_setup_exclusive_ns: int = 0
    total_setup_inclusive_ns: int = 0
    total_teardown_ns: int = 0
    seen_modules: set[str] = field(default_factory=set)
    seen_classes: set[str] = field(default_factory=set)


@dataclass(slots=True)
class _ActiveSetup:
    """In-flight fixture setup stack frame for subtracting nested dependency setups."""

    start_ns: int
    child_ns: int = 0


class FixtureGraphTracker:
    """Tracks fixture dependencies, nested setup timings, and ``FixtureDef.finish`` teardowns."""

    def __init__(
        self,
        on_teardown_complete: TeardownCallback | None = None,
    ) -> None:
        self.on_teardown_complete: TeardownCallback | None = on_teardown_complete
        self.stats: dict[tuple[str, str], FixtureStats] = {}
        self.scope_by_name: dict[str, str] = {}
        self._local = threading.local()
        self._lock = threading.Lock()

    @property
    def _stack(self) -> list[_ActiveSetup]:
        """Return the active fixture setup stack for the current thread."""
        stack: list[_ActiveSetup] | None = getattr(self._local, "stack", None)
        if stack is None:
            stack = []
            self._local.stack = stack
        return stack

    def record_fixture_meta(
        self,
        name: str,
        scope: str,
        location: str,
        argnames: tuple[str, ...],
    ) -> FixtureStats:
        """Register or return the ``FixtureStats`` record for ``(name, location)``."""
        key = (name, location)
        with self._lock:
            stat = self.stats.get(key)
            if stat is None:
                stat = FixtureStats(
                    name=name,
                    scope=scope,
                    location=location,
                    dependencies=tuple(argnames),
                )
                self.stats[key] = stat
            self.scope_by_name[name] = scope
            return stat

    def enter_setup(self) -> int:
        """Push a setup frame onto the thread-local stack and return its start timestamp."""
        start_ns = time.perf_counter_ns()
        self._stack.append(_ActiveSetup(start_ns=start_ns))
        return start_ns

    def exit_setup(
        self,
        stat: FixtureStats,
        start_ns: int,
        module_id: str,
        class_id: str | None,
    ) -> tuple[int, int]:
        """Pop the active setup frame and return ``(inclusive_ns, exclusive_ns)``."""
        end_ns = time.perf_counter_ns()
        stack = self._stack
        child_ns = 0
        if stack and stack[-1].start_ns == start_ns:
            child_ns = stack.pop().child_ns
        else:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx].start_ns == start_ns:
                    child_ns = stack.pop(idx).child_ns
                    break

        inclusive_ns = max(0, end_ns - start_ns)
        exclusive_ns = max(0, inclusive_ns - child_ns)
        if stack:
            stack[-1].child_ns += inclusive_ns

        with self._lock:
            stat.setup_count += 1
            stat.total_setup_inclusive_ns += inclusive_ns
            stat.total_setup_exclusive_ns += exclusive_ns
            if module_id:
                stat.seen_modules.add(module_id)
            if class_id:
                stat.seen_classes.add(class_id)

        return (inclusive_ns, exclusive_ns)

    def wrap_fixturedef_finish(self, fixturedef: Any, stat: FixtureStats) -> None:
        """Idempotently wrap ``fixturedef.finish`` to record teardown timing."""
        with self._lock:
            if getattr(fixturedef, "_strata_finish_wrapped", False):
                return
            orig_finish = getattr(fixturedef, "finish", None)
            if not callable(orig_finish) or getattr(orig_finish, "_strata_finish_wrapped", False):
                return

            @functools.wraps(orig_finish)
            def wrapped_finish(*args: Any, **kwargs: Any) -> Any:
                start_ns = time.perf_counter_ns()
                try:
                    return orig_finish(*args, **kwargs)
                finally:
                    end_ns = time.perf_counter_ns()
                    elapsed_ns = max(0, end_ns - start_ns)
                    with self._lock:
                        stat.teardown_count += 1
                        stat.total_teardown_ns += elapsed_ns
                    if self.on_teardown_complete is not None:
                        self.on_teardown_complete(stat, start_ns, end_ns)

            cast(Any, wrapped_finish)._strata_finish_wrapped = True
            fixturedef.finish = wrapped_finish
            try:
                fixturedef._strata_finish_wrapped = True
            except AttributeError:
                pass
