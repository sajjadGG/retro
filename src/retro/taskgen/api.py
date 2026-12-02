"""``T``: the task-generation contract and method registry.

A taskgen method is a function ``T(D_t) -> taskset``. It takes a
:class:`~retro.taskgen.dataset.TraceDataset` and writes an artifact that a model
can later be run against to produce scores, either to rank models (``eval``) or
to train them (``train``). Every method writes only under its ``out_dir`` and
returns a :class:`TaskGenResult` describing what it produced. When ``out_dir``
is omitted the taskset is published in the archive at
``Layout.benchmark_dir(taskset_id)``.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .dataset import TraceDataset

Purpose = Literal["eval", "train", "both"]


@dataclass(frozen=True)
class TaskGenResult:
    method: str
    path: Path
    task_count: int
    source_trace_keys: tuple[str, ...] = ()
    manifest: Mapping[str, Any] = field(default_factory=dict)


# ``fn(dataset, /, *, taskset_id: str, out_dir: Path, **method_options) -> TaskGenResult``
TaskGenerator = Callable[..., TaskGenResult]


@dataclass(frozen=True)
class TaskGenMethod:
    name: str
    description: str
    purpose: Purpose
    scorer: str
    generate: TaskGenerator | None = None
    cli: str | None = None
    version: int = 1

    def __call__(
        self,
        dataset: TraceDataset,
        /,
        *,
        taskset_id: str,
        out_dir: Path | None = None,
        **options: Any,
    ) -> TaskGenResult:
        if self.generate is None:
            raise NotImplementedError(
                f"taskgen method {self.name!r} is a staged pipeline; drive it with `{self.cli}`"
            )
        target = out_dir if out_dir is not None else dataset.layout.benchmark_dir(taskset_id)
        return self.generate(dataset, taskset_id=taskset_id, out_dir=target, **options)


_REGISTRY: dict[str, TaskGenMethod] = {}


def register_taskgen(
    name: str,
    *,
    description: str,
    purpose: Purpose,
    scorer: str,
    cli: str | None = None,
    version: int = 1,
) -> Callable[[TaskGenerator], TaskGenerator]:
    """Register ``fn`` as taskgen method ``name``."""

    def decorator(fn: TaskGenerator) -> TaskGenerator:
        _add(TaskGenMethod(name, description, purpose, scorer, fn, cli, version))
        return fn

    return decorator


def register_pipeline(
    name: str, *, description: str, purpose: Purpose, scorer: str, cli: str, version: int = 1
) -> TaskGenMethod:
    """Register a multi-stage method that is driven from the CLI rather than one call."""
    method = TaskGenMethod(name, description, purpose, scorer, None, cli, version)
    _add(method)
    return method


def _add(method: TaskGenMethod) -> None:
    existing = _REGISTRY.get(method.name)
    if existing is not None and existing != method:
        raise ValueError(f"taskgen method {method.name!r} is already registered")
    _REGISTRY[method.name] = method


def _load_builtin_methods() -> None:
    from . import methods  # noqa: F401


def get_method(name: str) -> TaskGenMethod:
    _load_builtin_methods()
    try:
        return _REGISTRY[name]
    except KeyError:
        raise KeyError(f"unknown taskgen method {name!r}; known: {sorted(_REGISTRY)}") from None


def list_methods() -> list[TaskGenMethod]:
    _load_builtin_methods()
    return [_REGISTRY[name] for name in sorted(_REGISTRY)]


def generate(
    name: str,
    dataset: TraceDataset,
    /,
    *,
    taskset_id: str,
    out_dir: Path | None = None,
    **options: Any,
) -> TaskGenResult:
    """Run ``T_name(D_t)`` and write its taskset."""
    return get_method(name)(dataset, taskset_id=taskset_id, out_dir=out_dir, **options)
