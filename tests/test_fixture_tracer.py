from __future__ import annotations

import time
from typing import Any

import pytest

from pytest_strata.fixture_tracer import FixtureGraphTracker, FixtureStats


class _FakeFixtureDef:
    def __init__(self, delay_s: float = 0.0, error: Exception | None = None) -> None:
        self.delay_s = delay_s
        self.error = error
        self.calls: list[Any] = []

    def finish(self, request: Any = None) -> str:
        self.calls.append(request)
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        return "finished"


def test_record_fixture_meta_registers_and_reuses_stats() -> None:
    tracker = FixtureGraphTracker()

    stat_a = tracker.record_fixture_meta(
        name="db_session",
        scope="function",
        location="tests/conftest.py:12",
        argnames=("tmp_path",),
    )
    assert isinstance(stat_a, FixtureStats)
    assert stat_a.name == "db_session"
    assert stat_a.scope == "function"
    assert stat_a.location == "tests/conftest.py:12"
    assert stat_a.dependencies == ("tmp_path",)
    assert tracker.scope_by_name["db_session"] == "function"
    assert tracker.stats[("db_session", "tests/conftest.py:12")] is stat_a

    # Re-recording the same (name, location) must return the existing FixtureStats object.
    stat_a.setup_count = 3
    stat_a_again = tracker.record_fixture_meta(
        name="db_session",
        scope="function",
        location="tests/conftest.py:12",
        argnames=("tmp_path",),
    )
    assert stat_a_again is stat_a
    assert stat_a_again.setup_count == 3

    # Same name in a different location gets its own entry.
    stat_b = tracker.record_fixture_meta(
        name="db_session",
        scope="module",
        location="tests/sub/conftest.py:5",
        argnames=(),
    )
    assert stat_b is not stat_a
    assert len(tracker.stats) == 2


def test_nested_fixture_setup_excludes_child_inclusive_ns() -> None:
    tracker = FixtureGraphTracker()
    db_stat = tracker.record_fixture_meta(
        name="db_session",
        scope="function",
        location="tests/conftest.py:10",
        argnames=(),
    )
    api_stat = tracker.record_fixture_meta(
        name="api_client",
        scope="function",
        location="tests/conftest.py:20",
        argnames=("db_session",),
    )

    api_start = tracker.enter_setup()
    time.sleep(0.002)

    db_start = tracker.enter_setup()
    time.sleep(0.025)
    db_inclusive_ns, db_exclusive_ns = tracker.exit_setup(
        db_stat,
        db_start,
        module_id="tests/test_api.py",
        class_id=None,
    )

    time.sleep(0.002)
    api_inclusive_ns, api_exclusive_ns = tracker.exit_setup(
        api_stat,
        api_start,
        module_id="tests/test_api.py",
        class_id=None,
    )

    assert isinstance(db_inclusive_ns, int)
    assert isinstance(db_exclusive_ns, int)
    assert isinstance(api_inclusive_ns, int)
    assert isinstance(api_exclusive_ns, int)

    assert db_inclusive_ns >= 15_000_000
    assert db_exclusive_ns == db_inclusive_ns

    assert api_inclusive_ns >= db_inclusive_ns
    assert api_exclusive_ns <= api_inclusive_ns - db_inclusive_ns
    assert api_exclusive_ns < db_inclusive_ns
    assert api_exclusive_ns >= 0

    assert db_stat.setup_count == 1
    assert db_stat.total_setup_inclusive_ns == db_inclusive_ns
    assert db_stat.total_setup_exclusive_ns == db_exclusive_ns

    assert api_stat.setup_count == 1
    assert api_stat.total_setup_inclusive_ns == api_inclusive_ns
    assert api_stat.total_setup_exclusive_ns == api_exclusive_ns


def test_seen_modules_and_seen_classes_track_distinct_buckets() -> None:
    tracker = FixtureGraphTracker()
    stat = tracker.record_fixture_meta(
        name="client",
        scope="function",
        location="tests/conftest.py:1",
        argnames=(),
    )

    buckets = [
        ("tests/test_a.py", None),
        ("tests/test_a.py", "tests/test_a.py::TestAlpha"),
        ("tests/test_a.py", "tests/test_a.py::TestAlpha"),
        ("tests/test_a.py", "tests/test_a.py::TestBeta"),
        ("tests/test_b.py", ""),
    ]
    for module_id, class_id in buckets:
        start_ns = tracker.enter_setup()
        tracker.exit_setup(stat, start_ns, module_id=module_id, class_id=class_id)

    assert stat.setup_count == 5
    assert stat.seen_modules == {"tests/test_a.py", "tests/test_b.py"}
    assert stat.seen_classes == {
        "tests/test_a.py::TestAlpha",
        "tests/test_a.py::TestBeta",
    }


def test_wrap_fixturedef_finish_is_idempotent_and_records_teardown() -> None:
    tracker = FixtureGraphTracker()
    stat = tracker.record_fixture_meta(
        name="resource",
        scope="function",
        location="tests/conftest.py:30",
        argnames=(),
    )
    fdef = _FakeFixtureDef(delay_s=0.012)

    tracker.wrap_fixturedef_finish(fdef, stat)
    wrapped_once = fdef.finish
    assert getattr(fdef, "_strata_finish_wrapped", False) is True

    # Wrapping a second time must be a no-op.
    tracker.wrap_fixturedef_finish(fdef, stat)
    assert fdef.finish is wrapped_once

    res1 = fdef.finish("req-1")
    res2 = fdef.finish("req-2")

    assert res1 == "finished"
    assert res2 == "finished"
    assert fdef.calls == ["req-1", "req-2"]
    assert stat.teardown_count == 2
    assert stat.total_teardown_ns >= 15_000_000


def test_wrap_fixturedef_finish_records_teardown_when_orig_raises() -> None:
    events: list[tuple[str, int, int]] = []
    tracker = FixtureGraphTracker(
        on_teardown_complete=lambda stat, start_ns, end_ns: events.append(
            (stat.name, start_ns, end_ns)
        ),
    )
    stat = tracker.record_fixture_meta(
        name="broken_teardown",
        scope="function",
        location="tests/conftest.py:45",
        argnames=(),
    )
    fdef = _FakeFixtureDef(delay_s=0.010, error=RuntimeError("teardown failed"))
    tracker.wrap_fixturedef_finish(fdef, stat)

    with pytest.raises(RuntimeError, match="teardown failed"):
        fdef.finish("req-err")

    assert stat.teardown_count == 1
    assert stat.total_teardown_ns >= 5_000_000
    assert len(events) == 1
    assert events[0][0] == "broken_teardown"
    assert events[0][2] >= events[0][1]


def test_setup_stack_recovers_after_exception_in_nested_setup() -> None:
    tracker = FixtureGraphTracker()
    parent_stat = tracker.record_fixture_meta(
        name="parent_fix",
        scope="function",
        location="tests/conftest.py:55",
        argnames=("child_fix",),
    )
    child_stat = tracker.record_fixture_meta(
        name="child_fix",
        scope="function",
        location="tests/conftest.py:60",
        argnames=(),
    )

    with pytest.raises(ValueError, match="boom"):
        parent_start = tracker.enter_setup()
        try:
            child_start = tracker.enter_setup()
            try:
                time.sleep(0.010)
                raise ValueError("boom")
            finally:
                tracker.exit_setup(child_stat, child_start, "tests/test_err.py", None)
        finally:
            tracker.exit_setup(parent_stat, parent_start, "tests/test_err.py", None)

    assert tracker._stack == []
    assert child_stat.setup_count == 1
    assert parent_stat.setup_count == 1
    assert parent_stat.total_setup_exclusive_ns < child_stat.total_setup_inclusive_ns


def test_wrap_fixturedef_finish_handles_missing_finish() -> None:
    tracker = FixtureGraphTracker()
    stat = tracker.record_fixture_meta(
        name="no_finish",
        scope="function",
        location="tests/conftest.py:70",
        argnames=(),
    )

    class _NoFinish:
        pass

    obj = _NoFinish()
    tracker.wrap_fixturedef_finish(obj, stat)
    assert not hasattr(obj, "finish")
    assert stat.teardown_count == 0
