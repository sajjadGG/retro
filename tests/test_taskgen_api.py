from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from retro.catalog import SessionRecord
from retro.cli import app
from retro.schema import NormalizedEvent, RawRef, write_events
from retro.storage import Layout
from retro.taskgen import (
    TaskGenResult,
    TraceDataset,
    generate,
    get_method,
    list_methods,
    register_taskgen,
)
from retro.taskgen.api import _REGISTRY

runner = CliRunner()


def _record(session_id: str, **changes) -> SessionRecord:
    base = SessionRecord(
        schema=1,
        key=f"codex/{session_id}",
        host="codex",
        session_id=session_id,
        agent="codex",
        client="cli",
        interactive=True,
        is_subagent=False,
        parent_key=None,
        title=None,
        first_prompt=f"prompt {session_id}",
        started_at="2026-10-01T00:00:00Z",
        ended_at="2026-10-01T00:10:00Z",
        duration_s=600,
        active_s=600,
        cwd="/repo",
        cwd_resolved="/repo",
        git={
            "remote": None,
            "remote_url": None,
            "branch": "main",
            "commit": None,
            "root": "/repo",
            "worktree": None,
        },
        project={"id": "proj-a", "name": "A", "source": "git", "evidence": None},
        models=[],
        counts={
            "events": 1,
            "user_messages": 1,
            "assistant_messages": 0,
            "tool_calls": 5,
            "unknown_events": 0,
        },
        markers=[],
        tags=[],
        tag_sources={},
        excluded=False,
        fingerprint="fp",
    )
    return replace(base, **changes)


def _archive(tmp_path: Path, records: list[SessionRecord]) -> Layout:
    layout = Layout(tmp_path / "archive")
    layout.ensure()
    path = layout.root / "catalog" / "sessions.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r.to_dict()) + "\n" for r in records), encoding="utf-8")
    for record in records:
        write_events(
            layout.normalized_path("codex", record.session_id),
            [
                NormalizedEvent(
                    event_id=f"{record.session_id}:1",
                    session_id=record.session_id,
                    host="codex",
                    sequence=1,
                    actor="user",
                    event_type="message",
                    summary="prompt",
                    raw_ref=RawRef(path="source", line=1),
                    timestamp=record.started_at,
                    payload={"text": record.first_prompt},
                )
            ],
        )
    return layout


@pytest.fixture
def layout(tmp_path: Path) -> Layout:
    return _archive(
        tmp_path,
        [
            _record("b", started_at="2026-10-02T00:00:00Z"),
            _record("a", started_at="2026-10-01T00:00:00Z"),
            _record("excluded", excluded=True),
            _record("sub", is_subagent=True),
            _record("other", project={"id": "proj-b", "name": "B", "source": "git", "evidence": None}),
            _record("nogit", git={**_record("x").git, "root": None}, interactive=False),
            _record("small", counts={**_record("x").counts, "tool_calls": 1}),
        ],
    )


def test_dataset_honours_catalog_exclusions_and_filters(layout: Layout):
    everything = TraceDataset.from_archive(layout)
    assert "codex/excluded" not in everything.keys()
    assert "codex/sub" not in everything.keys()
    assert "codex/sub" in TraceDataset.from_archive(layout, include_subagents=True).keys()

    filtered = TraceDataset.from_archive(
        layout, projects=["proj-a"], require_git=True, interactive_only=True, min_tool_calls=2
    )
    assert filtered.keys() == ["codex/a", "codex/b"]
    assert filtered[0].events[0].payload["text"] == "prompt a"
    assert filtered[0].events_path.is_file()


def test_dataset_sample_split_and_filter_are_deterministic(layout: Layout):
    dataset = TraceDataset.from_archive(layout)
    assert dataset.sample(2, seed=7).keys() == dataset.sample(2, seed=7).keys()
    assert len(dataset.sample(2, seed=7)) == 2
    before, after = dataset.split_by_time("2026-10-02T00:00:00Z")
    assert "codex/b" in after.keys() and "codex/b" not in before.keys()
    assert len(before) + len(after) == len(dataset)
    assert dataset.filter(lambda t: t.session_id == "a").keys() == ["codex/a"]
    assert TraceDataset.from_archive(dataset.layout, keys=["codex/b", "codex/excluded"]).keys() == [
        "codex/b"
    ]
    assert isinstance(dataset[:1], TraceDataset)


def test_registered_method_receives_dataset_and_default_out_dir(layout: Layout, tmp_path: Path):
    name = "test-echo"

    @register_taskgen(name, description="echo", purpose="eval", scorer="none")
    def _echo(dataset, /, *, taskset_id, out_dir, **options):
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "tasks.jsonl").write_text(
            "".join(json.dumps({"source": key}) + "\n" for key in dataset.keys()), encoding="utf-8"
        )
        return TaskGenResult(name, out_dir, len(dataset), tuple(dataset.keys()), dict(options))

    try:
        dataset = TraceDataset.from_archive(layout, projects=["proj-a"])
        result = generate(name, dataset, taskset_id="v1", flavor="x")
        assert result.path == layout.benchmark_dir("v1")
        assert result.task_count == len(dataset)
        assert result.manifest == {"flavor": "x"}
        custom = generate(name, dataset, taskset_id="v1", out_dir=tmp_path / "custom")
        assert (custom.path / "tasks.jsonl").is_file()
        with pytest.raises(ValueError, match="already registered"):
            register_taskgen(name, description="other", purpose="eval", scorer="none")(_echo)
    finally:
        _REGISTRY.pop(name, None)


def test_builtin_methods_are_registered():
    names = {method.name for method in list_methods()}
    assert {"task-scorer", "time_consistent_file_localization_v1"} <= names
    with pytest.raises(NotImplementedError, match="retro taskgen taskset"):
        get_method("task-scorer")(TraceDataset(layout=None, traces=()), taskset_id="x")  # type: ignore[arg-type]
    with pytest.raises(KeyError, match="unknown taskgen method"):
        get_method("missing")


def test_cli_lists_methods_and_traces(layout: Layout):
    methods = runner.invoke(app, ["taskgen", "methods"])
    assert methods.exit_code == 0, methods.output
    assert "task-scorer" in methods.output

    traces = runner.invoke(
        app, ["taskgen", "traces", "--root", str(layout.root), "--project", "proj-a", "--require-git",
              "--min-tool-calls", "2", "--json"]
    )
    assert traces.exit_code == 0, traces.output
    rows = [json.loads(line) for line in traces.output.splitlines()]
    assert [row["key"] for row in rows] == ["codex/a", "codex/b"]

    alias = runner.invoke(app, ["benchmark", "traces", "--root", str(layout.root), "--sample", "1"])
    assert alias.exit_code == 0, alias.output
