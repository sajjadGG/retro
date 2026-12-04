"""Generation runs (sets of tasks) and evals (curated lists of those tasks).

A *run* is one taskgen output under ``benchmarks/<run_id>``: ``manifest.json``,
``tasks.jsonl``, ``decisions.jsonl`` and ``tasks/<task_id>/``. Every accepted
task is addressable as ``<run_id>/<task_id>``.

An *eval* is a named, ordered list of those references stored at
``evals/<eval_id>.json``. It never copies task files: adding a task records the
reference, and :func:`export_eval` materializes a self-contained folder when
the eval is ready to run.
"""
from __future__ import annotations

import json
import re
import shutil
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..storage import Layout
from ..utils import atomic_write_text

EVAL_SCHEMA = "retro-eval-v1"
_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_LOCK = threading.Lock()


class LibraryError(ValueError):
    """A run, task or eval reference is invalid or missing."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "-", text.strip().lower()).strip("-.")[:64]
    if not slug or not _ID.match(slug):
        raise LibraryError(f"cannot derive an eval id from {text!r}")
    return slug


def _require_id(value: str, what: str) -> str:
    if not _ID.match(value or ""):
        raise LibraryError(f"{what} {value!r} must match [a-z0-9][a-z0-9._-]*")
    return value


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            value = json.loads(line)
            if isinstance(value, dict):
                rows.append(value)
    return rows


# ---- runs -------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRef:
    run_id: str
    task_id: str

    @classmethod
    def parse(cls, value: str) -> TaskRef:
        run_id, sep, task_id = value.strip().partition("/")
        if not sep or not run_id or not task_id or "/" in task_id:
            raise LibraryError(f"task reference {value!r} must be <run_id>/<task_id>")
        return cls(run_id, task_id)

    def __str__(self) -> str:
        return f"{self.run_id}/{self.task_id}"


@dataclass(frozen=True)
class Run:
    id: str
    path: Path
    manifest: Mapping[str, Any]

    @property
    def method(self) -> str:
        return str(self.manifest.get("method") or "unknown")

    @property
    def created_at(self) -> str | None:
        value = self.manifest.get("created_at")
        return str(value) if value else None

    def tasks(self) -> dict[str, dict[str, Any]]:
        """Accepted tasks."""
        return {str(row.get("task_id")): row for row in _jsonl(self.path / "tasks.jsonl")}

    def filtered(self) -> dict[str, dict[str, Any]]:
        """Generated tasks a method's filters dropped; still addressable and runnable."""
        return {str(row.get("task_id")): row for row in _jsonl(self.path / "filtered.jsonl")}

    def all_tasks(self) -> dict[str, dict[str, Any]]:
        return {**self.filtered(), **self.tasks()}

    def decisions(self) -> list[dict[str, Any]]:
        return _jsonl(self.path / "decisions.jsonl")

    def task_dir(self, task_id: str) -> Path:
        accepted = self.path / "tasks" / task_id
        dropped = self.path / "filtered" / task_id
        return dropped if not accepted.is_dir() and dropped.is_dir() else accepted


def _load_run(directory: Path) -> Run | None:
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file() or not (directory / "tasks.jsonl").is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(manifest, dict):
        return None
    return Run(str(manifest.get("taskset_id") or directory.name), directory, manifest)


def list_runs(layout: Layout) -> list[Run]:
    """Every published generation run, newest first."""
    root = layout.benchmarks_dir()
    if not root.is_dir():
        return []
    runs = [run for path in sorted(root.iterdir()) if path.is_dir() and (run := _load_run(path))]
    return sorted(runs, key=lambda run: run.created_at or "", reverse=True)


def load_run(layout: Layout, run_id: str) -> Run:
    run = _load_run(layout.benchmark_dir(run_id))
    if run is None:
        raise LibraryError(f"no generation run {run_id!r} under {layout.benchmarks_dir()}")
    return run


def resolve_task(layout: Layout, ref: TaskRef) -> dict[str, Any]:
    task = load_run(layout, ref.run_id).all_tasks().get(ref.task_id)
    if task is None:
        raise LibraryError(f"run {ref.run_id!r} has no task {ref.task_id!r}")
    return task


# ---- evals ------------------------------------------------------------------


@dataclass
class Eval:
    id: str
    name: str
    description: str = ""
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    tasks: list[dict[str, str]] = field(default_factory=list)

    @property
    def refs(self) -> list[TaskRef]:
        return [TaskRef(item["run_id"], item["task_id"]) for item in self.tasks]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": EVAL_SCHEMA,
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "tasks": list(self.tasks),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Eval:
        if data.get("schema") != EVAL_SCHEMA:
            raise LibraryError(f"unsupported eval schema {data.get('schema')!r}")
        tasks = [
            {
                "run_id": str(t["run_id"]),
                "task_id": str(t["task_id"]),
                "added_at": str(t.get("added_at") or ""),
            }
            for t in data.get("tasks") or []
            if isinstance(t, Mapping) and t.get("run_id") and t.get("task_id")
        ]
        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or data["id"]),
            description=str(data.get("description") or ""),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            tasks=tasks,
        )


def _save(layout: Layout, item: Eval) -> Eval:
    item.updated_at = _now()
    atomic_write_text(layout.eval_path(item.id), json.dumps(item.to_dict(), indent=2) + "\n")
    return item


def list_evals(layout: Layout) -> list[Eval]:
    root = layout.evals_dir()
    if not root.is_dir():
        return []
    evals = []
    for path in sorted(root.glob("*.json")):
        try:
            evals.append(Eval.from_dict(json.loads(path.read_text(encoding="utf-8"))))
        except (json.JSONDecodeError, KeyError, LibraryError):
            continue
    return sorted(evals, key=lambda item: item.created_at, reverse=True)


def load_eval(layout: Layout, eval_id: str) -> Eval:
    path = layout.eval_path(_require_id(eval_id, "eval id"))
    if not path.is_file():
        raise LibraryError(f"no eval {eval_id!r}")
    return Eval.from_dict(json.loads(path.read_text(encoding="utf-8")))


def create_eval(
    layout: Layout,
    name: str,
    *,
    eval_id: str | None = None,
    description: str = "",
    tasks: Iterable[TaskRef] = (),
) -> Eval:
    """Create an eval; every task is validated first so a bad reference creates nothing."""
    name = name.strip()
    if not name:
        raise LibraryError("an eval needs a name")
    identifier = _require_id(eval_id, "eval id") if eval_id else slugify(name)
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for ref in tasks:
        resolve_task(layout, ref)
        if str(ref) not in seen:
            seen.add(str(ref))
            entries.append({"run_id": ref.run_id, "task_id": ref.task_id, "added_at": _now()})
    with _LOCK:
        if layout.eval_path(identifier).exists():
            raise LibraryError(f"eval {identifier!r} already exists")
        item = Eval(id=identifier, name=name, description=description.strip(), tasks=entries)
        return _save(layout, item)


def update_eval(
    layout: Layout, eval_id: str, *, name: str | None = None, description: str | None = None
) -> Eval:
    with _LOCK:
        item = load_eval(layout, eval_id)
        if name is not None:
            if not name.strip():
                raise LibraryError("an eval needs a name")
            item.name = name.strip()
        if description is not None:
            item.description = description.strip()
        return _save(layout, item)


def add_tasks(layout: Layout, eval_id: str, refs: Iterable[TaskRef]) -> tuple[Eval, list[TaskRef]]:
    """Append tasks that exist and are not already in the eval; return the ones added."""
    with _LOCK:
        item = load_eval(layout, eval_id)
        present = {str(ref) for ref in item.refs}
        added: list[TaskRef] = []
        for ref in refs:
            resolve_task(layout, ref)
            if str(ref) in present:
                continue
            item.tasks.append({"run_id": ref.run_id, "task_id": ref.task_id, "added_at": _now()})
            present.add(str(ref))
            added.append(ref)
        return _save(layout, item), added


def remove_tasks(layout: Layout, eval_id: str, refs: Iterable[TaskRef]) -> tuple[Eval, list[TaskRef]]:
    with _LOCK:
        item = load_eval(layout, eval_id)
        drop = {str(ref) for ref in refs}
        removed = [ref for ref in item.refs if str(ref) in drop]
        item.tasks = [t for t in item.tasks if f"{t['run_id']}/{t['task_id']}" not in drop]
        return _save(layout, item), removed


def delete_eval(layout: Layout, eval_id: str) -> None:
    with _LOCK:
        path = layout.eval_path(_require_id(eval_id, "eval id"))
        if not path.is_file():
            raise LibraryError(f"no eval {eval_id!r}")
        path.unlink()


def eval_tasks(layout: Layout, item: Eval) -> list[dict[str, Any]]:
    """The eval's tasks resolved against their runs; missing ones are flagged, not dropped."""
    runs: dict[str, dict[str, dict[str, Any]] | None] = {}
    resolved = []
    for entry in item.tasks:
        run_id = entry["run_id"]
        if run_id not in runs:
            try:
                runs[run_id] = load_run(layout, run_id).all_tasks()
            except LibraryError:
                runs[run_id] = None
        task = (runs[run_id] or {}).get(entry["task_id"])
        ref = f"{run_id}/{entry['task_id']}"
        resolved.append({**entry, "ref": ref, "missing": task is None, "task": task})
    return resolved


def export_eval(layout: Layout, eval_id: str, dest: Path, *, force: bool = False) -> Path:
    """Copy every task's problem, grader and metadata into a self-contained eval folder."""
    item = load_eval(layout, eval_id)
    resolved = eval_tasks(layout, item)
    missing = [entry["ref"] for entry in resolved if entry["missing"]]
    if missing:
        raise LibraryError(f"eval {eval_id!r} references missing tasks: {', '.join(missing)}")
    if dest.exists() and any(dest.iterdir()):
        if not force:
            raise LibraryError(f"{dest} is not empty; pass force to replace it")
        shutil.rmtree(dest)
    staging = dest.with_name(f".{dest.name}.staging")
    shutil.rmtree(staging, ignore_errors=True)
    (staging / "tasks").mkdir(parents=True)
    entries = []
    for entry in resolved:
        folder = f"{entry['run_id']}__{entry['task_id']}"
        source = load_run(layout, entry["run_id"]).task_dir(entry["task_id"])
        shutil.copytree(source, staging / "tasks" / folder)
        task = entry["task"]
        entries.append({
            "ref": entry["ref"],
            "dir": f"tasks/{folder}",
            "title": task.get("title"),
            "start_commit": task.get("start_commit"),
            "repository": task.get("repository"),
            "grader_command": task.get("grader_command"),
        })
    manifest = {**item.to_dict(), "exported_at": _now(), "tasks": entries}
    atomic_write_text(staging / "eval.json", json.dumps(manifest, indent=2) + "\n")
    if dest.exists():
        dest.rmdir()
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging.rename(dest)
    return dest
