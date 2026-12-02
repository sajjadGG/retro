"""Registers the rollout-to-task-and-scorer pipeline as a taskgen method."""
from __future__ import annotations

from ...api import register_pipeline

TASK_SCORER = register_pipeline(
    "task-scorer",
    description=(
        "Select capture-complete rollouts anchored to Git state, bundle them, have an agent "
        "define tasks and hidden scorers, audit and curate them into train/dev/test splits, "
        "and run candidate agents against the published tasks."
    ),
    purpose="both",
    scorer="per-task hidden scorer package (Ghostlab)",
    cli="retro taskgen taskset select|bundle|build|curate|run|report",
)
