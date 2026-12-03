"""One-shot eval: an agent reads one trace and writes a problem, a grader, and a start commit.

For every trace in ``D_t`` a Ghostlab agent receives the transcript and decides
whether the session holds a gradable piece of work. It either declines (``NO``)
or writes ``problem.md``, ``grader.py`` and ``task.json``.

The work runs as a Ghostlab :class:`~ghostlab.Pipeline` with two stages, so every
trace and every agent call is checkpointed and a re-run resumes:

* ``prepare``: render the transcript, resolve the repository and default start
  commit, and lay out the agent's workspace.
* ``generate``: one ``ctx.run`` of the ``generator`` agent, then validation. Output
  that fails validation raises, so Ghostlab retries with a fresh agent call.

Retro then publishes the taskset from the pipeline results:

    <out_dir>/manifest.json
    <out_dir>/tasks.jsonl            one record per accepted task
    <out_dir>/decisions.jsonl        one record per trace: task | ineligible | invalid | failed
    <out_dir>/tasks/<task_id>/       problem.md, grader.py, task.json
    <out_dir>/pipeline/              the Ghostlab run directory (checkpoints, agent traces)
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import ghostlab  # type: ignore[import-untyped]
from ghostlab import Agent, Pipeline, stage

from ....catalog.models import SessionRecord
from ....schema import NormalizedEvent
from ....storage import Layout
from ....utils import atomic_write_text, event_text, event_tool_input, event_tool_output, truncate
from ...api import TaskGenResult, register_taskgen
from ...common.git_state import (
    canonical_remote,
    commit_exists,
    first_mutating_index,
    load_captured_start,
    resolve_rev,
    rollout_head_observations,
    run_git,
)
from ...common.git_state import repo_root as find_repo_root
from ...dataset import Trace, TraceDataset
from .prompt import (
    GRADER_FILE,
    INSTRUCTIONS,
    OUTPUT_DIR,
    OUTPUT_FILES,
    PROBLEM_FILE,
    PROMPT,
    TASK_FILE,
)

METHOD_NAME = "one-shot"
METHOD_VERSION = 1

DESCRIPTION = (
    "An agent reads one trace and either declines (NO) or writes a concrete problem, a runnable "
    "grader script (optionally judging with a Ghostlab agent), and the start commit to solve from."
)

DEFAULT_CLAUDE_OPTIONS: Mapping[str, Any] = {
    "permission_mode": "acceptEdits",
    "allow_tools": [
        "Read",
        "Write",
        "Edit",
        "Glob",
        "Grep",
        "Bash(git -C:*)",
        "Bash(ls:*)",
        "Bash(python3 -m py_compile:*)",
    ],
}

DEFAULT_HARNESS = "copilot"
DEFAULT_MODEL = "mai-code-2-flash"
_READ_ONLY_REPO_DENY = [
    "shell(git push)",
    "shell(git commit)",
    "shell(git checkout)",
    "shell(git switch)",
    "shell(git reset)",
    "shell(git stash)",
    "shell(git clean)",
    "shell(rm)",
]
DEFAULT_HARNESS_OPTIONS: Mapping[str, Mapping[str, Any]] = {
    "claude": DEFAULT_CLAUDE_OPTIONS,
    "copilot": {"no_custom_instructions": True, "deny_tools": _READ_ONLY_REPO_DENY},
}

GRADER_COMMAND = "python grader.py --repo <solver-worktree> [--answer <answer-file>]"

_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_DECLINE = re.compile(r"^[\W_]*no\b[\W_]*(.*)$", re.IGNORECASE)
_EVENT_TEXT_LIMIT = 4000
_DEFAULT_TRANSCRIPT_LIMIT = 300_000


@dataclass(frozen=True)
class StartCommit:
    sha: str | None
    source: str
    event_id: str | None = None


class InvalidTaskOutput(ValueError):
    """The generator accepted a trace but its files break the task contract."""


def task_id_for(trace: Trace) -> str:
    return "oneshot-" + hashlib.sha256(trace.key.encode()).hexdigest()[:12]


def default_agent(
    *, harness: str = DEFAULT_HARNESS, model: str = DEFAULT_MODEL, timeout: int = 1800
) -> Agent:
    return Agent(
        harness=harness,
        name="oneshot-taskgen",
        model=model,
        instructions=INSTRUCTIONS,
        options=dict(DEFAULT_HARNESS_OPTIONS.get(harness, {})),
        timeout=timeout,
        sandbox="local",
    )


def _normalize_remote(value: str | None) -> str | None:
    if not value:
        return None
    text = value.strip().lower()
    scp = re.match(r"^[^@/:]+@([^:/]+):(.+)$", text)
    if scp:
        text = f"{scp.group(1)}/{scp.group(2)}"
    text = re.sub(r"^[a-z+]+://([^@/]+@)?", "", text)
    return text.removesuffix(".git").rstrip("/")


def resolve_repo(trace: Trace, repo_root: Path | None) -> Path | None:
    """The local checkout of the trace's repository, matched by remote when both know one."""
    remote = _normalize_remote(trace.record.git.get("remote"))
    recorded = trace.record.git.get("root")
    candidates = [repo_root] if repo_root is not None else []
    if recorded:
        candidates.append(Path(recorded))
    for candidate in candidates:
        root = find_repo_root(candidate)
        if root is None:
            continue
        if remote is None or _normalize_remote(canonical_remote(root)) in (None, remote):
            return root
    return None


def resolve_start_commit(trace: Trace, repo: Path | None) -> StartCommit:
    """Best available start state: captured, then observed in the rollout, then inferred by time."""

    def usable(sha: str | None) -> bool:
        return bool(sha) and (repo is None or commit_exists(repo, sha or ""))

    captured = load_captured_start(trace.layout.raw_dir(trace.host, trace.session_id))
    if captured is not None and usable(captured.head_sha):
        return StartCommit(captured.head_sha, "captured_start")
    events = trace.events
    for sha, event_id in rollout_head_observations(events, before_index=first_mutating_index(events)):
        if usable(sha):
            return StartCommit(sha, "observed_head", event_id)
    started_at = trace.record.started_at
    if repo is not None and started_at:
        branch = trace.record.git.get("branch")
        refs = [f"origin/{branch}", branch] if branch else []
        for ref in [*refs, "HEAD"]:
            if not resolve_rev(repo, ref):
                continue
            sha = run_git(repo, "rev-list", "-1", f"--before={started_at}", ref, check=False)
            if _HEX40.match(sha):
                return StartCommit(sha, f"inferred_before_start:{ref}")
    return StartCommit(None, "unresolved")


def render_transcript(events: Sequence[NormalizedEvent], limit: int = _DEFAULT_TRANSCRIPT_LIMIT) -> str:
    """A compact transcript in which every event is addressable by its ``event_id``."""
    blocks: list[str] = []
    for event in events:
        header = f"### [{event.event_id}] {event.event_type} · {event.actor}"
        if event.timestamp:
            header += f" · {event.timestamp}"
        parts = [header]
        text = event_text(event)
        if text:
            parts.append(truncate(text, _EVENT_TEXT_LIMIT))
        tool_input = event_tool_input(event)
        if tool_input not in (None, "", {}, []):
            parts.append("input: " + truncate(_as_text(tool_input), _EVENT_TEXT_LIMIT))
        tool_output = event_tool_output(event)
        if tool_output not in (None, "", {}, []):
            parts.append("output: " + truncate(_as_text(tool_output), _EVENT_TEXT_LIMIT))
        blocks.append("\n".join(parts))
    transcript = "\n\n".join(blocks) + "\n"
    if len(transcript) <= limit:
        return transcript
    head = transcript[: limit // 2]
    tail = transcript[-(limit // 2) :]
    omitted = len(transcript) - len(head) - len(tail)
    return f"{head}\n\n[... {omitted} characters omitted ...]\n\n{tail}"


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def _trace_metadata(trace: Trace, repo: Path | None, start: StartCommit) -> dict[str, Any]:
    record = trace.record
    return {
        "trace_key": trace.key,
        "host": trace.host,
        "session_id": trace.session_id,
        "project": record.project.get("id"),
        "started_at": record.started_at,
        "ended_at": record.ended_at,
        "first_prompt": record.first_prompt,
        "repository": {
            "path": str(repo) if repo else None,
            "remote": record.git.get("remote"),
            "branch": record.git.get("branch"),
        },
        "default_start_commit": {
            "sha": start.sha,
            "source": start.source,
            "event_id": start.event_id,
        },
    }


def _accept_answer(answer: str) -> tuple[bool, str]:
    line = next((ln.strip() for ln in (answer or "").splitlines() if ln.strip()), "")
    declined = _DECLINE.match(line)
    if declined:
        return False, declined.group(1).strip() or "agent declined"
    return True, line


def _validate_output(
    files_dir: Path,
    *,
    trace: Trace,
    repo: Path | None,
    default_start: StartCommit,
) -> tuple[dict[str, Any], StartCommit]:
    missing = [name for name in OUTPUT_FILES if not (files_dir / name).is_file()]
    if missing:
        raise InvalidTaskOutput(f"agent did not write {', '.join(missing)}")
    problem = (files_dir / PROBLEM_FILE).read_text(encoding="utf-8").strip()
    if not problem:
        raise InvalidTaskOutput("problem.md is empty")
    grader_source = (files_dir / GRADER_FILE).read_text(encoding="utf-8")
    try:
        compile(grader_source, "grader.py", "exec")
    except SyntaxError as exc:
        raise InvalidTaskOutput(f"grader.py does not compile: {exc}") from None
    try:
        spec = json.loads((files_dir / TASK_FILE).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise InvalidTaskOutput(f"task.json is not JSON: {exc}") from None
    if not isinstance(spec, dict) or not str(spec.get("title") or "").strip():
        raise InvalidTaskOutput("task.json must be an object with a title")

    known_ids = {event.event_id for event in trace.events}
    claimed = spec.get("evidence_event_ids") or []
    if not isinstance(claimed, list):
        raise InvalidTaskOutput("evidence_event_ids must be a list")
    evidence = [str(e) for e in claimed if str(e) in known_ids]
    if not evidence:
        raise InvalidTaskOutput("task.json cites no event ids from the trace")

    requested = spec.get("start_commit")
    if requested:
        sha = str(requested).strip().lower()
        if not _HEX40.match(sha):
            raise InvalidTaskOutput(f"start_commit {requested!r} is not a 40-character SHA")
        if repo is not None and not commit_exists(repo, sha):
            raise InvalidTaskOutput(f"start_commit {sha} does not exist in {repo}")
        if sha == default_start.sha:
            start = default_start
        else:
            start = StartCommit(sha, "agent" if repo is not None else "agent_unverified")
    else:
        start = default_start
    if not start.sha:
        raise InvalidTaskOutput("no start commit: the agent gave none and none could be resolved")

    return {
        "title": str(spec["title"]).strip(),
        "summary": str(spec.get("summary") or "").strip(),
        "grading": str(spec.get("grading") or "").strip(),
        "uses_model_judge": bool(spec.get("uses_model_judge")),
        "evidence_event_ids": evidence,
        "dropped_evidence_event_ids": [str(e) for e in claimed if str(e) not in known_ids],
    }, start


def _start_dict(start: StartCommit) -> dict[str, Any]:
    return {"sha": start.sha, "source": start.source, "event_id": start.event_id}


def _start_from(value: Mapping[str, Any]) -> StartCommit:
    return StartCommit(value.get("sha"), str(value.get("source")), value.get("event_id"))


def _trace(params: Mapping[str, Any], item: Mapping[str, Any]) -> Trace:
    layout = Layout(Path(params["archive_root"]))
    return Trace(layout=layout, record=SessionRecord.from_dict(item["record"]))


def _optional_path(value: Any) -> Path | None:
    return Path(value) if value else None


def prepare(ctx: Any, item: Mapping[str, Any]) -> dict[str, Any]:
    """Stage 1: the agent's workspace (transcript + metadata) and the default start commit."""
    trace = _trace(ctx.params, item)
    repo = resolve_repo(trace, _optional_path(ctx.params.get("repo_root")))
    start = resolve_start_commit(trace, repo)
    workspace = Path(ctx.dir) / "workspace"
    (workspace / OUTPUT_DIR).mkdir(parents=True, exist_ok=True)
    limit = int(ctx.params.get("transcript_limit") or _DEFAULT_TRANSCRIPT_LIMIT)
    atomic_write_text(workspace / "trace.md", render_transcript(trace.events, limit))
    atomic_write_text(
        workspace / "trace.json", json.dumps(_trace_metadata(trace, repo, start), indent=2) + "\n"
    )
    return {
        **item,
        "workspace": str(workspace),
        "repo": str(repo) if repo else None,
        "default_start": _start_dict(start),
    }


def generate_task(ctx: Any, item: Mapping[str, Any]) -> dict[str, Any]:
    """Stage 2: one generator call, then validation; invalid output raises so Ghostlab retries."""
    agent = ctx.agent("generator").with_(workspace=Path(item["workspace"]))
    if agent.harness == "copilot" and item["repo"]:
        dirs = [*agent.options.get("add_dirs", []), item["repo"]]
        agent = agent.with_(options={**agent.options, "add_dirs": dirs})
    result = ctx.run(agent, PROMPT, collect=tuple(f"{OUTPUT_DIR}/{name}" for name in OUTPUT_FILES))
    accepted, reason = _accept_answer(result.answer)
    decided = {
        "id": item["id"],
        "trace_key": item["trace_key"],
        "answer": reason,
        "agent_dir": str(result.dir),
        "default_start": item["default_start"],
        "repo": item["repo"],
    }
    if not accepted:
        return {**decided, "status": "ineligible"}
    files_dir = Path(result.dir) / "files" / OUTPUT_DIR
    spec, start = _validate_output(
        files_dir,
        trace=_trace(ctx.params, item),
        repo=_optional_path(item["repo"]),
        default_start=_start_from(item["default_start"]),
    )
    return {**decided, "status": "task", "files_dir": str(files_dir), "spec": spec,
            "start": _start_dict(start)}


def build_pipeline(*, concurrency: int = 1, retries: int = 1) -> Any:
    version = str(METHOD_VERSION)
    return Pipeline(
        "retro-one-shot",
        [
            stage(prepare, version=version),
            stage(generate_task, name="generate", concurrency=concurrency, retries=retries,
                  version=version),
        ],
    )


def _relative(path: str | Path, root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


def _task_record(trace: Trace, outcome: Mapping[str, Any], agent: Agent, out_dir: Path) -> dict[str, Any]:
    task_id = outcome["id"]
    spec = outcome["spec"]
    start = outcome["start"]
    return {
        "task_id": task_id,
        **{k: spec[k] for k in ("title", "summary", "grading", "uses_model_judge")},
        "problem": f"tasks/{task_id}/{PROBLEM_FILE}",
        "grader": f"tasks/{task_id}/{GRADER_FILE}",
        "grader_command": GRADER_COMMAND,
        "start_commit": start["sha"],
        "start_commit_source": start["source"],
        "start_commit_event_id": start["event_id"],
        "repository": {
            "remote": trace.record.git.get("remote"),
            "remote_url": trace.record.git.get("remote_url"),
            "path": outcome["repo"],
        },
        "source": {
            "trace_key": trace.key,
            "host": trace.host,
            "session_id": trace.session_id,
            "project": trace.record.project.get("id"),
            "started_at": trace.record.started_at,
            "evidence_event_ids": spec["evidence_event_ids"],
            "dropped_evidence_event_ids": spec["dropped_evidence_event_ids"],
        },
        "generator": {
            "harness": agent.harness,
            "model": agent.model or None,
            "answer": outcome["answer"],
            "agent_dir": _relative(outcome["agent_dir"], out_dir),
        },
    }


def _failure_decision(failure: Mapping[str, Any]) -> tuple[str, str]:
    error = str(failure.get("error") or "")
    marker = f"{InvalidTaskOutput.__name__}: "
    if marker in error:
        return "invalid", error.split(marker, 1)[1]
    return "failed", f"{failure.get('stage')}: {error}"


def _replace_dir(staged: Path, target: Path) -> None:
    backup = target.with_name(f".{target.name}.old-{uuid.uuid4().hex[:8]}")
    if target.exists():
        target.rename(backup)
    try:
        staged.rename(target)
    except BaseException:
        if backup.exists():
            backup.rename(target)
        raise
    shutil.rmtree(backup, ignore_errors=True)


def _jsonl(rows: Sequence[Mapping[str, Any]]) -> str:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)



@register_taskgen(
    METHOD_NAME, description=DESCRIPTION, purpose="eval", scorer="script", version=METHOD_VERSION
)
def generate_one_shot(
    dataset: TraceDataset,
    /,
    *,
    taskset_id: str,
    out_dir: Path,
    agent: Agent | None = None,
    harness: str = DEFAULT_HARNESS,
    model: str = DEFAULT_MODEL,
    timeout: int = 1800,
    repo_root: Path | None = None,
    max_transcript_chars: int = _DEFAULT_TRANSCRIPT_LIMIT,
    concurrency: int = 1,
    retries: int = 1,
    log: Callable[[str], None] | None = None,
    **_: Any,
) -> TaskGenResult:
    """Run the Ghostlab pipeline over ``dataset`` and publish the accepted tasks.

    ``agent`` (a ``ghostlab.Agent``) overrides ``harness``/``model``/``timeout`` and must
    carry its own instructions (``prompt.INSTRUCTIONS`` is the default). Re-running with
    the same ``out_dir`` resumes from ``<out_dir>/pipeline``.
    """
    generator = agent if agent is not None else default_agent(harness=harness, model=model, timeout=timeout)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    traces = {task_id_for(trace): trace for trace in dataset}
    inputs = [
        {"id": task_id, "trace_key": trace.key, "record": trace.record.to_dict()}
        for task_id, trace in traces.items()
    ]
    report = build_pipeline(concurrency=concurrency, retries=retries).run(
        inputs,
        run_dir=out_dir / "pipeline",
        params={
            "generator": generator,
            "archive_root": str(dataset.layout.root),
            "repo_root": str(repo_root) if repo_root is not None else None,
            "transcript_limit": max_transcript_chars,
        },
        log=log,
    )

    outcomes = {outcome["id"]: outcome for outcome in report.results}
    failures = {failure["key"]: failure for failure in report.failures}
    staged_tasks = out_dir / f".tasks.staging-{uuid.uuid4().hex[:8]}"
    staged_tasks.mkdir()
    decisions: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    try:
        for task_id, trace in traces.items():
            decision: dict[str, Any] = {"trace_key": trace.key, "task_id": task_id}
            outcome = outcomes.get(task_id)
            if outcome is None:
                status, reason = _failure_decision(failures.get(task_id, {"error": "no pipeline output"}))
                decisions.append({**decision, "status": status, "reason": reason})
                continue
            start = outcome.get("start") or outcome["default_start"]
            decision.update(
                status=outcome["status"],
                reason=outcome["answer"],
                start_commit=start["sha"],
                start_commit_source=start["source"],
                agent_dir=_relative(outcome["agent_dir"], out_dir),
            )
            decisions.append(decision)
            if outcome["status"] != "task":
                continue
            record = _task_record(trace, outcome, generator, out_dir)
            task_dir = staged_tasks / task_id
            task_dir.mkdir()
            for name in (PROBLEM_FILE, GRADER_FILE):
                shutil.copyfile(Path(outcome["files_dir"]) / name, task_dir / name)
            atomic_write_text(task_dir / TASK_FILE, json.dumps(record, indent=2) + "\n")
            tasks.append(record)
        _replace_dir(staged_tasks, out_dir / "tasks")
    except BaseException:
        shutil.rmtree(staged_tasks, ignore_errors=True)
        raise

    counts: dict[str, int] = {}
    for decision in decisions:
        counts[decision["status"]] = counts.get(decision["status"], 0) + 1
    manifest = {
        "method": METHOD_NAME,
        "method_version": METHOD_VERSION,
        "taskset_id": taskset_id,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "generator": {
            "harness": generator.harness,
            "model": generator.model or None,
            "ghostlab_version": getattr(ghostlab, "__version__", None),
        },
        "pipeline": {"run_dir": "pipeline", "stages": report.stages},
        "trace_count": len(decisions),
        "task_count": len(tasks),
        "decision_counts": dict(sorted(counts.items())),
        "grader_contract": {
            "command": GRADER_COMMAND,
            "stdout": "last line is JSON {score: 0..1, passed: bool, checks: [...]}",
            "exit_code": "0 when grading completed; non-zero when the grader failed",
        },
    }
    atomic_write_text(out_dir / "tasks.jsonl", _jsonl(tasks))
    atomic_write_text(out_dir / "decisions.jsonl", _jsonl(decisions))
    atomic_write_text(out_dir / "manifest.json", json.dumps(manifest, indent=2) + "\n")
    return TaskGenResult(METHOD_NAME, out_dir, len(tasks), tuple(dataset.keys()), manifest=manifest)
