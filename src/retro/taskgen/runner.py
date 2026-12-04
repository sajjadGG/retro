"""Run an eval's tasks with a Ghostlab agent and grade every attempt.

For each task the runner checks out the start commit in a detached worktree,
gives the agent the task's ``problem.md`` with the worktree as its workspace,
then runs the task's grader on the result::

    python grader.py --repo <worktree> --answer <agent's final message>

It is one Ghostlab pipeline (``solve``), so a re-run with the same label
resumes: finished attempts are reused, an interrupted attempt keeps its
worktree. Results land in ``eval-runs/<eval_id>/<label>/``:

    manifest.json     agent config, task refs, summary
    results.jsonl     one record per task: score, passed, grader checks, timing
    attempts/<task>/  answer.md, patch.diff, grader output
    pipeline/         the Ghostlab run directory (agent sessions)
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import ghostlab  # type: ignore[import-untyped]
from ghostlab import Agent, Pipeline, stage

from ..storage import Layout
from ..utils import atomic_write_text
from .common.git_state import commit_exists, run_git
from .common.runs import jsonl
from .library import LibraryError, eval_tasks, load_eval, load_run

RUN_SCHEMA = "retro-eval-run-v1"
RUNNER_VERSION = "1"
DEFAULT_SOLVER_OPTIONS: Mapping[str, Mapping[str, Any]] = {
    "copilot": {"no_custom_instructions": True, "deny_tools": ["shell(git push)"]},
    "claude": {"permission_mode": "bypassPermissions"},
}
SOLVER_PROMPT = """\
You are working in a checkout of a software repository (the current directory).
Complete the task below by changing the files in this directory. Do not push, and do
not ask questions: make reasonable assumptions and finish the work. When you are done,
reply with a short summary of what you changed.

# Task

{problem}
"""
_LABEL = re.compile(r"[^A-Za-z0-9._-]+")
_REPO_LOCKS: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
_GUARD = threading.Lock()


def solver_agent(
    *, harness: str, model: str, timeout: int = 1800, name: str | None = None
) -> Agent:
    """A plain coding agent for ``harness``/``model`` with git push denied."""
    return Agent(
        harness=harness,
        name=name or f"{harness}-{model}",
        model=model,
        options=dict(DEFAULT_SOLVER_OPTIONS.get(harness, {})),
        timeout=timeout,
        sandbox="local",
    )


def label_for(agent: Agent) -> str:
    return _LABEL.sub("-", agent.name or f"{agent.harness}-{agent.model}").strip("-") or "agent"


def _lock(repo: Path) -> threading.Lock:
    with _GUARD:
        return _REPO_LOCKS[str(repo.resolve())]


def _tail(text: str, limit: int = 4000) -> str:
    return text[-limit:] if len(text) > limit else text


def _grade(stdout: str) -> dict[str, Any] | None:
    for line in reversed(stdout.strip().splitlines()):
        if line.strip():
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                return None
            return value if isinstance(value, dict) and "passed" in value else None
    return None


def _worktree(repo: Path, sha: str, path: Path) -> None:
    """Create a detached worktree at ``sha``, or keep an existing one."""
    with _lock(repo):
        if (path / ".git").exists():
            return
        shutil.rmtree(path, ignore_errors=True)
        run_git(repo, "worktree", "prune", check=False)
        run_git(repo, "worktree", "add", "--detach", str(path), sha)


def _remove_worktree(repo: Path, path: Path) -> None:
    with _lock(repo):
        run_git(repo, "worktree", "remove", "--force", str(path), check=False)
        shutil.rmtree(path, ignore_errors=True)
        run_git(repo, "worktree", "prune", check=False)


def _patch(tree: Path, base: str) -> str:
    """Everything that differs from ``base``, including untracked files and agent commits."""
    run_git(tree, "add", "-A", check=False)
    return run_git(tree, "diff", "--cached", "--binary", base, check=False)


def solve(ctx: Any, item: Mapping[str, Any]) -> dict[str, Any]:
    """One agent attempt and one grading; failures are recorded as results, not raised."""
    task_dir = Path(item["task_dir"])
    attempt = Path(ctx.params["attempts_dir"]) / item["id"]
    attempt.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {"ref": item["ref"], "task_id": item["task_id"], "title": item["title"]}
    repo = Path(item["repo"]) if item.get("repo") else None
    sha = item.get("start_commit")
    if repo is None or not repo.is_dir() or not sha or not commit_exists(repo, sha):
        return {**record, "status": "skipped", "passed": False, "score": 0.0,
                "error": "the task's repository or start commit is not available locally"}
    # The worktree is the agent's starting point; Ghostlab runs the agent on a copy and
    # keeps the edited copy next to the (cached) call, which is what gets graded. The
    # worktree stays until grading ends because the copy's .git file points at it.
    worktree = Path(ctx.dir) / "worktree"
    _worktree(repo, sha, worktree)
    try:
        problem = (task_dir / "problem.md").read_text(encoding="utf-8")
        agent = ctx.agent("solver").with_(workspace=worktree)
        result = ctx.run(agent, SOLVER_PROMPT.format(problem=problem), check=False)
        answer = result.answer or ""
        atomic_write_text(attempt / "answer.md", answer)
        solved = Path(result.dir).parent / "workspace"
        if not solved.is_dir():
            return {**record, "status": "agent_error", "passed": False, "score": 0.0,
                    "agent_status": result.status, "error": _tail(result.error or "no workspace kept", 1000)}
        patch = _patch(solved, sha)
        atomic_write_text(attempt / "patch.diff", patch)
        record.update(
            agent_status=result.status,
            agent_error=_tail(result.error or "", 1000),
            agent_seconds=round(result.duration, 1),
            tool_calls=len(result.tool_calls or []),
            patch_lines=patch.count("\n"),
            agent_dir=str(result.dir),
        )
        try:
            process = subprocess.run(
                [sys.executable, str(task_dir / "grader.py"), "--repo", str(solved),
                 "--answer", str(attempt / "answer.md")],
                cwd=attempt, capture_output=True, text=True, check=False,
                timeout=int(ctx.params.get("grader_timeout") or 900),
            )
        except subprocess.TimeoutExpired:
            return {**record, "status": "grader_timeout", "passed": False, "score": 0.0}
        atomic_write_text(attempt / "grader.stdout", process.stdout)
        atomic_write_text(attempt / "grader.stderr", process.stderr)
        grade = _grade(process.stdout)
        if process.returncode != 0 or grade is None:
            return {**record, "status": "grader_error", "passed": False, "score": 0.0,
                    "exit_code": process.returncode, "error": _tail(process.stderr, 1000)}
        try:
            score = max(0.0, min(1.0, float(grade.get("score") or 0.0)))
        except (TypeError, ValueError):
            score = 0.0
        return {**record, "status": "graded", "passed": bool(grade.get("passed")), "score": score,
                "checks": grade.get("checks") if isinstance(grade.get("checks"), list) else []}
    finally:
        _remove_worktree(repo, worktree)


def summarize(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    n = len(results)
    graded = [r for r in results if r.get("status") == "graded"]
    seconds = [float(r["agent_seconds"]) for r in results if r.get("agent_seconds") is not None]
    return {
        "tasks": n,
        "passed": sum(1 for r in results if r.get("passed")),
        "pass_rate": round(sum(1 for r in results if r.get("passed")) / n, 4) if n else 0.0,
        "mean_score": round(sum(float(r.get("score") or 0) for r in results) / n, 4) if n else 0.0,
        "graded": len(graded),
        "errors": n - len(graded),
        "mean_agent_seconds": round(sum(seconds) / len(seconds), 1) if seconds else None,
    }


@dataclass(frozen=True)
class EvalRun:
    eval_id: str
    label: str
    path: Path
    manifest: Mapping[str, Any]

    def results(self) -> list[dict[str, Any]]:
        path = self.path / "results.jsonl"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def list_eval_runs(layout: Layout, eval_id: str) -> list[EvalRun]:
    root = layout.eval_runs_dir(eval_id)
    if not root.is_dir():
        return []
    runs = []
    for path in sorted(root.iterdir()):
        manifest = path / "manifest.json"
        if manifest.is_file():
            runs.append(EvalRun(eval_id, path.name, path, json.loads(manifest.read_text(encoding="utf-8"))))
    return sorted(runs, key=lambda run: str(run.manifest.get("created_at") or ""))


def run_eval(
    layout: Layout,
    eval_id: str,
    agent: Agent,
    *,
    label: str | None = None,
    concurrency: int = 2,
    grader_timeout: int = 900,
    log: Callable[[str], None] | None = None,
) -> EvalRun:
    """Solve and grade every task of ``eval_id`` with ``agent``; re-running a label resumes."""
    item = load_eval(layout, eval_id)
    entries = eval_tasks(layout, item)
    missing = [entry["ref"] for entry in entries if entry["missing"]]
    if missing:
        raise LibraryError(f"eval {eval_id!r} references missing tasks: {', '.join(missing)}")
    if not entries:
        raise LibraryError(f"eval {eval_id!r} has no tasks")
    name = label_for(agent) if label is None else _LABEL.sub("-", label).strip("-")
    if not name:
        raise LibraryError("an eval run needs a non-empty label")
    out = layout.eval_runs_dir(eval_id) / name
    out.mkdir(parents=True, exist_ok=True)
    inputs = []
    for entry in entries:
        task = entry["task"]
        inputs.append({
            "id": f"{entry['run_id']}__{entry['task_id']}",
            "ref": entry["ref"],
            "task_id": entry["task_id"],
            "title": task.get("title"),
            "task_dir": str(load_run(layout, entry["run_id"]).task_dir(entry["task_id"])),
            "repo": (task.get("repository") or {}).get("path"),
            "start_commit": task.get("start_commit"),
        })
    pipeline = Pipeline("retro-eval-run", [stage(solve, concurrency=concurrency, version=RUNNER_VERSION)])
    report = pipeline.run(
        inputs,
        run_dir=out / "pipeline",
        params={"solver": agent, "attempts_dir": str(out / "attempts"), "grader_timeout": grader_timeout},
        log=log,
    )
    by_ref = {result["ref"]: result for result in report.results}
    failures = {failure["key"]: failure for failure in report.failures}
    results = []
    for entry in inputs:
        result = by_ref.get(entry["ref"])
        if result is None:
            failure = failures.get(entry["id"], {})
            result = {"ref": entry["ref"], "task_id": entry["task_id"], "title": entry["title"],
                      "status": "failed", "passed": False, "score": 0.0,
                      "error": str(failure.get("error") or "no pipeline output")}
        results.append(result)
    manifest = {
        "schema": RUN_SCHEMA,
        "eval_id": eval_id,
        "label": name,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "agent": {"name": agent.name, "harness": agent.harness, "model": agent.model or None},
        "ghostlab_version": getattr(ghostlab, "__version__", None),
        "tasks": [entry["ref"] for entry in inputs],
        "summary": summarize(results),
    }
    atomic_write_text(out / "results.jsonl", jsonl(results))
    atomic_write_text(out / "manifest.json", json.dumps(manifest, indent=2) + "\n")
    return EvalRun(eval_id, name, out, manifest)
