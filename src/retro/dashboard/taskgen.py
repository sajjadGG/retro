"""Dashboard projection of taskgen runs (sets of tasks) and evals (curated task lists).

The index shard lists every run with its per-trace decisions and every eval
with its resolved tasks. One detail shard per run carries the problem
statements, grader source and the evidence events each task cites. All text
goes through :func:`retro.dashboard.redact.redact`.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..schema import read_events
from ..storage import Layout
from ..taskgen.library import Eval, Run, eval_tasks, list_evals, list_runs
from ..taskgen.runner import list_eval_runs
from ..utils import event_text, event_tool_input, event_tool_output
from .inputs import CatalogView, SessionRecord
from .redact import redact
from .shards import write_js

INDEX_REF = {"name": "taskgen-index", "file": "data/taskgen/index.js"}
DECISION_ORDER = ("task", "filtered", "ineligible", "invalid", "failed")
MAX_PROBLEM_CHARS = 20_000
MAX_GRADER_CHARS = 60_000
MAX_EVIDENCE_CHARS = 1_200
MAX_PROMPT_CHARS = 400


@dataclass
class TaskgenView:
    runs: list[dict[str, Any]] = field(default_factory=list)
    details: dict[str, dict[str, Any]] = field(default_factory=dict)
    evals: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def task_count(self) -> int:
        return sum(int(run.get("task_count") or 0) for run in self.runs)


def _ref(run_id: str) -> dict[str, str]:
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:16]
    return {"name": f"taskgen-run:{digest}", "file": f"data/taskgen/run-{digest}.js"}


def _read_text(path: Path, limit: int) -> str | None:
    if not path.is_file():
        return None
    raw = path.read_text(encoding="utf-8", errors="replace")
    return redact(raw, limit, multiline=True, preserve_code=True)


def _event_excerpt(event: Any) -> str:
    parts = [event_text(event)]
    for value in (event_tool_input(event), event_tool_output(event)):
        if value in (None, "", {}, []):
            continue
        parts.append(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str))
    text = "\n".join(p for p in parts if p)
    return redact(text, MAX_EVIDENCE_CHARS, multiline=True, preserve_code=True) or ""


def _evidence(layout: Layout, trace_key: str, ids: list[str]) -> list[dict[str, Any]]:
    host, _, session_id = trace_key.partition("/")
    try:
        path: Path | None = layout.normalized_path(host, session_id)
    except ValueError:
        path = None
    wanted = set(ids)
    found: dict[str, dict[str, Any]] = {}
    if path is not None and wanted and path.is_file():
        for event in read_events(path):
            if event.event_id in wanted:
                found[event.event_id] = {
                    "event_id": event.event_id,
                    "sequence": event.sequence,
                    "actor": event.actor,
                    "event_type": event.event_type,
                    "timestamp": event.timestamp,
                    "text": _event_excerpt(event),
                }
    return [found.get(event_id, {"event_id": event_id, "missing": True}) for event_id in ids]


def _session(record: SessionRecord | None) -> dict[str, Any]:
    if record is None:
        return {"captured": False}
    return {
        "captured": not record.excluded,
        "project": record.project.id,
        "project_name": record.project.name,
        "started_at": record.started_at,
        "agent": record.agent,
        "prompt": redact(record.first_prompt, MAX_PROMPT_CHARS),
    }


def _review(review: Any) -> dict[str, Any] | None:
    if not isinstance(review, dict):
        return None
    return {
        "verdict": review.get("verdict"),
        "kind": review.get("kind"),
        "difficulty": review.get("difficulty"),
        "scores": review.get("scores") or {},
        "total": review.get("total"),
        "issues": [redact(issue, 400) for issue in review.get("issues") or []],
        "reason": redact(review.get("reason"), 1000, multiline=True),
        "model": review.get("model"),
        "harness": review.get("harness"),
    }


def _baseline(baseline: Any) -> dict[str, Any] | None:
    if not isinstance(baseline, dict):
        return None
    return {
        "status": baseline.get("status"),
        "passed": baseline.get("passed"),
        "score": baseline.get("score"),
        "exit_code": baseline.get("exit_code"),
        "reason": redact(baseline.get("reason"), 400),
        "stdout_tail": redact(baseline.get("stdout_tail"), 1500, multiline=True, preserve_code=True),
        "stderr_tail": redact(baseline.get("stderr_tail"), 1500, multiline=True, preserve_code=True),
    }


def _task_detail(layout: Layout, run: Run, row: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    task_dir = run.task_dir(row["task_id"])
    grader = _read_text(task_dir / "grader.py", MAX_GRADER_CHARS)
    source = task.get("source") or {}
    evidence_ids = [str(e) for e in source.get("evidence_event_ids") or []]
    generator = task.get("generator") or {}
    return {
        **row,
        "summary": redact(task.get("summary"), 2000, multiline=True),
        "grading": redact(task.get("grading"), 2000, multiline=True),
        "problem": _read_text(task_dir / "problem.md", MAX_PROBLEM_CHARS),
        "grader": grader,
        "grader_lines": grader.count("\n") + 1 if grader else 0,
        "grader_command": task.get("grader_command"),
        "start_commit_event_id": task.get("start_commit_event_id"),
        "repository": task.get("repository") or {},
        "generator": generator,
        "evidence": _evidence(layout, row["trace_key"], evidence_ids),
        "dropped_evidence": source.get("dropped_evidence_event_ids") or [],
        "review": _review(task.get("review")),
        "baseline": _baseline(task.get("baseline")),
        "files": {
            "dir": str(task_dir),
            "agent_dir": str(run.path / str(generator.get("agent_dir") or "")),
        },
    }


def _run(layout: Layout, run: Run, records: dict[str, SessionRecord], view: TaskgenView) -> None:
    tasks = run.all_tasks()
    decisions = run.decisions() or [
        {"trace_key": (t.get("source") or {}).get("trace_key"), "task_id": task_id, "status": "task"}
        for task_id, t in tasks.items()
    ]
    rows = []
    details: dict[str, Any] = {}
    for decision in decisions:
        trace_key = str(decision.get("trace_key") or "")
        task_id = str(decision.get("task_id"))
        task = tasks.get(task_id)
        row = {
            "task_id": task_id,
            "ref": f"{run.id}/{task_id}",
            "trace_key": trace_key,
            "status": decision.get("status"),
            "reason": redact(decision.get("reason"), 600),
            "start_commit": decision.get("start_commit") or (task or {}).get("start_commit"),
            "start_commit_source": (
                decision.get("start_commit_source") or (task or {}).get("start_commit_source")
            ),
            "title": redact(task.get("title") if task else decision.get("title"), 300),
            "filter_stage": decision.get("filter_stage"),
            "kind": ((task or {}).get("review") or {}).get("kind"),
            "review_total": ((task or {}).get("review") or {}).get("total"),
            "uses_model_judge": bool(task.get("uses_model_judge")) if task else None,
            "evidence_count": len((task or {}).get("source", {}).get("evidence_event_ids") or []),
            **_session(records.get(trace_key)),
        }
        if task is not None:
            details[task_id] = _task_detail(layout, run, row, task)
            row["grader_lines"] = details[task_id]["grader_lines"]
            row["has_detail"] = True
        rows.append(row)
    counts = {status: 0 for status in DECISION_ORDER}
    for row in rows:
        counts[str(row["status"])] = counts.get(str(row["status"]), 0) + 1
    manifest = run.manifest
    view.runs.append({
        "id": run.id,
        "method": run.method,
        "path": str(run.path),
        "created_at": run.created_at,
        "generator": manifest.get("generator") or {},
        "reviewer": manifest.get("reviewer"),
        "sampling": manifest.get("sampling"),
        "kind_counts": manifest.get("kind_counts"),
        "stages": (manifest.get("pipeline") or {}).get("stages") or [],
        "trace_count": len(rows),
        "task_count": sum(1 for row in rows if row["status"] == "task"),
        "decision_counts": counts,
        "decisions": rows,
        "ref": _ref(run.id),
    })
    view.details[run.id] = {"id": run.id, "tasks": details}


def project_eval(layout: Layout, item: Eval) -> dict[str, Any]:
    tasks = []
    for entry in eval_tasks(layout, item):
        task = entry["task"] or {}
        source = task.get("source") or {}
        tasks.append({
            "ref": entry["ref"],
            "run_id": entry["run_id"],
            "task_id": entry["task_id"],
            "added_at": entry.get("added_at"),
            "missing": entry["missing"],
            "title": redact(task.get("title"), 300),
            "project": source.get("project"),
            "trace_key": source.get("trace_key"),
            "start_commit": task.get("start_commit"),
            "uses_model_judge": bool(task.get("uses_model_judge")),
        })
    runs = []
    for run in list_eval_runs(layout, item.id):
        results = {}
        for result in run.results():
            checks = result.get("checks") or []
            results[str(result.get("ref"))] = {
                "status": result.get("status"),
                "passed": bool(result.get("passed")),
                "score": result.get("score"),
                "checks_passed": sum(1 for c in checks if isinstance(c, dict) and c.get("passed")),
                "checks": len(checks),
                "agent_seconds": result.get("agent_seconds"),
                "patch_lines": result.get("patch_lines"),
                "error": redact(result.get("error") or result.get("agent_error"), 400),
            }
        runs.append({
            "label": run.label,
            "created_at": run.manifest.get("created_at"),
            "agent": run.manifest.get("agent") or {},
            "summary": run.manifest.get("summary") or {},
            "results": results,
        })
    return {
        "id": item.id,
        "name": redact(item.name, 200),
        "description": redact(item.description, 2000, multiline=True),
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        "tasks": tasks,
        "runs": runs,
    }


def project_evals(layout: Layout) -> list[dict[str, Any]]:
    return [project_eval(layout, item) for item in list_evals(layout)]


def read_taskgen(layout: Layout, catalog: CatalogView | None = None) -> TaskgenView:
    view = TaskgenView()
    records = catalog.by_key() if catalog is not None else {}
    for run in list_runs(layout):
        try:
            _run(layout, run, records, view)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            view.warnings.append(f"{run.id}: {exc}")
    view.evals = project_evals(layout)
    return view


def write_taskgen(view: TaskgenView, data_dir: Path) -> dict[str, Any]:
    write_js(data_dir / "taskgen" / "index.js", INDEX_REF["name"], {
        "runs": view.runs,
        "evals": view.evals,
        "warnings": view.warnings,
    })
    for run in view.runs:
        ref = run["ref"]
        write_js(data_dir / ref["file"].removeprefix("data/"), ref["name"], view.details[run["id"]])
    return {
        "index": INDEX_REF,
        "runs": len(view.runs),
        "tasks": view.task_count,
        "evals": len(view.evals),
        "warnings": len(view.warnings),
    }
