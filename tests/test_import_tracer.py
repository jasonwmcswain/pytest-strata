from __future__ import annotations

import builtins
import importlib
import sys
import time
from pathlib import Path

import pytest

from pytest_strata.import_tracer import ImportEvent, ImportTracer


def _cleanup_modules(names: list[str]) -> None:
    for name in names:
        sys.modules.pop(name, None)
    importlib.invalidate_caches()


def test_install_and_uninstall_restores_import() -> None:
    orig_import = builtins.__import__
    orig_import_module = importlib.import_module
    recorded: list[tuple[str, str, int, int, int]] = []
    tracer = ImportTracer(on_import_complete=lambda *args: recorded.append(args))

    try:
        tracer.install()
        assert builtins.__import__ is not orig_import
        assert importlib.import_module is not orig_import_module
        # Calling install() again must be idempotent and keep the original reference.
        tracer.install()
        assert builtins.__import__ is not orig_import
        assert importlib.import_module is not orig_import_module
    finally:
        tracer.uninstall()

    assert builtins.__import__ is orig_import
    assert importlib.import_module is orig_import_module
    # Calling uninstall() again must be a safe no-op.
    tracer.uninstall()
    assert builtins.__import__ is orig_import
    assert importlib.import_module is orig_import_module


def test_nested_imports_inclusive_and_exclusive_ns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod_names = ["strata_test_parent_mod", "strata_test_child_mod"]
    _cleanup_modules(mod_names)

    (tmp_path / "strata_test_child_mod.py").write_text(
        "import time\ntime.sleep(0.025)\n",
        encoding="utf-8",
    )
    (tmp_path / "strata_test_parent_mod.py").write_text(
        "import time\nimport strata_test_child_mod\ntime.sleep(0.002)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    callbacks: list[tuple[str, str, int, int, int]] = []
    tracer = ImportTracer(
        on_import_complete=lambda m, t, s, inc, exc: callbacks.append((m, t, s, inc, exc)),
    )

    try:
        tracer.install()
        importlib.import_module("strata_test_parent_mod")
    finally:
        tracer.uninstall()
        _cleanup_modules(mod_names)

    by_name = {ev.module_name: ev for ev in tracer.events}
    assert "strata_test_child_mod" in by_name
    assert "strata_test_parent_mod" in by_name

    child = by_name["strata_test_child_mod"]
    parent = by_name["strata_test_parent_mod"]

    assert isinstance(child, ImportEvent)
    assert isinstance(child.start_ns, int)
    assert isinstance(child.inclusive_ns, int)
    assert isinstance(child.exclusive_ns, int)

    assert child.inclusive_ns >= 15_000_000
    assert parent.inclusive_ns >= child.inclusive_ns
    assert parent.exclusive_ns <= parent.inclusive_ns - child.inclusive_ns
    assert parent.exclusive_ns < child.inclusive_ns
    assert parent.exclusive_ns >= 0

    cb_by_name = {row[0]: row for row in callbacks}
    assert cb_by_name["strata_test_parent_mod"] == (
        parent.module_name,
        parent.trigger_file,
        parent.start_ns,
        parent.inclusive_ns,
        parent.exclusive_ns,
    )


def test_set_trigger_tags_emitted_imports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod_names = ["strata_trig_mod_a", "strata_trig_mod_b"]
    _cleanup_modules(mod_names)

    (tmp_path / "strata_trig_mod_a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "strata_trig_mod_b.py").write_text("VALUE = 2\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    tracer = ImportTracer(on_import_complete=lambda *_: None)

    try:
        tracer.install()
        tracer.set_trigger("tests/test_a.py")
        importlib.import_module("strata_trig_mod_a")

        tracer.set_trigger("tests/test_b.py")
        importlib.import_module("strata_trig_mod_b")
    finally:
        tracer.uninstall()
        _cleanup_modules(mod_names)

    by_name = {ev.module_name: ev for ev in tracer.events}
    assert by_name["strata_trig_mod_a"].trigger_file == "tests/test_a.py"
    assert by_name["strata_trig_mod_b"].trigger_file == "tests/test_b.py"


def test_exception_safety_cleans_stack_and_allows_subsequent_imports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod_names = [
        "strata_broken_leaf",
        "strata_broken_parent",
        "strata_healthy_mod",
    ]
    _cleanup_modules(mod_names)

    (tmp_path / "strata_broken_leaf.py").write_text(
        'raise ImportError("intentional failure")\n',
        encoding="utf-8",
    )
    (tmp_path / "strata_broken_parent.py").write_text(
        "import strata_broken_leaf\n",
        encoding="utf-8",
    )
    (tmp_path / "strata_healthy_mod.py").write_text("OK = True\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    orig_import = builtins.__import__
    tracer = ImportTracer(on_import_complete=lambda *_: None)

    try:
        tracer.install()
        with pytest.raises(ImportError, match="intentional failure"):
            importlib.import_module("strata_broken_parent")

        assert tracer._stack == []

        tracer.set_trigger("tests/test_recovery.py")
        healthy = importlib.import_module("strata_healthy_mod")
        assert healthy.OK is True
        assert tracer._stack == []
    finally:
        tracer.uninstall()
        _cleanup_modules(mod_names)

    assert builtins.__import__ is orig_import
    healthy_events = [ev for ev in tracer.events if ev.module_name == "strata_healthy_mod"]
    assert len(healthy_events) == 1
    assert healthy_events[0].trigger_file == "tests/test_recovery.py"


def test_already_loaded_top_level_import_fast_path() -> None:
    callbacks: list[tuple[str, str, int, int, int]] = []
    tracer = ImportTracer(on_import_complete=lambda *args: callbacks.append(args))

    # Ensure sys and time are already loaded before tracer is installed.
    assert "sys" in sys.modules
    assert "time" in sys.modules
    _ = time.perf_counter_ns()

    try:
        tracer.install()
        builtins.__import__("sys", globals(), locals(), (), 0)
        builtins.__import__("time", globals(), locals(), (), 0)
    finally:
        tracer.uninstall()

    assert tracer.events == []
    assert callbacks == []


def test_relative_import_resolves_module_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod_names = ["strata_rel_pkg", "strata_rel_pkg.sub", "strata_rel_pkg.leaf"]
    _cleanup_modules(mod_names)

    pkg = tmp_path / "strata_rel_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "leaf.py").write_text("LEAF = 42\n", encoding="utf-8")
    (pkg / "sub.py").write_text("from . import leaf\nVAL = leaf.LEAF\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    tracer = ImportTracer(on_import_complete=lambda *_: None)

    try:
        tracer.install()
        tracer.set_trigger("tests/test_rel.py")
        sub = importlib.import_module("strata_rel_pkg.sub")
        assert sub.VAL == 42
    finally:
        tracer.uninstall()
        _cleanup_modules(mod_names)

    names = [ev.module_name for ev in tracer.events]
    assert "strata_rel_pkg.sub" in names
    assert "strata_rel_pkg.leaf" in names
    assert "" not in names


def test_builtins_import_nested_and_caught_import_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod_names = ["strata_bi_parent", "strata_bi_slow_fail"]
    _cleanup_modules(mod_names)

    (tmp_path / "strata_bi_slow_fail.py").write_text(
        'import time\ntime.sleep(0.020)\nraise ImportError("optional missing")\n',
        encoding="utf-8",
    )
    (tmp_path / "strata_bi_parent.py").write_text(
        "import time\n"
        "try:\n"
        "    import strata_bi_slow_fail\n"
        "except ImportError:\n"
        "    pass\n"
        "time.sleep(0.002)\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    tracer = ImportTracer(on_import_complete=lambda *_: None)

    try:
        tracer.install()
        tracer.set_trigger("tests/test_bi.py")
        builtins.__import__("strata_bi_parent", globals(), locals(), (), 0)
        assert tracer._stack == []
    finally:
        tracer.uninstall()
        _cleanup_modules(mod_names)

    by_name = {ev.module_name: ev for ev in tracer.events}
    assert "strata_bi_parent" in by_name
    assert "strata_bi_slow_fail" not in by_name

    parent = by_name["strata_bi_parent"]
    assert parent.trigger_file == "tests/test_bi.py"
    assert parent.inclusive_ns >= 15_000_000
    assert parent.exclusive_ns < parent.inclusive_ns
    assert parent.exclusive_ns >= 0
