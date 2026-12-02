"""Registers the time-consistent file-localization benchmark as a taskgen method."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ...api import TaskGenResult, register_taskgen
from ...dataset import TraceDataset
from .build import METHOD_NAME, build_time_consistent_benchmark


@register_taskgen(
    METHOD_NAME,
    description=(
        "Freeze the repository at a cutoff and turn later rollouts into file-localization tasks "
        "scored by precision/recall against the files the rollout actually touched."
    ),
    purpose="eval",
    scorer="file-localization metrics (common.metrics)",
    cli="retro taskgen build",
)
def generate_time_consistent(
    dataset: TraceDataset,
    /,
    *,
    taskset_id: str,
    out_dir: Path,
    project_root: Path,
    cutoff_time: str,
    end_time: str,
    **_: Any,
) -> TaskGenResult:
    """The builder scans the archive window itself; ``dataset`` only narrows the hosts."""
    if out_dir != dataset.layout.benchmark_dir(taskset_id):
        raise ValueError(f"{METHOD_NAME} only publishes into the archive benchmark directory")
    hosts = sorted({trace.record.host for trace in dataset})
    built = build_time_consistent_benchmark(
        dataset.layout,
        benchmark_id=taskset_id,
        project_root=project_root,
        cutoff_time=cutoff_time,
        end_time=end_time,
        **({"hosts": hosts} if hosts else {}),
    )
    return TaskGenResult(
        method=METHOD_NAME,
        path=built.path,
        task_count=built.task_count,
        manifest={
            "snapshot_commit": built.snapshot_commit,
            "rejected_episode_counts": dict(built.rejected_episode_counts),
        },
    )
