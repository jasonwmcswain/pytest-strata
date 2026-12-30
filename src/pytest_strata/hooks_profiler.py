"""Per-plugin pluggy hook profiler with generator wrapper time exclusion."""

from __future__ import annotations

import functools
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from typing import Any, TypeAlias, cast

HookSpanCallback: TypeAlias = Callable[[str, str, int, int], None]


@dataclass(slots=True)
class HookStats:
    """Aggregated execution statistics for a ``(plugin_name, hook_name)`` pair."""

    plugin_name: str
    hook_name: str
    call_count: int = 0
    total_ns: int = 0
    max_ns: int = 0


class HookProfiler:
    """Wraps ``pluggy`` hook implementations to attribute latency per plugin."""

    def __init__(
        self,
        on_hook_span: HookSpanCallback | None = None,
        excluded_plugins: set[str] | None = None,
    ) -> None:
        self.on_hook_span: HookSpanCallback | None = on_hook_span
        self.excluded_plugins: set[str] = (
            set(excluded_plugins) if excluded_plugins is not None else {"strata"}
        )
        self.stats: dict[tuple[str, str], HookStats] = {}
        self._lock = threading.Lock()

    def wrap_plugin(self, plugin: Any, plugin_name: str, manager: Any) -> None:
        """Idempotently wrap all hook implementations belonging to ``plugin``."""
        if plugin is None or not plugin_name or plugin_name in self.excluded_plugins:
            return

        get_hookcallers = getattr(manager, "get_hookcallers", None)
        if callable(get_hookcallers):
            hookcallers = get_hookcallers(plugin)
        else:
            hook_ns = getattr(manager, "hook", None)
            hookcallers = list(hook_ns.__dict__.values()) if hook_ns is not None else None

        if not hookcallers:
            return

        for hookcaller in hookcallers:
            hook_name = str(getattr(hookcaller, "name", ""))
            if not hook_name:
                continue
            get_hookimpls = getattr(hookcaller, "get_hookimpls", None)
            if callable(get_hookimpls):
                hookimpls = get_hookimpls()
            else:
                hookimpls = getattr(hookcaller, "_hookimpls", ())

            for hookimpl in hookimpls:
                if getattr(hookimpl, "plugin", None) is not plugin:
                    continue
                with self._lock:
                    orig_fn = getattr(hookimpl, "function", None)
                    if not callable(orig_fn) or getattr(orig_fn, "_strata_hook_wrapped", False):
                        continue
                    is_wrapper = bool(
                        getattr(hookimpl, "hookwrapper", False)
                        or getattr(hookimpl, "wrapper", False)
                    )
                    if is_wrapper:
                        wrapped = self._make_wrapper_fn(orig_fn, plugin_name, hook_name)
                    else:
                        wrapped = self._make_regular_fn(orig_fn, plugin_name, hook_name)
                    hookimpl.function = wrapped

    def plugin_totals(self) -> dict[str, int]:
        """Return total hook execution nanoseconds aggregated by ``plugin_name``."""
        totals: dict[str, int] = {}
        with self._lock:
            for (plugin_name, _hook_name), stat in self.stats.items():
                totals[plugin_name] = totals.get(plugin_name, 0) + stat.total_ns
        return totals

    def _record_call(self, plugin_name: str, hook_name: str, duration_ns: int) -> None:
        key = (plugin_name, hook_name)
        with self._lock:
            stat = self.stats.get(key)
            if stat is None:
                stat = HookStats(plugin_name=plugin_name, hook_name=hook_name)
                self.stats[key] = stat
            stat.call_count += 1
            stat.total_ns += duration_ns
            if duration_ns > stat.max_ns:
                stat.max_ns = duration_ns

    def _make_regular_fn(
        self,
        orig_fn: Callable[..., Any],
        plugin_name: str,
        hook_name: str,
    ) -> Callable[..., Any]:
        @functools.wraps(orig_fn)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            start_ns = time.perf_counter_ns()
            try:
                return orig_fn(*args, **kwargs)
            finally:
                end_ns = time.perf_counter_ns()
                elapsed_ns = max(0, end_ns - start_ns)
                self._record_call(plugin_name, hook_name, elapsed_ns)
                if self.on_hook_span is not None:
                    self.on_hook_span(plugin_name, hook_name, start_ns, end_ns)

        cast(Any, wrapped)._strata_hook_wrapped = True
        return wrapped

    def _make_wrapper_fn(
        self,
        orig_fn: Callable[..., Any],
        plugin_name: str,
        hook_name: str,
    ) -> Callable[..., Generator[Any, Any, Any]]:
        @functools.wraps(orig_fn)
        def wrapped(*args: Any, **kwargs: Any) -> Generator[Any, Any, Any]:
            pre_start = time.perf_counter_ns()
            inner_gen: Any = None
            first_yield: Any = None
            yielded = False
            try:
                inner_gen = orig_fn(*args, **kwargs)
                first_yield = next(inner_gen)
                yielded = True
            except StopIteration as si:
                return si.value
            finally:
                pre_end = time.perf_counter_ns()
                pre_ns = max(0, pre_end - pre_start)
                if not yielded:
                    self._record_call(plugin_name, hook_name, pre_ns)
                if self.on_hook_span is not None:
                    self.on_hook_span(plugin_name, hook_name, pre_start, pre_end)

            total_ns = pre_ns
            call_recorded = False
            current_yield = first_yield
            while True:
                try:
                    sent = yield current_yield
                except GeneratorExit:
                    close_start = time.perf_counter_ns()
                    try:
                        close_fn = getattr(inner_gen, "close", None)
                        if callable(close_fn):
                            close_fn()
                    finally:
                        close_end = time.perf_counter_ns()
                        close_ns = max(0, close_end - close_start)
                        total_ns += close_ns
                        if not call_recorded:
                            self._record_call(plugin_name, hook_name, total_ns)
                            call_recorded = True
                        if self.on_hook_span is not None:
                            self.on_hook_span(plugin_name, hook_name, close_start, close_end)
                    return
                except BaseException as exc:
                    post_start = time.perf_counter_ns()
                    try:
                        current_yield = inner_gen.throw(exc)
                    except StopIteration as si:
                        return si.value
                    finally:
                        post_end = time.perf_counter_ns()
                        post_ns = max(0, post_end - post_start)
                        total_ns += post_ns
                        if not call_recorded:
                            self._record_call(plugin_name, hook_name, total_ns)
                            call_recorded = True
                        if self.on_hook_span is not None:
                            self.on_hook_span(plugin_name, hook_name, post_start, post_end)
                else:
                    post_start = time.perf_counter_ns()
                    try:
                        current_yield = inner_gen.send(sent)
                    except StopIteration as si:
                        return si.value
                    finally:
                        post_end = time.perf_counter_ns()
                        post_ns = max(0, post_end - post_start)
                        total_ns += post_ns
                        if not call_recorded:
                            self._record_call(plugin_name, hook_name, total_ns)
                            call_recorded = True
                        if self.on_hook_span is not None:
                            self.on_hook_span(plugin_name, hook_name, post_start, post_end)

        cast(Any, wrapped)._strata_hook_wrapped = True
        return wrapped
