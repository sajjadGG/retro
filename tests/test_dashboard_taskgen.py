from __future__ import annotations

import json
from pathlib import Path

from retro.dashboard.taskgen import read_taskgen, write_taskgen
from retro.schema import NormalizedEvent, RawRef, write_events
from retro.storage import Layout
from retro.taskgen.library import TaskRef, add_tasks, create_eval
from tests.taskgen_helpers import make_run


def test_runs_and_evals_are_projected_into_index_and_detail_shards(tmp_path: Path):
    layout = Layout(tmp_path / "archive")
    layout.ensure()
    make_run(layout)
    (layout.benchmarks_dir() / "incomplete").mkdir()
    (layout.benchmarks_dir() / "incomplete" / "manifest.json").write_text(json.dumps({"method": "x"}))
    write_events(layout.normalized_path("codex", "s1"), [NormalizedEvent(
        event_id="s1:1", session_id="s1", host="codex", sequence=1, actor="assistant",
        event_type="message", summary="done", raw_ref=RawRef(path="x", line=1), payload={"text": "fixed it"},
    )])
    create_eval(layout, "Smoke", description="token=ghp_abcdefghijklmnopqrstuv")
    add_tasks(layout, "smoke", [TaskRef("oneshot-demo", "oneshot-abc")])

    view = read_taskgen(layout)
    [run] = view.runs
    assert run["id"] == "oneshot-demo" and run["method"] == "one-shot"
    assert run["decision_counts"] == {"task": 1, "filtered": 0, "ineligible": 1, "invalid": 0, "failed": 0}
    assert [d["status"] for d in run["decisions"]] == ["task", "ineligible"]
    assert run["decisions"][0]["ref"] == "oneshot-demo/oneshot-abc"

    task = view.details["oneshot-demo"]["tasks"]["oneshot-abc"]
    assert "ghp_" not in task["problem"]
    assert task["grader_lines"] == 3 and task["uses_model_judge"] is True
    assert task["evidence"][0]["text"] == "fixed it"
    assert task["evidence"][1] == {"event_id": "s1:9", "missing": True}

    [item] = view.evals
    assert item["id"] == "smoke" and "ghp_" not in item["description"]
    assert [t["ref"] for t in item["tasks"]] == ["oneshot-demo/oneshot-abc"]
    assert item["tasks"][0]["title"] == "Fix it" and item["tasks"][0]["missing"] is False

    summary = write_taskgen(view, tmp_path / "data")
    assert (summary["runs"], summary["tasks"], summary["evals"]) == (1, 1, 1)
    index = (tmp_path / "data" / "taskgen" / "index.js").read_text()
    assert index.startswith('RETRO_DATA("taskgen-index",')
    assert (tmp_path / run["ref"]["file"]).is_file()
