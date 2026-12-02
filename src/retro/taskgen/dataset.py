"""``D_t``: a filtered, deterministic view over captured rollouts.

A :class:`TraceDataset` is the single input every taskgen method consumes. It is
built from the session catalog, so ignore rules and exclusions are honoured
once here and never re-implemented by a method. Events are loaded lazily per
trace; constructing a dataset only reads catalog records.
"""
from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from ..catalog import load_catalog
from ..catalog.models import SessionRecord
from ..schema import NormalizedEvent, read_events
from ..storage import Layout

TracePredicate = Callable[["Trace"], bool]


@dataclass(frozen=True)
class Trace:
    """One captured rollout: its catalog record plus lazily loaded events."""

    layout: Layout = field(repr=False, compare=False)
    record: SessionRecord

    @property
    def key(self) -> str:
        return self.record.key

    @property
    def host(self) -> str:
        return self.record.host

    @property
    def session_id(self) -> str:
        return self.record.session_id

    @property
    def project_id(self) -> str:
        return str(self.record.project.get("id") or "unknown")

    @property
    def events_path(self) -> Path:
        return self.layout.normalized_path(self.record.host, self.record.session_id)

    @cached_property
    def events(self) -> tuple[NormalizedEvent, ...]:
        path = self.events_path
        if not path.exists():
            return ()
        return tuple(read_events(path))


@dataclass(frozen=True)
class TraceDataset(Sequence[Trace]):
    """An ordered, immutable collection of traces (``D_t``)."""

    layout: Layout = field(repr=False, compare=False)
    traces: tuple[Trace, ...]

    @classmethod
    def from_archive(
        cls,
        layout: Layout,
        *,
        keys: Iterable[str] | None = None,
        hosts: Iterable[str] | None = None,
        projects: Iterable[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        include_subagents: bool = False,
        interactive_only: bool = False,
        require_git: bool = False,
        min_tool_calls: int = 0,
        predicate: TracePredicate | None = None,
    ) -> TraceDataset:
        """Select included catalog sessions; ``since``/``until`` compare ISO ``started_at``."""
        key_set = set(keys) if keys is not None else None
        host_set = set(hosts) if hosts is not None else None
        project_set = set(projects) if projects is not None else None
        traces: list[Trace] = []
        for record in load_catalog(layout).included():
            if key_set is not None and record.key not in key_set:
                continue
            if host_set is not None and record.host not in host_set:
                continue
            if project_set is not None and record.project.get("id") not in project_set:
                continue
            if record.is_subagent and not include_subagents:
                continue
            if interactive_only and record.interactive is not True:
                continue
            if require_git and not record.git.get("root"):
                continue
            if record.counts.get("tool_calls", 0) < min_tool_calls:
                continue
            if since is not None and (record.started_at is None or record.started_at < since):
                continue
            if until is not None and (record.started_at is None or record.started_at >= until):
                continue
            trace = Trace(layout=layout, record=record)
            if predicate is not None and not predicate(trace):
                continue
            traces.append(trace)
        traces.sort(key=lambda t: (t.record.started_at or "", t.key))
        return cls(layout=layout, traces=tuple(traces))

    def __len__(self) -> int:
        return len(self.traces)

    def __iter__(self) -> Iterator[Trace]:
        return iter(self.traces)

    def __getitem__(self, index):  # type: ignore[override]
        if isinstance(index, slice):
            return TraceDataset(layout=self.layout, traces=self.traces[index])
        return self.traces[index]

    def filter(self, predicate: TracePredicate) -> TraceDataset:
        return TraceDataset(layout=self.layout, traces=tuple(t for t in self.traces if predicate(t)))

    def sample(self, n: int, *, seed: int = 0) -> TraceDataset:
        """Deterministic seeded sample; the same archive and seed give the same traces."""
        if n < 0:
            raise ValueError("n must be non-negative")
        ranked = sorted(
            self.traces,
            key=lambda t: hashlib.sha256(f"{seed}\0{t.key}".encode()).hexdigest(),
        )
        chosen = {t.key for t in ranked[:n]}
        return TraceDataset(layout=self.layout, traces=tuple(t for t in self.traces if t.key in chosen))

    def split_by_time(self, cutoff: str) -> tuple[TraceDataset, TraceDataset]:
        """Split into traces started before ``cutoff`` and at/after it (time-consistent splits)."""
        before = tuple(t for t in self.traces if (t.record.started_at or "") < cutoff)
        after = tuple(t for t in self.traces if (t.record.started_at or "") >= cutoff)
        return TraceDataset(layout=self.layout, traces=before), TraceDataset(layout=self.layout, traces=after)

    def keys(self) -> list[str]:
        return [t.key for t in self.traces]
