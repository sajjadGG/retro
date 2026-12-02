"""taskgen: turn a dataset of rollouts ``D_t`` into scoreable tasksets ``T(D_t)``.

``dataset`` defines ``D_t`` (:class:`TraceDataset`), ``api`` defines ``T`` (the
method registry), ``common`` holds helpers shared across methods, and
``methods`` holds the built-in generators.
"""
from __future__ import annotations

from .api import (
    TaskGenMethod,
    TaskGenResult,
    generate,
    get_method,
    list_methods,
    register_pipeline,
    register_taskgen,
)
from .common.metrics import FileLocalizationMetrics, file_localization_metrics
from .dataset import Trace, TraceDataset
from .methods.time_consistent import (
    METHOD_NAME,
    PROMPT_LEVELS,
    BenchmarkBuildResult,
    BenchmarkEvaluationResult,
    GhostlabBenchmarkRunResult,
    build_time_consistent_benchmark,
    evaluate_time_consistent_benchmark,
    load_time_consistent_manifest,
    parse_timestamp,
    run_ghostlab_benchmark,
)

__all__ = [
    "METHOD_NAME",
    "PROMPT_LEVELS",
    "BenchmarkBuildResult",
    "BenchmarkEvaluationResult",
    "FileLocalizationMetrics",
    "GhostlabBenchmarkRunResult",
    "TaskGenMethod",
    "TaskGenResult",
    "Trace",
    "TraceDataset",
    "build_time_consistent_benchmark",
    "evaluate_time_consistent_benchmark",
    "file_localization_metrics",
    "generate",
    "get_method",
    "list_methods",
    "load_time_consistent_manifest",
    "parse_timestamp",
    "register_pipeline",
    "register_taskgen",
    "run_ghostlab_benchmark",
]
