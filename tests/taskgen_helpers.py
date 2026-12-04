from __future__ import annotations

import json
from pathlib import Path

from retro.storage import Layout


def make_run(layout: Layout) -> Path:
    """A one-shot run `oneshot-demo` with one accepted task `oneshot-abc` and one declined trace."""
    root = layout.benchmark_dir("oneshot-demo")
    task_dir = root / "tasks" / "oneshot-abc"
    task_dir.mkdir(parents=True)
    (task_dir / "problem.md").write_text("# Fix it\n\nUse token=ghp_abcdefghijklmnopqrstuv\n")
    (task_dir / "grader.py").write_text("import json\nprint(json.dumps({'score': 1}))\n")
    task = {
        "task_id": "oneshot-abc",
        "title": "Fix it",
        "summary": "s",
        "grading": "g",
        "uses_model_judge": True,
        "start_commit": "a" * 40,
        "start_commit_source": "captured_start",
        "source": {"trace_key": "codex/s1", "evidence_event_ids": ["s1:1", "s1:9"]},
        "generator": {"harness": "copilot", "model": "m", "agent_dir": "pipeline/x"},
    }
    (task_dir / "task.json").write_text(json.dumps(task))
    (root / "tasks.jsonl").write_text(json.dumps(task) + "\n")
    decisions = [
        {"trace_key": "codex/s1", "task_id": "oneshot-abc", "status": "task", "reason": "YES: Fix it",
         "start_commit": "a" * 40, "start_commit_source": "captured_start"},
        {"trace_key": "codex/s2", "task_id": "oneshot-def", "status": "ineligible", "reason": "chat only"},
    ]
    (root / "decisions.jsonl").write_text("".join(json.dumps(d) + "\n" for d in decisions))
    (root / "manifest.json").write_text(json.dumps({
        "method": "one-shot", "taskset_id": "oneshot-demo", "created_at": "2026-12-01T00:00:00+00:00",
        "generator": {"harness": "copilot", "model": "m"},
        "pipeline": {"stages": [{"name": "prepare", "done": 2}]},
    }))
    return root
