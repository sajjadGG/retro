from __future__ import annotations

import json
from pathlib import Path

from retro.dashboard.oneshot import read_oneshot, write_oneshot
from retro.schema import NormalizedEvent, RawRef, write_events
from retro.storage import Layout


def _taskset(layout: Layout) -> Path:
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


def test_oneshot_tasksets_are_projected_into_index_and_detail_shards(tmp_path: Path):
    layout = Layout(tmp_path / "archive")
    layout.ensure()
    _taskset(layout)
    (layout.benchmarks_dir() / "other").mkdir()
    (layout.benchmarks_dir() / "other" / "manifest.json").write_text(json.dumps({"method": "task-scorer"}))
    write_events(layout.normalized_path("codex", "s1"), [NormalizedEvent(
        event_id="s1:1", session_id="s1", host="codex", sequence=1, actor="assistant",
        event_type="message", summary="done", raw_ref=RawRef(path="x", line=1), payload={"text": "fixed it"},
    )])

    view = read_oneshot(layout)
    [taskset] = view.tasksets
    assert taskset["id"] == "oneshot-demo"
    assert taskset["decision_counts"] == {"task": 1, "ineligible": 1, "invalid": 0, "failed": 0}
    assert [d["status"] for d in taskset["decisions"]] == ["task", "ineligible"]

    task = view.details["oneshot-demo"]["tasks"]["oneshot-abc"]
    assert "ghp_" not in task["problem"]
    assert task["grader_lines"] == 3 and task["uses_model_judge"] is True
    assert task["evidence"][0]["text"] == "fixed it"
    assert task["evidence"][1] == {"event_id": "s1:9", "missing": True}

    summary = write_oneshot(view, tmp_path / "data")
    assert summary["tasksets"] == 1 and summary["tasks"] == 1
    index = (tmp_path / "data" / "oneshot" / "index.js").read_text()
    assert index.startswith('RETRO_DATA("oneshot-index",')
    assert (tmp_path / taskset["ref"]["file"].replace("data/", "data/", 1)).is_file()
