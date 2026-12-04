from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from ghostlab import Agent

from retro.schema import write_events
from retro.storage import Layout
from retro.taskgen import TraceDataset, generate, get_method
from retro.taskgen.dataset import Trace
from retro.taskgen.methods.diverse_judged.method import (
    InvalidReview,
    parse_grade,
    similarity,
    task_id_for,
    validate_review,
)
from retro.taskgen.methods.diverse_judged.prompt import SCORES
from retro.taskgen.methods.diverse_judged.sampling import sample_by_project
from tests.test_taskgen_oneshot import _event, _git, _record

FAKE_AGENT = r'''
import json, os, re, sys
from pathlib import Path

sys.stdin.read()
def bump(name):
    path = Path(os.environ["FAKE_DIR"]) / name
    path.write_text(path.read_text() + "x" if path.exists() else "x")

if Path("baseline.json").exists():
    bump("review-calls")
    mode = os.environ["FAKE_REVIEW"]
    out = Path("review")
    out.mkdir(exist_ok=True)
    scores = {k: 4 for k in ("grounded", "clear", "self_contained", "grader_valid", "non_trivial")}
    verdict = "drop" if mode == "drop" else "keep"
    review = {"verdict": verdict, "kind": "feature", "difficulty": "easy", "scores": scores,
              "issues": [], "reason": "too easy" if mode == "drop" else "solid"}
    if mode == "bad":
        review["scores"] = {"grounded": 9}
    (out / "review.json").write_text(json.dumps(review))
    print(("DROP" if verdict == "drop" else "KEEP") + ": " + review["reason"])
    sys.exit(0)

bump("generate-calls")
event_id = re.search(r"^### \[([^\]]+)\]", Path("trace.md").read_text(), re.M).group(1)
out = Path("task")
out.mkdir(exist_ok=True)
(out / "problem.md").write_text("Make `greet()` in app.py return 'hello'.\n")
if os.environ["FAKE_GRADER"] == "always-pass":
    grader = "print('{\"score\": 1.0, \"passed\": true, \"checks\": []}')\n"
else:
    grader = (
        "import argparse, json, pathlib\n"
        "p = argparse.ArgumentParser(); p.add_argument('--repo'); a = p.parse_args()\n"
        "ok = \"'hello'\" in (pathlib.Path(a.repo) / 'app.py').read_text()\n"
        "print(json.dumps({'score': float(ok), 'passed': ok, 'checks': []}))\n"
    )
(out / "grader.py").write_text(grader)
(out / "task.json").write_text(json.dumps({
    "title": "Make greet return hello", "summary": "Change the greeting returned by greet",
    "grading": "checks app.py", "uses_model_judge": False, "start_commit": None,
    "evidence_event_ids": [event_id],
}))
print("YES: Make greet return hello")
'''


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "app.py").write_text("def greet():\n    return 'hi'\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base", date="2026-09-01T00:00:00Z")
    return root


def _archive(tmp_path: Path, repo: Path, sessions: int) -> Layout:
    layout = Layout(tmp_path / "archive")
    layout.ensure()
    lines = []
    for index in range(sessions):
        sid = f"s{index}"
        record = replace(_record(sid, repo), first_prompt=f"make greet say hello #{index}",
                         started_at=f"2026-10-0{index + 1}T00:00:00Z")
        lines.append(json.dumps(record.to_dict()))
        write_events(layout.normalized_path("codex", sid), [
            _event(sid, 1, "user", "make greet say hello"), _event(sid, 2, "assistant", "done"),
        ])
    path = layout.root / "catalog" / "sessions.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return layout


def _agent(tmp_path: Path, *, grader: str = "real", review: str = "keep") -> Agent:
    script = tmp_path / "fake_agent.py"
    script.write_text(FAKE_AGENT)
    return Agent(
        harness="command",
        options={"command": [sys.executable, str(script)]},
        env={"FAKE_GRADER": grader, "FAKE_REVIEW": review, "FAKE_DIR": str(tmp_path)},
        sandbox="local",
    )


def _run(layout: Layout, tmp_path: Path, agent: Agent, **options):
    out = tmp_path / "out"
    result = generate(
        "diverse-judged", TraceDataset.from_archive(layout), taskset_id="t", out_dir=out,
        generator=agent, reviewer=agent, log=lambda _: None, concurrency=1, **options,
    )
    decisions = [json.loads(line) for line in (out / "decisions.jsonl").read_text().splitlines()]
    return result, out, decisions


def _count(tmp_path: Path, name: str) -> int:
    path = tmp_path / name
    return len(path.read_text()) if path.exists() else 0


def _trace(key: str, project: str, started: str, prompt: str, tools: int = 5) -> Trace:
    record = replace(
        _record(key, Path("/nowhere")), key=f"codex/{key}", session_id=key, first_prompt=prompt,
        started_at=started, project={"id": project}, counts={"tool_calls": tools},
    )
    return Trace(layout=None, record=record)  # type: ignore[arg-type]


def test_method_is_registered():
    assert get_method("diverse-judged").scorer == "script"


def test_sampling_spreads_quota_dedupes_prompts_and_backfills():
    traces = [_trace(f"a{i}", "big", f"2026-01-{i + 1:02d}", f"a task {i}") for i in range(10)]
    traces += [_trace(f"b{i}", "small", f"2026-02-{i + 1:02d}", f"b task {i}") for i in range(2)]
    traces += [_trace("b-dup", "small", "2026-02-09", "b task 0", tools=9)]
    traces += [_trace("c0", "tiny", "2026-03-01", "c task")]

    plan = sample_by_project(traces, projects=2, per_project=3, total=8, seed=1)
    by_project = {p["project"]: p for p in plan.projects}
    assert list(by_project) == ["big", "small"]
    assert by_project["small"] == {"project": "small", "available": 2, "selected": 2, "backfilled": 0}
    assert by_project["big"]["selected"] == 6 and by_project["big"]["backfilled"] == 3
    assert plan.duplicates_dropped == 1
    keys = {t.key for t in plan.traces}
    assert "codex/b-dup" in keys and "codex/b0" not in keys
    assert len(plan.traces) == 8
    assert plan.traces == sorted(plan.traces, key=lambda t: t.record.started_at)
    default = sample_by_project(traces, projects=2, per_project=3, seed=1)
    assert len(default.traces) == 6
    assert len(sample_by_project(traces, projects=2, per_project=3, total=0, seed=1).traces) == 5
    assert sample_by_project(traces, project_ids=["tiny", "missing"]).projects[0]["project"] == "tiny"


def test_kept_task_is_published_and_near_duplicate_is_filtered(tmp_path, repo):
    layout = _archive(tmp_path, repo, sessions=2)
    result, out, decisions = _run(layout, tmp_path, _agent(tmp_path))

    assert result.task_count == 1
    assert result.manifest["decision_counts"] == {"filtered": 1, "task": 1}
    assert result.manifest["filter_counts"] == {"diversity": 1}
    assert result.manifest["kind_counts"] == {"feature": 1}
    assert result.manifest["sampling"]["projects"][0]["selected"] == 2
    [task] = [json.loads(line) for line in (out / "tasks.jsonl").read_text().splitlines()]
    assert task["baseline"]["status"] == "graded" and task["baseline"]["passed"] is False
    assert task["review"]["verdict"] == "keep" and task["review"]["total"] == 20
    assert (out / task["review"]["agent_dir"]).is_dir()
    [dropped] = [json.loads(line) for line in (out / "filtered.jsonl").read_text().splitlines()]
    assert dropped["filter"]["duplicate_of"] == task["task_id"]
    assert (out / "filtered" / dropped["task_id"] / "grader.py").is_file()
    assert {d["status"] for d in decisions} == {"task", "filtered"}
    assert not list(repo.parent.glob("**/start-worktree"))
    assert _git(repo, "worktree", "list").count("\n") == 0


def test_grader_that_passes_on_start_commit_is_filtered_without_review(tmp_path, repo):
    layout = _archive(tmp_path, repo, sessions=1)
    result, _, [decision] = _run(layout, tmp_path, _agent(tmp_path, grader="always-pass"))
    assert result.task_count == 0
    assert decision["status"] == "filtered" and decision["filter_stage"] == "baseline"
    assert _count(tmp_path, "review-calls") == 0


def test_reviewer_drop_filters_and_resume_reuses_agent_calls(tmp_path, repo):
    layout = _archive(tmp_path, repo, sessions=1)
    agent = _agent(tmp_path, review="drop")
    result, _, [decision] = _run(layout, tmp_path, agent)
    assert result.task_count == 0
    assert decision["status"] == "filtered"
    assert (decision["filter_stage"], decision["reason"]) == ("review", "too easy")
    _run(layout, tmp_path, agent)
    assert (_count(tmp_path, "generate-calls"), _count(tmp_path, "review-calls")) == (1, 1)


def test_invalid_review_is_retried_then_reported_as_failed(tmp_path, repo):
    layout = _archive(tmp_path, repo, sessions=1)
    result, _, [decision] = _run(layout, tmp_path, _agent(tmp_path, review="bad"))
    assert result.task_count == 0
    assert decision["status"] == "failed" and decision["reason"].startswith("review:")
    assert _count(tmp_path, "review-calls") == 2


def test_review_and_grade_parsing(tmp_path):
    assert parse_grade('noise\n{"score": 0.5, "passed": false}\n') == {"score": 0.5, "passed": False}
    assert parse_grade("not json") is None
    path = tmp_path / "review.json"
    good = {"verdict": "keep", "kind": "bugfix", "difficulty": "hard", "reason": "ok",
            "scores": dict.fromkeys(SCORES, 3)}
    path.write_text(json.dumps(good))
    assert validate_review(path, "KEEP: ok")["total"] == 15
    with pytest.raises(InvalidReview, match="reply says DROP"):
        validate_review(path, "DROP: no")
    path.write_text(json.dumps({**good, "kind": "poetry"}))
    with pytest.raises(InvalidReview, match="kind"):
        validate_review(path, "KEEP: ok")
    assert similarity("Fix login redirect bug", "Fix the login redirect bug") == 1.0
    assert similarity("Add CSV export", "Document memory storage") == 0.0
    assert task_id_for(_trace("x", "p", "2026", "p")).startswith("dj-")
