from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from ghostlab import Agent

from retro.catalog import SessionRecord
from retro.schema import NormalizedEvent, RawRef, write_events
from retro.storage import Layout
from retro.taskgen import TraceDataset, generate, get_method
from retro.taskgen.methods.oneshot_eval.method import (
    _accept_answer,
    render_transcript,
    resolve_start_commit,
    task_id_for,
)

FAKE_AGENT = r'''
import json, os, re, sys
from pathlib import Path

sys.stdin.read()
mode = os.environ["FAKE_MODE"]
calls = Path(os.environ["FAKE_CALLS"])
calls.write_text(calls.read_text() + "x" if calls.exists() else "x")
if mode == "decline":
    print("NO: the session is a conversation with no gradable change")
    sys.exit(0)
event_id = re.search(r"^### \[([^\]]+)\]", Path("trace.md").read_text(), re.M).group(1)
meta = json.loads(Path("trace.json").read_text())
out = Path("task")
out.mkdir(exist_ok=True)
(out / "problem.md").write_text("Make `greet()` return 'hello'.\n")
grader = "print('{\"score\": 1.0, \"passed\": true, \"checks\": []}')\n"
if mode == "bad-grader":
    grader = "def broken(:\n"
(out / "grader.py").write_text(grader)
spec = {
    "title": "Return hello",
    "summary": "s",
    "grading": "g",
    "uses_model_judge": False,
    "start_commit": os.environ.get("FAKE_START") or None,
    "evidence_event_ids": [event_id, "not-an-event"],
}
(out / "task.json").write_text(json.dumps(spec))
print("YES: Return hello")
'''


def _git(repo: Path, *args: str, date: str | None = None) -> str:
    env = dict(os.environ)
    if date:
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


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
    (root / "app.py").write_text("def greet():\n    return 'later'\n")
    _git(root, "commit", "-qam", "after", date="2026-11-01T00:00:00Z")
    return root


def _record(session_id: str, repo: Path) -> SessionRecord:
    return SessionRecord(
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
        first_prompt="make greet say hello",
        started_at="2026-10-01T00:00:00Z",
        ended_at="2026-10-01T00:10:00Z",
        duration_s=600,
        active_s=600,
        cwd=str(repo),
        cwd_resolved=str(repo),
        git={
            "remote": None,
            "remote_url": None,
            "branch": "main",
            "commit": None,
            "root": str(repo),
            "worktree": None,
        },
        project={"id": "proj-a", "name": "A", "source": "git", "evidence": None},
        models=[],
        counts={"events": 2, "user_messages": 1, "assistant_messages": 1, "tool_calls": 0,
                "unknown_events": 0},
        markers=[],
        tags=[],
        tag_sources={},
        excluded=False,
        fingerprint="fp",
    )


def _event(session_id: str, seq: int, actor: str, text: str, **changes) -> NormalizedEvent:
    event = NormalizedEvent(
        event_id=f"{session_id}:{seq}",
        session_id=session_id,
        host="codex",
        sequence=seq,
        actor=actor,  # type: ignore[arg-type]
        event_type="message",
        summary=text[:40],
        raw_ref=RawRef(path="source", line=seq),
        timestamp="2026-10-01T00:00:00Z",
        payload={"text": text},
    )
    return replace(event, **changes)


@pytest.fixture
def layout(tmp_path: Path, repo: Path) -> Layout:
    layout = Layout(tmp_path / "archive")
    layout.ensure()
    record = _record("s1", repo)
    path = layout.root / "catalog" / "sessions.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record.to_dict()) + "\n", encoding="utf-8")
    write_events(
        layout.normalized_path("codex", "s1"),
        [_event("s1", 1, "user", "make greet say hello"), _event("s1", 2, "assistant", "done")],
    )
    return layout


def _calls(tmp_path: Path) -> int:
    path = tmp_path / "calls.txt"
    return len(path.read_text()) if path.exists() else 0


def _agent(tmp_path: Path, mode: str, start: str = "") -> Agent:
    script = tmp_path / "fake_agent.py"
    script.write_text(FAKE_AGENT)
    return Agent(
        harness="command",
        options={"command": [sys.executable, str(script)]},
        env={"FAKE_MODE": mode, "FAKE_START": start, "FAKE_CALLS": str(tmp_path / "calls.txt")},
        sandbox="local",
    )


def _run(layout: Layout, tmp_path: Path, agent: Agent):
    dataset = TraceDataset.from_archive(layout)
    out = tmp_path / "out"
    result = generate(
        "one-shot", dataset, taskset_id="t", out_dir=out, agent=agent, log=lambda _: None
    )
    return result, out


def _decisions(out: Path) -> list[dict]:
    return [json.loads(line) for line in (out / "decisions.jsonl").read_text().splitlines()]


def test_method_is_registered():
    method = get_method("one-shot")
    assert method.purpose == "eval" and method.scorer == "script"


def test_accepted_task_is_published_with_validated_evidence_and_start(layout, tmp_path, repo):
    result, out = _run(layout, tmp_path, _agent(tmp_path, "accept"))
    task_id = task_id_for(TraceDataset.from_archive(layout)[0])
    base = _git(repo, "rev-list", "-1", "--before=2026-10-01T00:00:00Z", "main")

    assert result.task_count == 1
    assert result.manifest["decision_counts"] == {"task": 1}
    task = json.loads((out / "tasks" / task_id / "task.json").read_text())
    assert task["start_commit"] == base
    assert task["start_commit_source"] == "inferred_before_start:main"
    assert task["source"]["evidence_event_ids"] == ["s1:1"]
    assert task["source"]["dropped_evidence_event_ids"] == ["not-an-event"]
    assert (out / "tasks" / task_id / "problem.md").read_text().startswith("Make `greet()`")
    assert json.loads((out / "tasks.jsonl").read_text())["task_id"] == task_id
    assert (out / "pipeline" / "01-prepare" / task_id / "workspace" / "trace.md").is_file()
    assert (out / task["generator"]["agent_dir"] / "result.json").is_file()
    assert [s["name"] for s in result.manifest["pipeline"]["stages"]] == ["prepare", "generate"]
    assert not list(out.glob(".tasks.*"))


def test_declined_trace_is_ineligible(layout, tmp_path):
    result, out = _run(layout, tmp_path, _agent(tmp_path, "decline"))
    assert result.task_count == 0
    [decision] = _decisions(out)
    assert decision["status"] == "ineligible"
    assert decision["reason"].startswith("the session is a conversation")
    assert not any((out / "tasks").iterdir())


def test_uncompilable_grader_is_invalid_after_a_fresh_retry(layout, tmp_path):
    result, out = _run(layout, tmp_path, _agent(tmp_path, "bad-grader"))
    [decision] = _decisions(out)
    assert result.task_count == 0
    assert decision["status"] == "invalid" and "does not compile" in decision["reason"]
    assert _calls(tmp_path) == 2


def test_rerun_resumes_from_ghostlab_checkpoints(layout, tmp_path):
    first, _ = _run(layout, tmp_path, _agent(tmp_path, "accept"))
    second, out = _run(layout, tmp_path, _agent(tmp_path, "accept"))
    assert _calls(tmp_path) == 1
    assert second.task_count == first.task_count == 1
    assert all(s["cached"] == 1 for s in second.manifest["pipeline"]["stages"])


def test_agent_start_commit_must_exist(layout, tmp_path, repo):
    _, out = _run(layout, tmp_path, _agent(tmp_path, "accept", start="f" * 40))
    [decision] = _decisions(out)
    assert decision["status"] == "invalid" and "does not exist" in decision["reason"]

    head = _git(repo, "rev-parse", "HEAD")
    _, out = _run(layout, tmp_path, _agent(tmp_path, "accept", start=head))
    [decision] = _decisions(out)
    assert decision["status"] == "task"
    assert decision["start_commit"] == head and decision["start_commit_source"] == "agent"


def test_rerun_replaces_the_previous_taskset(layout, tmp_path):
    _run(layout, tmp_path, _agent(tmp_path, "accept"))
    _, out = _run(layout, tmp_path, _agent(tmp_path, "decline"))
    assert [d["status"] for d in _decisions(out)] == ["ineligible"]
    assert not any((out / "tasks").iterdir())


def test_observed_head_wins_over_time_inference(layout, repo):
    head = _git(repo, "rev-parse", "HEAD")
    write_events(
        layout.normalized_path("codex", "s1"),
        [
            _event(
                "s1", 1, "tool", "", event_type="command",
                payload={"command": "git rev-parse HEAD", "output": head},
            ),
        ],
    )
    trace = TraceDataset.from_archive(layout)[0]
    start = resolve_start_commit(trace, repo)
    assert (start.sha, start.source, start.event_id) == (head, "observed_head", "s1:1")


def test_transcript_addresses_events_and_bounds_size():
    events = [_event("s1", i, "user", "x" * 500) for i in range(1, 200)]
    text = render_transcript(events, limit=5000)
    assert text.startswith("### [s1:1] message · user")
    assert "characters omitted" in text and len(text) < 5200


@pytest.mark.parametrize(
    ("answer", "accepted"),
    [("NO: chat only", False), ("no", False), ("**NO** - nothing", False),
     ("YES: Fix it", True), ("Notable task: YES", True)],
)
def test_accept_answer(answer, accepted):
    assert _accept_answer(answer)[0] is accepted
