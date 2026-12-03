"""Dashboard projection of ``one-shot`` tasksets (``retro.taskgen.methods.oneshot_eval``).

A one-shot taskset lives at ``benchmarks/<taskset_id>`` with ``manifest.json``
(``method == "one-shot"``), ``decisions.jsonl``, ``tasks.jsonl`` and
``tasks/<task_id>/{problem.md,grader.py,task.json}``. The index shard lists every
taskset with its per-trace decisions; one detail shard per taskset carries the
problem statements, grader source and the evidence events each task cites.
Text is passed through the same secret redaction the benchmark views use.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..schema import read_events
from ..storage import Layout
from ..utils import event_text, event_tool_input, event_tool_output
from .benchmarks import _text
from .inputs import CatalogView, SessionRecord
from .shards import write_js

METHOD = "one-shot"
INDEX_REF = {"name": "oneshot-index", "file": "data/oneshot/index.js"}
DECISION_ORDER = ("task", "ineligible", "invalid", "failed")
MAX_PROBLEM_CHARS = 20_000
MAX_GRADER_CHARS = 60_000
MAX_EVIDENCE_CHARS = 1_200
MAX_PROMPT_CHARS = 400


@dataclass
class OneShotView:
    tasksets: list[dict[str, Any]] = field(default_factory=list)
    details: dict[str, dict[str, Any]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def task_count(self) -> int:
        return sum(int(taskset.get("task_count") or 0) for taskset in self.tasksets)


def _ref(taskset_id: str) -> dict[str, str]:
    digest = hashlib.sha256(taskset_id.encode("utf-8")).hexdigest()[:16]
    return {"name": f"oneshot-taskset:{digest}", "file": f"data/oneshot/ts-{digest}.js"}


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        value = json.loads(line)
        if isinstance(value, dict):
            rows.append(value)
    return rows


def _read_text(path: Path, limit: int) -> str | None:
    if not path.is_file():
        return None
    raw = path.read_text(encoding="utf-8", errors="replace")
    return _text(raw, limit, multiline=True, preserve_code=True)


def _event_excerpt(event: Any) -> str:
    parts = [event_text(event)]
    for value in (event_tool_input(event), event_tool_output(event)):
        if value in (None, "", {}, []):
            continue
        parts.append(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str))
    text = "\n".join(p for p in parts if p)
    return _text(text, MAX_EVIDENCE_CHARS, multiline=True, preserve_code=True) or ""


def _evidence(layout: Layout, trace_key: str, ids: list[str]) -> list[dict[str, Any]]:
    host, _, session_id = trace_key.partition("/")
    try:
        path = layout.normalized_path(host, session_id)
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
        "prompt": _text(record.first_prompt, MAX_PROMPT_CHARS),
    }


def _taskset(layout: Layout, root: Path, records: dict[str, SessionRecord], view: OneShotView) -> None:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    taskset_id = str(manifest.get("taskset_id") or root.name)
    tasks = {str(task.get("task_id")): task for task in _jsonl(root / "tasks.jsonl")}
    decisions = []
    details: dict[str, Any] = {}
    for decision in _jsonl(root / "decisions.jsonl"):
        trace_key = str(decision.get("trace_key"))
        task_id = str(decision.get("task_id"))
        record = records.get(trace_key)
        task = tasks.get(task_id)
        row = {
            "task_id": task_id,
            "trace_key": trace_key,
            "status": decision.get("status"),
            "reason": _text(decision.get("reason"), 600),
            "start_commit": decision.get("start_commit"),
            "start_commit_source": decision.get("start_commit_source"),
            "title": _text(task.get("title"), 300) if task else None,
            "uses_model_judge": bool(task.get("uses_model_judge")) if task else None,
            "evidence_count": len((task or {}).get("source", {}).get("evidence_event_ids") or []),
            **_session(record),
        }
        decisions.append(row)
        if task is None:
            continue
        task_dir = root / "tasks" / task_id
        grader = _read_text(task_dir / "grader.py", MAX_GRADER_CHARS)
        source = task.get("source") or {}
        evidence_ids = [str(e) for e in source.get("evidence_event_ids") or []]
        details[task_id] = {
            **row,
            "summary": _text(task.get("summary"), 2000, multiline=True),
            "grading": _text(task.get("grading"), 2000, multiline=True),
            "problem": _read_text(task_dir / "problem.md", MAX_PROBLEM_CHARS),
            "grader": grader,
            "grader_lines": grader.count("\n") + 1 if grader else 0,
            "grader_command": task.get("grader_command"),
            "start_commit_event_id": task.get("start_commit_event_id"),
            "repository": task.get("repository") or {},
            "generator": task.get("generator") or {},
            "evidence": _evidence(layout, trace_key, evidence_ids),
            "dropped_evidence": source.get("dropped_evidence_event_ids") or [],
            "files": {
                "dir": str(task_dir),
                "agent_dir": str(root / str((task.get("generator") or {}).get("agent_dir") or "")),
            },
        }
        row["grader_lines"] = details[task_id]["grader_lines"]
    counts = {status: 0 for status in DECISION_ORDER}
    for row in decisions:
        counts[str(row["status"])] = counts.get(str(row["status"]), 0) + 1
    ref = _ref(taskset_id)
    view.tasksets.append({
        "id": taskset_id,
        "path": str(root),
        "created_at": manifest.get("created_at"),
        "method_version": manifest.get("method_version"),
        "generator": manifest.get("generator") or {},
        "stages": (manifest.get("pipeline") or {}).get("stages") or [],
        "grader_contract": manifest.get("grader_contract") or {},
        "trace_count": len(decisions),
        "task_count": len(details),
        "decision_counts": counts,
        "decisions": decisions,
        "ref": ref,
    })
    view.details[taskset_id] = {"id": taskset_id, "tasks": details}


def read_oneshot(layout: Layout, catalog: CatalogView | None = None) -> OneShotView:
    view = OneShotView()
    root = layout.benchmarks_dir()
    if not root.is_dir():
        return view
    records = catalog.by_key() if catalog is not None else {}
    for directory in sorted(path for path in root.iterdir() if path.is_dir()):
        manifest_path = directory / "manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            method = json.loads(manifest_path.read_text(encoding="utf-8")).get("method")
        except (json.JSONDecodeError, AttributeError):
            continue
        if method != METHOD:
            continue
        try:
            _taskset(layout, directory, records, view)
        except (OSError, ValueError, TypeError) as exc:
            view.warnings.append(f"{directory.name}: {exc}")
    view.tasksets.sort(key=lambda t: str(t.get("created_at") or ""), reverse=True)
    return view


def write_oneshot(view: OneShotView, data_dir: Path) -> dict[str, Any]:
    write_js(data_dir / "oneshot" / "index.js", INDEX_REF["name"], {
        "tasksets": view.tasksets,
        "warnings": view.warnings,
    })
    for taskset in view.tasksets:
        ref = taskset["ref"]
        write_js(data_dir / ref["file"].removeprefix("data/"), ref["name"], view.details[taskset["id"]])
    return {
        "index": INDEX_REF,
        "tasksets": len(view.tasksets),
        "tasks": view.task_count,
        "warnings": len(view.warnings),
    }
