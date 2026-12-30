"""Stack-aware import tracer attributing inclusive and exclusive import latency."""

from __future__ import annotations

import builtins
import importlib
import importlib.util
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import ModuleType
from typing import Any, Protocol, TypeAlias, cast

ImportCallback: TypeAlias = Callable[[str, str, int, int, int], None]


@dataclass(slots=True)
class ImportEvent:
    """Recorded module import timing attributed to an active trigger file."""

    module_name: str
    trigger_file: str
    start_ns: int
    inclusive_ns: int
    exclusive_ns: int


@dataclass(slots=True)
class _ActiveImport:
    """In-flight import stack frame for subtracting nested child import times."""

    name: str
    start_ns: int
    child_ns: int = 0


def _resolve_import_name(
    name: str,
    globals_: Mapping[str, Any] | None,
    level: int,
) -> str:
    """Resolve an import target name, accounting for relative import levels."""
    if level <= 0:
        return name

    package: str = ""
    if globals_ is not None:
        raw_package = globals_.get("__package__")
        if isinstance(raw_package, str) and raw_package:
            package = raw_package
        else:
            raw_name = globals_.get("__name__")
            if isinstance(raw_name, str) and raw_name:
                if "__path__" in globals_:
                    package = raw_name
                elif "." in raw_name:
                    package = raw_name.rpartition(".")[0]

    if level == 1:
        base = package
    else:
        parts = package.split(".") if package else []
        trim = level - 1
        base = ".".join(parts[:-trim]) if trim < len(parts) else ""

    if base and name:
        return f"{base}.{name}"
    return name or base


def _resolve_emitted_name(
    resolved_name: str,
    fromlist: Sequence[str] | None,
    base_was_loaded: bool,
) -> str:
    """Refine module name when a `from pkg import submod` call loads a submodule."""
    if base_was_loaded and fromlist and len(fromlist) == 1:
        item = fromlist[0]
        candidate = f"{resolved_name}.{item}" if resolved_name else item
        if candidate in sys.modules:
            return candidate
    return resolved_name


def _resolve_import_module_name(name: str, package: str | None) -> str:
    """Resolve a module name passed to ``importlib.import_module``."""
    if name.startswith(".") and package:
        try:
            return importlib.util.resolve_name(name, package)
        except (ImportError, ValueError):
            return name
    return name


class _ImportFn(Protocol):
    def __call__(
        self,
        name: str,
        globals: Mapping[str, object] | None = None,
        locals: Mapping[str, object] | None = None,
        fromlist: Sequence[str] | None = (),
        level: int = 0,
    ) -> ModuleType: ...


class _ImportModuleFn(Protocol):
    def __call__(
        self,
        name: str,
        package: str | None = None,
    ) -> ModuleType: ...


class ImportTracer:
    """Wraps ``builtins.__import__`` and ``importlib.import_module`` for import tracing."""

    def __init__(
        self,
        on_import_complete: ImportCallback | None = None,
        min_duration_ns: int = 500_000,
    ) -> None:
        self.on_import_complete: ImportCallback | None = on_import_complete
        self.min_duration_ns: int = min_duration_ns
        self.events: list[ImportEvent] = []
        self._trigger: str = "bootstrap"
        self._orig_import: _ImportFn | None = None
        self._orig_import_module: _ImportModuleFn | None = None
        self._local = threading.local()
        self._lock = threading.Lock()

    @property
    def _stack(self) -> list[_ActiveImport]:
        """Return the active import stack for the current thread."""
        stack: list[_ActiveImport] | None = getattr(self._local, "stack", None)
        if stack is None:
            stack = []
            self._local.stack = stack
        return stack

    def set_trigger(self, path_label: str) -> None:
        """Set the active file or phase label attributed to subsequent imports."""
        with self._lock:
            self._trigger = path_label

    def install(self) -> None:
        """Install import wrappers onto ``builtins.__import__`` and ``importlib``."""
        with self._lock:
            if self._orig_import is not None:
                return
            self._orig_import = builtins.__import__
            self._orig_import_module = importlib.import_module
            builtins.__import__ = cast(Any, self._wrapped_import)
            importlib.import_module = cast(Any, self._wrapped_import_module)

    def uninstall(self) -> None:
        """Restore the original import functions (idempotent)."""
        with self._lock:
            if self._orig_import is None:
                return
            builtins.__import__ = cast(Any, self._orig_import)
            self._orig_import = None
            if self._orig_import_module is not None:
                importlib.import_module = cast(Any, self._orig_import_module)
                self._orig_import_module = None

    def _emit_event(
        self,
        module_name: str,
        start_ns: int,
        inclusive_ns: int,
        exclusive_ns: int,
    ) -> None:
        with self._lock:
            trigger = self._trigger
            event = ImportEvent(
                module_name=module_name,
                trigger_file=trigger,
                start_ns=start_ns,
                inclusive_ns=inclusive_ns,
                exclusive_ns=exclusive_ns,
            )
            self.events.append(event)
        if self.on_import_complete is not None:
            self.on_import_complete(
                module_name,
                trigger,
                start_ns,
                inclusive_ns,
                exclusive_ns,
            )

    def _wrapped_import(
        self,
        name: str,
        globals: Mapping[str, Any] | None = None,
        locals: Mapping[str, Any] | None = None,
        fromlist: Sequence[str] | None = (),
        level: int = 0,
    ) -> ModuleType:
        orig_import = self._orig_import
        if orig_import is None:
            orig_import = builtins.__import__

        if level == 0 and not fromlist and name in sys.modules:
            return orig_import(name, globals, locals, fromlist, level)

        resolved_name = _resolve_import_name(name, globals, level)
        base_was_loaded = resolved_name in sys.modules
        before_count = len(sys.modules)
        stack = self._stack
        frame = _ActiveImport(name=resolved_name, start_ns=time.perf_counter_ns())
        stack.append(frame)
        succeeded = False
        try:
            module = orig_import(name, globals, locals, fromlist, level)
            succeeded = True
            return module
        finally:
            end_ns = time.perf_counter_ns()
            if stack and stack[-1] is frame:
                stack.pop()
            elif frame in stack:
                stack.remove(frame)

            inclusive_ns = max(0, end_ns - frame.start_ns)
            exclusive_ns = max(0, inclusive_ns - frame.child_ns)
            if stack:
                stack[-1].child_ns += inclusive_ns

            if succeeded and (
                len(sys.modules) > before_count or inclusive_ns >= self.min_duration_ns
            ):
                emitted_name = _resolve_emitted_name(
                    resolved_name,
                    fromlist,
                    base_was_loaded,
                )
                self._emit_event(emitted_name, frame.start_ns, inclusive_ns, exclusive_ns)

    def _wrapped_import_module(
        self,
        name: str,
        package: str | None = None,
    ) -> ModuleType:
        orig_import_module = self._orig_import_module
        if orig_import_module is None:
            orig_import_module = importlib.import_module

        if not name.startswith(".") and name in sys.modules:
            return orig_import_module(name, package)

        resolved_name = _resolve_import_module_name(name, package)
        before_count = len(sys.modules)
        stack = self._stack
        frame = _ActiveImport(name=resolved_name, start_ns=time.perf_counter_ns())
        stack.append(frame)
        succeeded = False
        try:
            module = orig_import_module(name, package)
            succeeded = True
            return module
        finally:
            end_ns = time.perf_counter_ns()
            if stack and stack[-1] is frame:
                stack.pop()
            elif frame in stack:
                stack.remove(frame)

            inclusive_ns = max(0, end_ns - frame.start_ns)
            exclusive_ns = max(0, inclusive_ns - frame.child_ns)
            if stack:
                stack[-1].child_ns += inclusive_ns

            if succeeded and (
                len(sys.modules) > before_count or inclusive_ns >= self.min_duration_ns
            ):
                self._emit_event(resolved_name, frame.start_ns, inclusive_ns, exclusive_ns)
