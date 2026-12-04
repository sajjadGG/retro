"""Pick traces spread across projects and, within a project, across time."""
from __future__ import annotations

import random
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ...dataset import Trace

_SPACE = re.compile(r"\s+")


@dataclass
class SamplePlan:
    traces: list[Trace]
    projects: list[dict[str, Any]] = field(default_factory=list)
    duplicates_dropped: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_count": len(self.traces),
            "projects": self.projects,
            "duplicate_prompts_dropped": self.duplicates_dropped,
        }


def _prompt_key(trace: Trace) -> str:
    text = trace.record.first_prompt or trace.record.title or ""
    return _SPACE.sub(" ", text).strip().lower()[:300]


def _richness(trace: Trace) -> tuple[int, str]:
    return (int(trace.record.counts.get("tool_calls", 0)), trace.key)


def _dedupe(traces: Sequence[Trace]) -> tuple[list[Trace], int]:
    """Keep one session per repeated opening prompt: the one with the most tool calls."""
    best: dict[str, Trace] = {}
    unkeyed: list[Trace] = []
    for trace in traces:
        key = _prompt_key(trace)
        if not key:
            unkeyed.append(trace)
        elif key not in best or _richness(trace) > _richness(best[key]):
            best[key] = trace
    kept = [*best.values(), *unkeyed]
    return kept, len(traces) - len(kept)


def _by_time(traces: Iterable[Trace]) -> list[Trace]:
    return sorted(traces, key=lambda t: (t.record.started_at or "", t.key))


def spread(traces: Sequence[Trace], k: int, rng: random.Random) -> list[Trace]:
    """``k`` traces spread over time: split the timeline into ``k`` runs, pick one from each."""
    ordered = _by_time(traces)
    if k >= len(ordered):
        return ordered
    picked = []
    for index in range(k):
        lo = index * len(ordered) // k
        hi = (index + 1) * len(ordered) // k
        picked.append(ordered[rng.randrange(lo, hi)])
    return picked


def sample_by_project(
    traces: Iterable[Trace],
    *,
    projects: int = 5,
    per_project: int = 20,
    total: int | None = None,
    project_ids: Sequence[str] | None = None,
    seed: int = 0,
) -> SamplePlan:
    """Up to ``per_project`` traces from each chosen project, then backfill to ``total``.

    Projects are the ``project_ids`` given, else the ``projects`` largest by distinct
    sessions. Backfill takes leftovers round-robin across the chosen projects, so a
    small project never forces the run below ``total`` when others have spare traces.
    ``total`` defaults to ``projects * per_project``; pass ``0`` to disable backfill.
    """
    rng = random.Random(seed)
    groups: dict[str, list[Trace]] = defaultdict(list)
    for trace in traces:
        project = trace.record.project.get("id")
        if project:
            groups[str(project)].append(trace)
    dropped = 0
    for project, members in groups.items():
        groups[project], removed = _dedupe(members)
        dropped += removed
    if project_ids:
        chosen = [p for p in project_ids if p in groups]
    else:
        chosen = sorted(groups, key=lambda p: (-len(groups[p]), p))[:projects]
    picked: dict[str, list[Trace]] = {p: spread(groups[p], per_project, rng) for p in chosen}
    target = total if total is not None else per_project * len(chosen)
    taken = {t.key for members in picked.values() for t in members}
    leftovers = {p: [t for t in _by_time(groups[p]) if t.key not in taken] for p in chosen}
    for members in leftovers.values():
        rng.shuffle(members)
    count = sum(len(v) for v in picked.values())
    while count < target and any(leftovers.values()):
        for project in chosen:
            if count >= target:
                break
            if leftovers[project]:
                picked[project].append(leftovers[project].pop())
                count += 1
    plan_projects = [
        {
            "project": p,
            "available": len(groups[p]),
            "selected": len(picked[p]),
            "backfilled": max(0, len(picked[p]) - per_project),
        }
        for p in chosen
    ]
    selected = _by_time(t for p in chosen for t in picked[p])
    return SamplePlan(traces=selected, projects=plan_projects, duplicates_dropped=dropped)
