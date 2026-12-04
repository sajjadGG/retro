"""Diverse-judged: one-shot tasks from a project-stratified sample, filtered by a reviewer.

The method composes the ``one-shot`` generation stages with sampling in front
and two filters after, all in one resumable Ghostlab pipeline:

* sampling (before the pipeline): up to ``per_project`` traces from each of the
  ``projects`` largest projects, spread over time, one session per repeated
  opening prompt, then backfilled round-robin to ``total``.
* ``prepare`` / ``generate``: the one-shot stages; the generator is told to pick
  the session's most distinctive outcome.
* ``baseline``: Retro runs each grader on a detached worktree of the start
  commit. A grader that already passes there is filtered without a model call.
* ``review``: a reviewer agent scores grounding, clarity, self-containment,
  grader validity and non-triviality, assigns a kind and keeps or drops the task.

Kept tasks that are near-duplicates of a better-scored task from the same
project are filtered last. The run uses the standard layout, plus
``filtered.jsonl`` and ``filtered/<task_id>/`` for the tasks that were dropped.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import threading
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import ghostlab  # type: ignore[import-untyped]
from ghostlab import Agent, Pipeline, stage

from ....utils import atomic_write_text
from ...api import TaskGenResult, register_taskgen
from ...common.git_state import commit_exists, run_git
from ...common.runs import jsonl, relative, replace_dir
from ...dataset import Trace, TraceDataset
from ..oneshot_eval.method import (
    _DEFAULT_TRANSCRIPT_LIMIT,
    DEFAULT_HARNESS,
    DEFAULT_HARNESS_OPTIONS,
    DEFAULT_MODEL,
    GRADER_COMMAND,
    _failure_decision,
    _task_record,
    default_agent,
    generate_task,
    prepare,
)
from ..oneshot_eval.prompt import GRADER_FILE, INSTRUCTIONS, PROBLEM_FILE, TASK_FILE
from .prompt import (
    BASELINE_FILE,
    GENERATOR_ADDENDUM,
    KINDS,
    REVIEW_DIR,
    REVIEW_FILE,
    REVIEW_INSTRUCTIONS,
    REVIEW_PROMPT,
    SCORES,
)
from .sampling import sample_by_project

METHOD_NAME = "diverse-judged"
METHOD_VERSION = 1
DESCRIPTION = (
    "Samples traces across projects and time, generates one-shot tasks that target each "
    "session's most distinctive outcome, runs every grader on the start commit, and keeps "
    "only tasks a reviewer agent scores as grounded, clear, self-contained, validly graded "
    "and non-trivial; near-duplicates within a project are dropped."
)
DUPLICATE_THRESHOLD = 0.5
_STOPWORDS = frozenset(
    "the and for with that this from into add adds use uses using when then than are was its "
    "not but all any can should must make makes new support task".split()
)
_REVIEW_ANSWER = re.compile(r"^[\W_]*(keep|drop)\b[\W_]*(.*)$", re.IGNORECASE)
_REPO_LOCKS: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
_REPO_LOCKS_GUARD = threading.Lock()


class InvalidReview(ValueError):
    """The reviewer's files break the review contract."""


def task_id_for(trace: Trace) -> str:
    return "dj-" + hashlib.sha256(trace.key.encode()).hexdigest()[:12]


def default_generator(*, harness: str, model: str, timeout: int) -> Agent:
    agent = default_agent(harness=harness, model=model, timeout=timeout)
    return agent.with_(name="diverse-taskgen", instructions=INSTRUCTIONS + GENERATOR_ADDENDUM)


def default_reviewer(*, harness: str, model: str, timeout: int) -> Agent:
    return Agent(
        harness=harness,
        name="diverse-reviewer",
        model=model,
        instructions=REVIEW_INSTRUCTIONS,
        options=dict(DEFAULT_HARNESS_OPTIONS.get(harness, {})),
        timeout=timeout,
        sandbox="local",
    )


def _repo_lock(repo: Path) -> threading.Lock:
    with _REPO_LOCKS_GUARD:
        return _REPO_LOCKS[str(repo.resolve())]


def _tail(text: str, limit: int = 2000) -> str:
    return text[-limit:] if len(text) > limit else text


def parse_grade(stdout: str) -> dict[str, Any] | None:
    for line in reversed(stdout.strip().splitlines()):
        if line.strip():
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                return None
            return value if isinstance(value, dict) and "passed" in value else None
    return None


def run_baseline(
    grader: Path, repo: Path | None, sha: str | None, scratch: Path, timeout: int
) -> dict[str, Any]:
    """Run ``grader`` against a detached worktree of ``sha``; the worktree is always removed."""
    if repo is None or not sha or not commit_exists(repo, sha):
        return {"status": "skipped", "reason": "no local repository or start commit to check out"}
    worktree = scratch / "start-worktree"
    workdir = scratch / "grader-cwd"
    lock = _repo_lock(repo)
    with lock:
        if worktree.exists():
            run_git(repo, "worktree", "remove", "--force", str(worktree), check=False)
            shutil.rmtree(worktree, ignore_errors=True)
        run_git(repo, "worktree", "prune", check=False)
        run_git(repo, "worktree", "add", "--detach", str(worktree), sha)
    shutil.rmtree(workdir, ignore_errors=True)
    workdir.mkdir(parents=True)
    try:
        process = subprocess.run(
            [sys.executable, str(grader), "--repo", str(worktree)],
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        return {"status": "timeout", "passed": None, "score": None, "timeout_s": timeout,
                "stdout_tail": _tail(out)}
    finally:
        with lock:
            run_git(repo, "worktree", "remove", "--force", str(worktree), check=False)
            shutil.rmtree(worktree, ignore_errors=True)
            run_git(repo, "worktree", "prune", check=False)
        shutil.rmtree(workdir, ignore_errors=True)
    grade = parse_grade(process.stdout)
    return {
        "status": "graded" if process.returncode == 0 and grade is not None else "error",
        "exit_code": process.returncode,
        "passed": grade.get("passed") if grade else None,
        "score": grade.get("score") if grade else None,
        "checks": grade.get("checks") if grade else None,
        "stdout_tail": _tail(process.stdout),
        "stderr_tail": _tail(process.stderr),
    }


def validate_review(path: Path, answer: str) -> dict[str, Any]:
    match = _REVIEW_ANSWER.match((answer or "").strip().splitlines()[-1] if answer else "")
    if not path.is_file():
        raise InvalidReview(f"{REVIEW_DIR}/{REVIEW_FILE} was not written")
    try:
        review = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise InvalidReview(f"{REVIEW_FILE} is not JSON: {exc}") from exc
    if not isinstance(review, dict):
        raise InvalidReview(f"{REVIEW_FILE} must be a JSON object")
    verdict = str(review.get("verdict", "")).lower()
    if verdict not in ("keep", "drop"):
        raise InvalidReview("verdict must be keep or drop")
    if match and match.group(1).lower() != verdict:
        raise InvalidReview(f"reply says {match.group(1).upper()} but {REVIEW_FILE} says {verdict}")
    scores = review.get("scores")
    if not isinstance(scores, dict):
        raise InvalidReview("scores must be an object")
    clean: dict[str, int] = {}
    for name in SCORES:
        value = scores.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 5:
            raise InvalidReview(f"scores.{name} must be a number from 1 to 5")
        clean[name] = int(round(value))
    kind = str(review.get("kind", "")).lower()
    if kind not in KINDS:
        raise InvalidReview(f"kind must be one of {', '.join(KINDS)}")
    difficulty = str(review.get("difficulty", "")).lower()
    issues = review.get("issues") or []
    return {
        "verdict": verdict,
        "kind": kind,
        "difficulty": difficulty if difficulty in ("easy", "medium", "hard") else None,
        "scores": clean,
        "total": sum(clean.values()),
        "issues": [str(issue) for issue in issues] if isinstance(issues, list) else [str(issues)],
        "reason": str(review.get("reason") or (match.group(2) if match else "")).strip(),
    }


def _path(value: Any) -> Path | None:
    return Path(value) if value else None


def generate(ctx: Any, item: Mapping[str, Any]) -> dict[str, Any]:
    """The one-shot generator call; keeps the prepared workspace for the reviewer."""
    return {**generate_task(ctx, item), "workspace": item["workspace"]}


def baseline(ctx: Any, item: Mapping[str, Any]) -> dict[str, Any]:
    """Grade the untouched start commit; a grader that already passes is filtered here."""
    if item.get("status") != "task":
        return dict(item)
    result = run_baseline(
        Path(item["files_dir"]) / GRADER_FILE,
        _path(item.get("repo")),
        (item.get("start") or {}).get("sha"),
        Path(ctx.dir),
        int(ctx.params.get("baseline_timeout") or 600),
    )
    out = {**item, "baseline": result}
    if result.get("passed") is True:
        out.update(status="filtered", filter={
            "stage": "baseline", "reason": "the grader already passes on the untouched start commit",
        })
    return out


def review(ctx: Any, item: Mapping[str, Any]) -> dict[str, Any]:
    """One reviewer call per surviving task; invalid review files raise so Ghostlab retries."""
    if item.get("status") != "task":
        return dict(item)
    workspace = Path(ctx.dir) / "workspace"
    (workspace / REVIEW_DIR).mkdir(parents=True, exist_ok=True)
    files = Path(item["files_dir"])
    for name in (PROBLEM_FILE, GRADER_FILE, TASK_FILE):
        shutil.copyfile(files / name, workspace / name)
    for name in ("trace.md", "trace.json"):
        shutil.copyfile(Path(item["workspace"]) / name, workspace / name)
    atomic_write_text(workspace / BASELINE_FILE, json.dumps(item["baseline"], indent=2) + "\n")
    agent = ctx.agent("reviewer").with_(workspace=workspace)
    if agent.harness == "copilot" and item.get("repo"):
        dirs = [*agent.options.get("add_dirs", []), item["repo"]]
        agent = agent.with_(options={**agent.options, "add_dirs": dirs})
    result = ctx.run(agent, REVIEW_PROMPT, collect=(f"{REVIEW_DIR}/{REVIEW_FILE}",))
    verdict = validate_review(Path(result.dir) / "files" / REVIEW_DIR / REVIEW_FILE, result.answer)
    out = {**item, "review": {**verdict, "answer": result.answer, "agent_dir": str(result.dir)}}
    if verdict["verdict"] == "drop":
        out.update(status="filtered", filter={"stage": "review", "reason": verdict["reason"]})
    return out


def build_pipeline(
    *, concurrency: int = 4, baseline_concurrency: int = 2, retries: int = 1
) -> Any:
    version = str(METHOD_VERSION)
    return Pipeline(
        "retro-diverse-judged",
        [
            stage(prepare, version=version),
            stage(generate, name="generate", concurrency=concurrency, retries=retries, version=version),
            stage(baseline, concurrency=baseline_concurrency, version=version),
            stage(review, concurrency=concurrency, retries=retries, version=version),
        ],
    )


def _tokens(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9_]{3,}", text.lower()) if word not in _STOPWORDS}


def similarity(a: str, b: str) -> float:
    left, right = _tokens(a), _tokens(b)
    return len(left & right) / len(left | right) if left and right else 0.0


def drop_near_duplicates(
    outcomes: Sequence[dict[str, Any]],
    projects: Mapping[str, str | None],
    threshold: float = DUPLICATE_THRESHOLD,
) -> None:
    """Filter kept tasks that repeat a better-reviewed task from the same project (in place)."""
    def text(outcome: Mapping[str, Any]) -> str:
        spec = outcome.get("spec") or {}
        return f"{spec.get('title', '')} {spec.get('summary', '')}"

    kept = [o for o in outcomes if o.get("status") == "task"]
    kept.sort(key=lambda o: (-int((o.get("review") or {}).get("total") or 0), o["id"]))
    accepted: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for outcome in kept:
        project = projects.get(outcome["id"])
        twin = next(
            (other for other in accepted[project] if similarity(text(outcome), text(other)) >= threshold),
            None,
        )
        if twin is None:
            accepted[project].append(outcome)
            continue
        outcome["status"] = "filtered"
        outcome["filter"] = {
            "stage": "diversity",
            "reason": f"near-duplicate of {twin['id']} ({(twin.get('spec') or {}).get('title')})",
            "duplicate_of": twin["id"],
        }


@register_taskgen(
    METHOD_NAME, description=DESCRIPTION, purpose="eval", scorer="script", version=METHOD_VERSION
)
def generate_diverse_judged(
    dataset: TraceDataset,
    /,
    *,
    taskset_id: str,
    out_dir: Path,
    projects: int = 5,
    per_project: int = 20,
    total: int | None = None,
    project_ids: Sequence[str] | None = None,
    seed: int = 0,
    harness: str = DEFAULT_HARNESS,
    model: str = DEFAULT_MODEL,
    reviewer_model: str | None = None,
    generator: Agent | None = None,
    reviewer: Agent | None = None,
    timeout: int = 1800,
    baseline_timeout: int = 600,
    repo_root: Path | None = None,
    max_transcript_chars: int = _DEFAULT_TRANSCRIPT_LIMIT,
    concurrency: int = 4,
    baseline_concurrency: int = 2,
    retries: int = 1,
    log: Callable[[str], None] | None = None,
    **_: Any,
) -> TaskGenResult:
    """Sample ``dataset`` by project, run the four-stage pipeline, and publish kept tasks.

    Re-running with the same ``out_dir`` and sampling options resumes from
    ``<out_dir>/pipeline``; agent calls and baselines that already finished are reused.
    """
    gen = generator or default_generator(harness=harness, model=model, timeout=timeout)
    rev = reviewer or default_reviewer(harness=harness, model=reviewer_model or model, timeout=timeout)
    plan = sample_by_project(
        dataset, projects=projects, per_project=per_project, total=total,
        project_ids=project_ids, seed=seed,
    )
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    traces = {task_id_for(trace): trace for trace in plan.traces}
    inputs = [
        {"id": task_id, "trace_key": trace.key, "record": trace.record.to_dict()}
        for task_id, trace in traces.items()
    ]
    report = build_pipeline(
        concurrency=concurrency, baseline_concurrency=baseline_concurrency, retries=retries
    ).run(
        inputs,
        run_dir=out_dir / "pipeline",
        params={
            "generator": gen,
            "reviewer": rev,
            "archive_root": str(dataset.layout.root),
            "repo_root": str(repo_root) if repo_root is not None else None,
            "transcript_limit": max_transcript_chars,
            "baseline_timeout": baseline_timeout,
        },
        log=log,
    )

    outcomes = {outcome["id"]: dict(outcome) for outcome in report.results}
    failures = {failure["key"]: failure for failure in report.failures}
    drop_near_duplicates(
        list(outcomes.values()),
        {task_id: trace.record.project.get("id") for task_id, trace in traces.items()},
    )

    staged = {name: out_dir / f".{name}.staging-{uuid.uuid4().hex[:8]}" for name in ("tasks", "filtered")}
    for path in staged.values():
        path.mkdir()
    decisions: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    filtered: list[dict[str, Any]] = []
    try:
        for task_id, trace in traces.items():
            decision: dict[str, Any] = {
                "trace_key": trace.key, "task_id": task_id, "project": trace.record.project.get("id"),
            }
            outcome = outcomes.get(task_id)
            if outcome is None:
                status, reason = _failure_decision(failures.get(task_id, {"error": "no pipeline output"}))
                decisions.append({**decision, "status": status, "reason": reason})
                continue
            start = outcome.get("start") or outcome["default_start"]
            decision.update(
                status=outcome["status"],
                reason=(outcome.get("filter") or {}).get("reason") or outcome["answer"],
                start_commit=start["sha"],
                start_commit_source=start["source"],
                agent_dir=relative(outcome["agent_dir"], out_dir),
            )
            if outcome.get("spec"):
                decision["title"] = outcome["spec"]["title"]
            if outcome.get("filter"):
                decision["filter_stage"] = outcome["filter"]["stage"]
            decisions.append(decision)
            if outcome["status"] not in ("task", "filtered"):
                continue
            record = _task_record(trace, outcome, gen, out_dir)
            review_info = dict(outcome.get("review") or {})
            if review_info:
                review_info["agent_dir"] = relative(review_info["agent_dir"], out_dir)
                review_info["harness"] = rev.harness
                review_info["model"] = rev.model or None
            record.update(review=review_info or None, baseline=outcome.get("baseline"),
                          filter=outcome.get("filter"))
            bucket = "tasks" if outcome["status"] == "task" else "filtered"
            task_dir = staged[bucket] / task_id
            task_dir.mkdir()
            for name in (PROBLEM_FILE, GRADER_FILE):
                shutil.copyfile(Path(outcome["files_dir"]) / name, task_dir / name)
            atomic_write_text(task_dir / TASK_FILE, json.dumps(record, indent=2) + "\n")
            (tasks if bucket == "tasks" else filtered).append(record)
        for name, path in staged.items():
            replace_dir(path, out_dir / name)
    except BaseException:
        for path in staged.values():
            shutil.rmtree(path, ignore_errors=True)
        raise

    counts = Counter(decision["status"] for decision in decisions)
    filter_counts = Counter(d.get("filter_stage") for d in decisions if d["status"] == "filtered")
    manifest = {
        "method": METHOD_NAME,
        "method_version": METHOD_VERSION,
        "taskset_id": taskset_id,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "generator": {
            "harness": gen.harness,
            "model": gen.model or None,
            "ghostlab_version": getattr(ghostlab, "__version__", None),
        },
        "reviewer": {"harness": rev.harness, "model": rev.model or None},
        "sampling": {
            "projects": projects, "per_project": per_project, "total": total,
            "project_ids": list(project_ids) if project_ids else None, "seed": seed,
            **plan.to_dict(),
        },
        "pipeline": {"run_dir": "pipeline", "stages": report.stages},
        "trace_count": len(decisions),
        "task_count": len(tasks),
        "decision_counts": dict(sorted(counts.items())),
        "filter_counts": dict(sorted((str(k), v) for k, v in filter_counts.items())),
        "kind_counts": dict(sorted(Counter((t.get("review") or {}).get("kind") for t in tasks).items(),
                                   key=lambda kv: str(kv[0]))),
        "grader_contract": {
            "command": GRADER_COMMAND,
            "stdout": "last line is JSON {score: 0..1, passed: bool, checks: [...]}",
            "exit_code": "0 when grading completed; non-zero when the grader failed",
        },
    }
    atomic_write_text(out_dir / "tasks.jsonl", jsonl(tasks))
    atomic_write_text(out_dir / "filtered.jsonl", jsonl(filtered))
    atomic_write_text(out_dir / "decisions.jsonl", jsonl(decisions))
    atomic_write_text(out_dir / "manifest.json", json.dumps(manifest, indent=2) + "\n")
    keys = tuple(trace.key for trace in plan.traces)
    return TaskGenResult(METHOD_NAME, out_dir, len(tasks), keys, manifest=manifest)
