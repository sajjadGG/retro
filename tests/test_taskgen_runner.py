from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest
from ghostlab import Agent
from typer.testing import CliRunner

from retro.cli import app
from retro.dashboard.taskgen import project_eval
from retro.storage import Layout
from retro.taskgen.library import LibraryError, TaskRef, create_eval, export_eval, load_eval
from retro.taskgen.runner import list_eval_runs, run_eval, summarize
from tests.test_taskgen_oneshot import _git

runner = CliRunner()

GRADER = """\
import argparse, json, pathlib
p = argparse.ArgumentParser(); p.add_argument('--repo'); p.add_argument('--answer'); a = p.parse_args()
ok = "'hello'" in (pathlib.Path(a.repo) / 'app.py').read_text()
said = pathlib.Path(a.answer).read_text().strip() if a.answer else ''
print(json.dumps({'score': 1.0 if ok else 0.0, 'passed': ok,
                  'checks': [{'name': 'greets', 'passed': ok, 'detail': said}]}))
"""

SOLVER = r"""
import os, sys
from pathlib import Path
prompt = sys.stdin.read()
calls = Path(os.environ["FAKE_CALLS"])
calls.write_text(calls.read_text() + "x" if calls.exists() else "x")
if os.environ["FAKE_MODE"] == "solve" and "greet" in prompt:
    Path("app.py").write_text("def greet():\n    return 'hello'\n")
print("changed greet")
"""


@pytest.fixture
def layout(tmp_path: Path) -> Layout:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "app.py").write_text("def greet():\n    return 'hi'\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    sha = _git(repo, "rev-parse", "HEAD")
    layout = Layout(tmp_path / "archive")
    layout.ensure()
    run = layout.benchmark_dir("gen")
    for bucket, task_id in (("tasks", "t-kept"), ("filtered", "t-dropped")):
        folder = run / bucket / task_id
        folder.mkdir(parents=True)
        (folder / "problem.md").write_text("Make greet() in app.py return 'hello'.\n")
        (folder / "grader.py").write_text(GRADER)
        record = {"task_id": task_id, "title": f"Greet {task_id}", "start_commit": sha,
                  "repository": {"path": str(repo)}, "source": {"project": "p"}}
        (folder / "task.json").write_text(json.dumps(record))
        (run / f"{bucket}.jsonl").write_text(json.dumps(record) + "\n")
    (run / "manifest.json").write_text(json.dumps({"method": "x", "taskset_id": "gen"}))
    return layout


def _agent(tmp_path: Path, mode: str, name: str) -> Agent:
    script = tmp_path / "solver.py"
    script.write_text(SOLVER)
    return Agent(harness="command", name=name, options={"command": [sys.executable, str(script)]},
                 env={"FAKE_MODE": mode, "FAKE_CALLS": str(tmp_path / f"{name}.calls")}, sandbox="local")


def test_filtered_tasks_can_join_and_export_an_eval(layout: Layout, tmp_path: Path):
    item = create_eval(layout, "mine", tasks=[TaskRef("gen", "t-dropped"), TaskRef("gen", "t-kept")])
    assert [str(r) for r in item.refs] == ["gen/t-dropped", "gen/t-kept"]
    dest = export_eval(layout, "mine", tmp_path / "export")
    assert (dest / "tasks" / "gen__t-dropped" / "grader.py").is_file()


def test_run_grades_each_agent_and_resumes(layout: Layout, tmp_path: Path):
    create_eval(layout, "mine", tasks=[TaskRef("gen", "t-kept"), TaskRef("gen", "t-dropped")])
    good = run_eval(layout, "mine", _agent(tmp_path, "solve", "good"), log=lambda _: None)
    bad = run_eval(layout, "mine", _agent(tmp_path, "idle", "idle"), log=lambda _: None)

    assert good.manifest["summary"]["passed"] == 2 and good.manifest["summary"]["mean_score"] == 1.0
    assert bad.manifest["summary"]["passed"] == 0 and bad.manifest["summary"]["errors"] == 0
    [first, _] = good.results()
    assert first["status"] == "graded" and first["checks"][0]["detail"] == "changed greet"
    assert "return 'hello'" in (good.path / "attempts" / "gen__t-kept" / "patch.diff").read_text()
    assert [run.label for run in list_eval_runs(layout, "mine")] == ["good", "idle"]
    repo = tmp_path / "repo"
    assert _git(repo, "worktree", "list").count("\n") == 0
    assert "'hi'" in (repo / "app.py").read_text()

    run_eval(layout, "mine", _agent(tmp_path, "solve", "good"), log=lambda _: None)
    assert len((tmp_path / "good.calls").read_text()) == 2

    projected = project_eval(layout, load_eval(layout, "mine"))
    assert [run["label"] for run in projected["runs"]] == ["good", "idle"]
    cell = projected["runs"][0]["results"]["gen/t-kept"]
    assert (cell["passed"], cell["checks_passed"], cell["checks"]) == (True, 1, 1)


def test_missing_repository_is_recorded_not_raised(layout: Layout, tmp_path: Path):
    create_eval(layout, "mine", tasks=[TaskRef("gen", "t-kept")])
    shutil.rmtree(tmp_path / "repo")
    run = run_eval(layout, "mine", _agent(tmp_path, "solve", "good"), log=lambda _: None)
    assert run.results()[0]["status"] == "skipped"
    assert run.manifest["summary"] == summarize(run.results())
    create_eval(layout, "empty")
    with pytest.raises(LibraryError, match="no tasks"):
        run_eval(layout, "empty", _agent(tmp_path, "solve", "good"))


def test_cli_runs_and_compares(layout: Layout, tmp_path: Path):
    config = tmp_path / "agent.json"
    script = tmp_path / "solver.py"
    script.write_text(SOLVER)
    config.write_text(json.dumps({"harness": "command", "options": {"command": [sys.executable, str(script)]},
                                  "env": {"FAKE_MODE": "solve", "FAKE_CALLS": str(tmp_path / "c")},
                                  "sandbox": "local"}))
    root = ["--root", str(layout.root)]
    assert runner.invoke(app, ["eval", "create", "mine", "--task", "gen/t-kept", *root]).exit_code == 0
    ran = runner.invoke(app, ["eval", "run", "mine", "--agent", str(config), *root])
    assert ran.exit_code == 0, ran.output
    assert "1/1 passed" in ran.output
    results = runner.invoke(app, ["eval", "results", "mine", *root])
    assert results.exit_code == 0 and "agent" in results.output and "pass" in results.output
    assert runner.invoke(app, ["eval", "run", "mine", *root]).exit_code == 2

