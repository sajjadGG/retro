"""taskgen: turn a dataset of rollouts ``D_t`` into tasks, and curate tasks into evals.

``dataset`` defines ``D_t`` (:class:`TraceDataset`), ``api`` defines ``T`` (the
method registry), ``library`` reads generation runs and stores evals,
``common`` holds helpers shared across methods, and ``methods`` holds the
built-in generators.
"""
from __future__ import annotations

from .api import (
    TaskGenMethod,
    TaskGenResult,
    generate,
    get_method,
    list_methods,
    register_taskgen,
)
from .dataset import Trace, TraceDataset

__all__ = [
    "TaskGenMethod",
    "TaskGenResult",
    "Trace",
    "TraceDataset",
    "generate",
    "get_method",
    "list_methods",
    "register_taskgen",
]
