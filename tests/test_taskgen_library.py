from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from retro.cli import app
from retro.storage import Layout
from retro.taskgen.library import (
    LibraryError,
    TaskRef,
    add_tasks,
    create_eval,
    delete_eval,
    eval_tasks,
    export_eval,
    list_evals,
    list_runs,
    load_eval,
    remove_tasks,
    update_eval,
)
from tests.taskgen_helpers import make_run

REF = TaskRef("oneshot-demo", "oneshot-abc")
runner = CliRunner()


@pytest.fixture
def layout(tmp_path: Path) -> Layout:
    layout = Layout(tmp_path / "archive")
    layout.ensure()
    make_run(layout)
    return layout


def test_runs_are_listed_and_tasks_addressable(layout: Layout):
    (layout.benchmarks_dir() / "half-written").mkdir()
    [run] = list_runs(layout)
    assert (run.id, run.method) == ("oneshot-demo", "one-shot")
    assert list(run.tasks()) == ["oneshot-abc"]
    assert [d["status"] for d in run.decisions()] == ["task", "ineligible"]
    assert TaskRef.parse("oneshot-demo/oneshot-abc") == REF
    for bad in ("no-slash", "/x", "a/", "a/b/c"):
        with pytest.raises(LibraryError):
            TaskRef.parse(bad)


def test_eval_lifecycle_dedupes_and_validates(layout: Layout):
    item = create_eval(layout, "Dashboard Fixes!", description=" first ")
    assert (item.id, item.name, item.description) == ("dashboard-fixes", "Dashboard Fixes!", "first")
    with pytest.raises(LibraryError, match="already exists"):
        create_eval(layout, "dashboard fixes")

    item, added = add_tasks(layout, item.id, [REF, REF])
    assert added == [REF] and item.refs == [REF]
    assert add_tasks(layout, item.id, [REF])[1] == []
    with pytest.raises(LibraryError, match="no task"):
        add_tasks(layout, item.id, [TaskRef("oneshot-demo", "missing")])
    with pytest.raises(LibraryError, match="no generation run"):
        add_tasks(layout, item.id, [TaskRef("nope", "x")])

    assert update_eval(layout, item.id, name="Renamed").name == "Renamed"
    item, removed = remove_tasks(layout, item.id, [REF])
    assert removed == [REF] and item.tasks == []
    assert json.loads(layout.eval_path(item.id).read_text())["schema"] == "retro-eval-v1"

    delete_eval(layout, item.id)
    assert list_evals(layout) == []
    with pytest.raises(LibraryError):
        load_eval(layout, item.id)
    with pytest.raises(LibraryError):
        load_eval(layout, "../escape")


def test_create_with_a_bad_task_creates_nothing(layout: Layout):
    with pytest.raises(LibraryError):
        create_eval(layout, "x", tasks=[REF, TaskRef("oneshot-demo", "missing")])
    assert list_evals(layout) == []
    assert create_eval(layout, "x", tasks=[REF, REF]).refs == [REF]


def test_missing_tasks_are_flagged_and_block_export(layout: Layout, tmp_path: Path):
    create_eval(layout, "smoke", tasks=[REF])
    dest = export_eval(layout, "smoke", tmp_path / "out")
    manifest = json.loads((dest / "eval.json").read_text())
    assert [task["ref"] for task in manifest["tasks"]] == [str(REF)]
    folder = dest / manifest["tasks"][0]["dir"]
    assert {p.name for p in folder.iterdir()} == {"problem.md", "grader.py", "task.json"}
    with pytest.raises(LibraryError, match="not empty"):
        export_eval(layout, "smoke", dest)
    assert export_eval(layout, "smoke", dest, force=True) == dest

    shutil.rmtree(layout.benchmark_dir("oneshot-demo"))
    [entry] = eval_tasks(layout, load_eval(layout, "smoke"))
    assert entry["missing"] is True
    with pytest.raises(LibraryError, match="missing tasks"):
        export_eval(layout, "smoke", tmp_path / "again")


def test_cli_curates_an_eval_from_run_tasks(layout: Layout, tmp_path: Path):
    root = ["--root", str(layout.root)]
    runs = runner.invoke(app, ["taskgen", "runs", *root])
    assert runs.exit_code == 0 and "oneshot-demo" in runs.output
    tasks = runner.invoke(app, ["taskgen", "runs", "oneshot-demo", *root])
    assert tasks.exit_code == 0 and str(REF) in tasks.output

    created = runner.invoke(app, ["eval", "create", "Smoke", "--task", str(REF), *root])
    assert created.exit_code == 0, created.output
    assert load_eval(layout, "smoke").refs == [REF]
    bad = runner.invoke(app, ["eval", "add", "smoke", "oneshot-demo/missing", *root])
    assert bad.exit_code == 1 and "no task" in bad.output

    shown = runner.invoke(app, ["eval", "show", "smoke", *root])
    assert shown.exit_code == 0 and "Fix it" in shown.output
    listed = runner.invoke(app, ["eval", "list", *root])
    assert listed.exit_code == 0 and "smoke" in listed.output

    exported = runner.invoke(app, ["eval", "export", "smoke", str(tmp_path / "out"), *root])
    assert exported.exit_code == 0 and (tmp_path / "out" / "eval.json").is_file()

    assert runner.invoke(app, ["eval", "remove", "smoke", str(REF), *root]).exit_code == 0
    assert load_eval(layout, "smoke").tasks == []
    assert runner.invoke(app, ["eval", "delete", "smoke", "--yes", *root]).exit_code == 0
    assert list_evals(layout) == []
