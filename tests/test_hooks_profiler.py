from __future__ import annotations

import time
from typing import Any

import pluggy
import pytest

from pytest_strata.hooks_profiler import HookProfiler, HookStats

hookspec = pluggy.HookspecMarker("strata_test")
hookimpl = pluggy.HookimplMarker("strata_test")


class _Spec:
    @hookspec
    def compute(self, value: int) -> list[int]:
        return []

    @hookspec(firstresult=True)
    def transform(self, value: int) -> int | None:
        return None


def test_regular_hook_timed_attributed_and_totals_aggregated() -> None:
    spans: list[tuple[str, str, int, int]] = []
    profiler = HookProfiler(on_hook_span=lambda p, h, s, e: spans.append((p, h, s, e)))
    pm = pluggy.PluginManager("strata_test")
    pm.add_hookspecs(_Spec)

    class AlphaPlugin:
        @hookimpl
        def compute(self, value: int) -> int:
            time.sleep(0.015)
            return value + 1

        @hookimpl
        def transform(self, value: int) -> int:
            time.sleep(0.005)
            return value * 2

    class BetaPlugin:
        @hookimpl
        def compute(self, value: int) -> int:
            time.sleep(0.005)
            return value + 10

    alpha = AlphaPlugin()
    beta = BetaPlugin()
    pm.register(alpha, name="alpha")
    pm.register(beta, name="beta")

    profiler.wrap_plugin(alpha, "alpha", pm)
    profiler.wrap_plugin(beta, "beta", pm)

    res_compute = pm.hook.compute(value=5)
    res_compute_2 = pm.hook.compute(value=7)
    res_transform = pm.hook.transform(value=6)

    assert sorted(res_compute) == [6, 15]
    assert sorted(res_compute_2) == [8, 17]
    assert res_transform == 12

    alpha_compute = profiler.stats[("alpha", "compute")]
    assert isinstance(alpha_compute, HookStats)
    assert alpha_compute.plugin_name == "alpha"
    assert alpha_compute.hook_name == "compute"
    assert alpha_compute.call_count == 2
    assert alpha_compute.total_ns >= 20_000_000
    assert alpha_compute.max_ns <= alpha_compute.total_ns
    assert alpha_compute.max_ns >= 10_000_000

    alpha_transform = profiler.stats[("alpha", "transform")]
    assert alpha_transform.call_count == 1
    assert alpha_transform.total_ns >= 2_000_000

    beta_compute = profiler.stats[("beta", "compute")]
    assert beta_compute.call_count == 2
    assert beta_compute.total_ns >= 5_000_000

    totals = profiler.plugin_totals()
    assert totals["alpha"] == alpha_compute.total_ns + alpha_transform.total_ns
    assert totals["beta"] == beta_compute.total_ns

    assert len(spans) == 5
    for plugin_name, hook_name, start_ns, end_ns in spans:
        assert isinstance(plugin_name, str)
        assert isinstance(hook_name, str)
        assert isinstance(start_ns, int)
        assert isinstance(end_ns, int)
        assert end_ns >= start_ns


def test_wrapper_and_hookwrapper_exclude_inner_execution() -> None:
    spans: list[tuple[str, str, int, int]] = []
    profiler = HookProfiler(on_hook_span=lambda p, h, s, e: spans.append((p, h, s, e)))
    pm = pluggy.PluginManager("strata_test")
    pm.add_hookspecs(_Spec)

    class InnerPlugin:
        @hookimpl
        def compute(self, value: int) -> int:
            time.sleep(0.030)
            return value + 1

    class NewWrapperPlugin:
        @hookimpl(wrapper=True)
        def compute(self, value: int) -> Any:
            time.sleep(0.002)
            res = yield
            time.sleep(0.002)
            return [x * 10 for x in res]

    class OldHookWrapperPlugin:
        @hookimpl(hookwrapper=True)
        def compute(self, value: int) -> Any:
            time.sleep(0.002)
            outcome = yield
            time.sleep(0.002)
            outcome.force_result([x + 3 for x in outcome.get_result()])

    inner = InnerPlugin()
    new_wrapper = NewWrapperPlugin()
    old_wrapper = OldHookWrapperPlugin()

    pm.register(inner, name="inner")
    pm.register(new_wrapper, name="new_wrapper")
    pm.register(old_wrapper, name="old_wrapper")

    profiler.wrap_plugin(inner, "inner", pm)
    profiler.wrap_plugin(new_wrapper, "new_wrapper", pm)
    profiler.wrap_plugin(old_wrapper, "old_wrapper", pm)

    result = pm.hook.compute(value=4)
    # Inner returns 5 -> new_wrapper produces [50] -> old_wrapper produces [53]
    assert result == [53]

    inner_stat = profiler.stats[("inner", "compute")]
    new_stat = profiler.stats[("new_wrapper", "compute")]
    old_stat = profiler.stats[("old_wrapper", "compute")]

    assert inner_stat.call_count == 1
    assert new_stat.call_count == 1
    assert old_stat.call_count == 1

    assert inner_stat.total_ns >= 20_000_000
    assert new_stat.total_ns < inner_stat.total_ns
    assert old_stat.total_ns < inner_stat.total_ns
    assert new_stat.total_ns >= 2_000_000
    assert old_stat.total_ns >= 2_000_000

    inner_spans = [s for s in spans if s[0] == "inner"]
    new_spans = [s for s in spans if s[0] == "new_wrapper"]
    old_spans = [s for s in spans if s[0] == "old_wrapper"]

    assert len(inner_spans) == 1
    assert len(new_spans) == 2
    assert len(old_spans) == 2

    inner_start, inner_end = inner_spans[0][2], inner_spans[0][3]
    # Wrapper pre-yield ends before inner starts, and post-yield starts after inner ends.
    assert new_spans[0][3] <= inner_start
    assert new_spans[1][2] >= inner_end
    assert old_spans[0][3] <= inner_start
    assert old_spans[1][2] >= inner_end


def test_wrapper_exception_propagates_via_gen_throw_and_records_timing() -> None:
    profiler = HookProfiler()
    pm = pluggy.PluginManager("strata_test")
    pm.add_hookspecs(_Spec)

    finally_ran = False

    class FailingInner:
        @hookimpl
        def compute(self, value: int) -> int:
            time.sleep(0.025)
            raise ValueError("inner boom")

    class PropagatingWrapper:
        @hookimpl(wrapper=True)
        def compute(self, value: int) -> Any:
            nonlocal finally_ran
            try:
                return (yield)
            finally:
                time.sleep(0.003)
                finally_ran = True

    class OldObservingWrapper:
        @hookimpl(hookwrapper=True)
        def compute(self, value: int) -> Any:
            outcome = yield
            time.sleep(0.002)
            assert outcome.excinfo is not None

    failing = FailingInner()
    prop_wrapper = PropagatingWrapper()
    old_wrapper = OldObservingWrapper()

    pm.register(failing, name="failing")
    pm.register(prop_wrapper, name="prop_wrapper")
    pm.register(old_wrapper, name="old_wrapper")

    profiler.wrap_plugin(failing, "failing", pm)
    profiler.wrap_plugin(prop_wrapper, "prop_wrapper", pm)
    profiler.wrap_plugin(old_wrapper, "old_wrapper", pm)

    with pytest.raises(ValueError, match="inner boom"):
        pm.hook.compute(value=1)

    assert finally_ran is True
    prop_stat = profiler.stats[("prop_wrapper", "compute")]
    old_stat = profiler.stats[("old_wrapper", "compute")]
    failing_stat = profiler.stats[("failing", "compute")]

    assert prop_stat.call_count == 1
    assert old_stat.call_count == 1
    assert failing_stat.call_count == 1
    assert prop_stat.total_ns >= 2_000_000
    assert prop_stat.total_ns < failing_stat.total_ns
    assert old_stat.total_ns >= 1_000_000
    assert old_stat.total_ns < failing_stat.total_ns


def test_wrapper_can_catch_inner_exception_and_return_fallback() -> None:
    profiler = HookProfiler()
    pm = pluggy.PluginManager("strata_test")
    pm.add_hookspecs(_Spec)

    class FailingInner:
        @hookimpl
        def transform(self, value: int) -> int:
            raise RuntimeError("recover me")

    class RecoveringWrapper:
        @hookimpl(wrapper=True)
        def transform(self, value: int) -> Any:
            try:
                return (yield)
            except RuntimeError:
                time.sleep(0.002)
                return value + 99

    failing = FailingInner()
    recover = RecoveringWrapper()
    pm.register(failing, name="failing")
    pm.register(recover, name="recover")
    profiler.wrap_plugin(failing, "failing", pm)
    profiler.wrap_plugin(recover, "recover", pm)

    assert pm.hook.transform(value=1) == 100
    assert profiler.stats[("recover", "transform")].call_count == 1
    assert profiler.stats[("recover", "transform")].total_ns >= 1_000_000


def test_excluded_plugins_and_idempotent_wrapping() -> None:
    spans: list[tuple[str, str, int, int]] = []
    profiler = HookProfiler(
        on_hook_span=lambda p, h, s, e: spans.append((p, h, s, e)),
        excluded_plugins={"strata", "ignored"},
    )
    pm = pluggy.PluginManager("strata_test")
    pm.add_hookspecs(_Spec)

    class StrataPlugin:
        @hookimpl
        def compute(self, value: int) -> int:
            return value + 1

    class IgnoredPlugin:
        @hookimpl
        def compute(self, value: int) -> int:
            return value + 2

    class MeasuredPlugin:
        @hookimpl
        def compute(self, value: int) -> int:
            return value + 3

    strata_p = StrataPlugin()
    ignored_p = IgnoredPlugin()
    measured_p = MeasuredPlugin()

    pm.register(strata_p, name="strata")
    pm.register(ignored_p, name="ignored")
    pm.register(measured_p, name="measured")

    profiler.wrap_plugin(strata_p, "strata", pm)
    profiler.wrap_plugin(ignored_p, "ignored", pm)

    profiler.wrap_plugin(measured_p, "measured", pm)
    callers = pm.get_hookcallers(measured_p)
    assert callers is not None
    wrapped_fn = callers[0].get_hookimpls()[0].function

    # Wrapping again must be a no-op.
    profiler.wrap_plugin(measured_p, "measured", pm)
    assert callers[0].get_hookimpls()[0].function is wrapped_fn

    results = pm.hook.compute(value=10)
    assert sorted(results) == [11, 12, 13]

    assert ("strata", "compute") not in profiler.stats
    assert ("ignored", "compute") not in profiler.stats
    assert profiler.stats[("measured", "compute")].call_count == 1
    assert len(spans) == 1
    assert spans[0][0] == "measured"


def test_default_excludes_strata_and_handles_unregistered_and_bad_wrapper() -> None:
    profiler = HookProfiler()
    pm = pluggy.PluginManager("strata_test")
    pm.add_hookspecs(_Spec)

    class StrataPlugin:
        @hookimpl
        def compute(self, value: int) -> int:
            return value

    class UnregisteredPlugin:
        @hookimpl
        def compute(self, value: int) -> int:
            return value

    class NoYieldWrapper:
        @hookimpl(wrapper=True)
        def compute(self, value: int) -> Any:
            if False:
                yield
            return []

    strata_p = StrataPlugin()
    unreg_p = UnregisteredPlugin()
    bad_p = NoYieldWrapper()

    pm.register(strata_p, name="strata")
    pm.register(bad_p, name="bad_wrapper")

    profiler.wrap_plugin(strata_p, "strata", pm)
    profiler.wrap_plugin(unreg_p, "unregistered", pm)
    profiler.wrap_plugin(bad_p, "bad_wrapper", pm)

    assert ("strata", "compute") not in profiler.stats
    assert ("unregistered", "compute") not in profiler.stats

    with pytest.raises(RuntimeError, match="did not yield"):
        pm.hook.compute(value=1)

    assert profiler.stats[("bad_wrapper", "compute")].call_count == 1


def test_wrapper_second_yield_raises_runtime_error_and_records_once() -> None:
    profiler = HookProfiler()
    pm = pluggy.PluginManager("strata_test")
    pm.add_hookspecs(_Spec)

    class InnerPlugin:
        @hookimpl
        def compute(self, value: int) -> int:
            return value + 1

    class DoubleYieldWrapper:
        @hookimpl(wrapper=True)
        def compute(self, value: int) -> Any:
            res = yield
            yield res
            return res

    inner = InnerPlugin()
    double_yield = DoubleYieldWrapper()
    pm.register(inner, name="inner")
    pm.register(double_yield, name="double_yield")
    profiler.wrap_plugin(inner, "inner", pm)
    profiler.wrap_plugin(double_yield, "double_yield", pm)

    with pytest.raises(RuntimeError, match="has second yield"):
        pm.hook.compute(value=1)

    assert profiler.stats[("double_yield", "compute")].call_count == 1
