"""Git provenance for rollout-backed benchmark sources.

Every base and outcome state is proven from captured evidence. Timestamp
inference ("latest commit before the session started") is never used, because a
commit timestamp identifies neither the checked-out branch nor the worktree
state.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...schema import BUILTIN_HOSTS, Host, NormalizedEvent
from ...storage import Layout
from ...utils import event_command_text, event_text
from .contracts import SchemaError, require_hex40

_HEX40_RE = re.compile(r"\b[0-9a-f]{40}\b")
_REV_PARSE_HEAD_RE = re.compile(r"\bgit\b[^\n|;&]*\brev-parse\b[^\n|;&]*\bHEAD\b")
_CREDENTIALS_RE = re.compile(r"//[^/@\s]+@")
_SAFE_CAPTURE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_PORCELAIN_V1_ENTRY_RE = re.compile(r"^[ MADRCUT?!]{2} ")
_PORCELAIN_V2_HEADER_RE = re.compile(
    r"^# (?:branch\.(?:oid|head|upstream|ab)|stash)(?: |$)"
)

_MUTATING_EVENT_TYPES = frozenset({"file_edit"})
_MUTATING_COMMAND_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:apply_patch|patch\b|sed\s+-i|tee\b|"
    r"git\s+(?:apply|checkout|switch|reset|stash|commit|merge|rebase|cherry-pick)\b|"
    r">{1,2}\s*\S)"
)

CAPTURE_SCHEMA = "retro-repo-state-v1"


class GitError(RuntimeError):
    """A git invocation failed."""


def run_git(
    cwd: Path, *args: str, check: bool = True, env: Mapping[str, str] | None = None
) -> str:
    process = subprocess.run(
        ["git", "-C", str(cwd), *args],
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )
    if process.returncode != 0:
        if check:
            detail = process.stderr.strip() or process.stdout.strip()
            raise GitError(f"git {' '.join(args)} failed: {detail}")
        return ""
    return process.stdout.strip()


def repo_root(path: Path) -> Path | None:
    """Return the Git top level containing *path*, or None."""
    if not path.exists():
        return None
    probe = path if path.is_dir() else path.parent
    try:
        top = run_git(probe, "rev-parse", "--show-toplevel")
    except GitError:
        return None
    return Path(top) if top else None


def commit_exists(root: Path, sha: str) -> bool:
    if not _HEX40_RE.fullmatch(sha or ""):
        return False
    process = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"{sha}^{{commit}}"],
        text=True,
        capture_output=True,
        check=False,
    )
    return process.returncode == 0


def resolve_rev(root: Path, rev: str) -> str | None:
    process = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        text=True,
        capture_output=True,
        check=False,
    )
    value = process.stdout.strip()
    return value if process.returncode == 0 and _HEX40_RE.fullmatch(value) else None


def canonical_remote(root: Path) -> str | None:
    url = run_git(root, "config", "--get", "remote.origin.url", check=False)
    if not url:
        return None
    stripped = _CREDENTIALS_RE.sub("//", url.strip())
    if stripped.endswith(".git"):
        stripped = stripped[: -len(".git")]
    return stripped.rstrip("/")


# ---------------------------------------------------------------------------
# cwd resolution
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# clean-state capture
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RepoStateCapture:
    root: str
    head_sha: str
    head_tree: str
    porcelain: str
    submodules: str
    captured_at: str | None = None
    branch: str | None = None

    @property
    def dirty_entries(self) -> list[str]:
        return _porcelain_dirty_entries(self.porcelain)

    @property
    def dirty_submodules(self) -> list[str]:
        dirty: list[str] = []
        for line in self.submodules.splitlines():
            if line and line[0] in "+-U":
                dirty.append(line.strip())
        return dirty

    @property
    def clean(self) -> bool:
        return not self.dirty_entries and not self.dirty_submodules

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": CAPTURE_SCHEMA,
            "root": self.root,
            "head_sha": self.head_sha,
            "head_tree": self.head_tree,
            "branch": self.branch,
            "porcelain": self.porcelain,
            "submodules": self.submodules,
            "clean": self.clean,
            "captured_at": self.captured_at,
        }

    @classmethod
    def from_dict(cls, data: Any, where: str = "repo_state") -> RepoStateCapture:
        if not isinstance(data, dict):
            raise SchemaError(f"{where} must be an object")
        version = data.get("schema_version")
        if version != CAPTURE_SCHEMA:
            raise SchemaError(f"{where}.schema_version must be {CAPTURE_SCHEMA!r}, got {version!r}")
        for key in ("root", "head_sha", "head_tree"):
            if not isinstance(data.get(key), str):
                raise SchemaError(f"{where}.{key} must be a string")
        require_hex40(str(data["head_sha"]), f"{where}.head_sha")
        require_hex40(str(data["head_tree"]), f"{where}.head_tree")
        porcelain = data.get("porcelain", "")
        submodules = data.get("submodules", "")
        if not isinstance(porcelain, str) or not isinstance(submodules, str):
            raise SchemaError(f"{where}.porcelain and {where}.submodules must be strings")
        branch = data.get("branch")
        captured_at = data.get("captured_at")
        if branch is not None and not isinstance(branch, str):
            raise SchemaError(f"{where}.branch must be a string or null")
        if captured_at is not None and not isinstance(captured_at, str):
            raise SchemaError(f"{where}.captured_at must be a string or null")
        return cls(
            root=str(data["root"]),
            head_sha=str(data["head_sha"]),
            head_tree=str(data["head_tree"]),
            porcelain=porcelain,
            submodules=submodules,
            captured_at=captured_at,
            branch=branch,
        )


def capture_repo_state(root: Path, *, captured_at: str | None = None) -> RepoStateCapture:
    """Run the exact §5.3 command set and return the captured state."""
    top = run_git(root, "rev-parse", "--show-toplevel")
    head_sha = run_git(root, "rev-parse", "HEAD")
    head_tree = run_git(root, "rev-parse", "HEAD^{tree}")
    porcelain = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain=v2", "-z", "--untracked-files=all"],
        text=True,
        capture_output=True,
        check=False,
    )
    if porcelain.returncode != 0:
        raise GitError(f"git status failed: {porcelain.stderr.strip()}")
    submodules = run_git(root, "submodule", "status", "--recursive")
    branch = run_git(root, "rev-parse", "--abbrev-ref", "HEAD", check=False) or None
    return RepoStateCapture(
        root=top,
        head_sha=head_sha,
        head_tree=head_tree,
        porcelain=porcelain.stdout,
        submodules=submodules,
        captured_at=captured_at,
        branch=branch,
    )


CAPTURE_PHASES: tuple[str, ...] = ("start", "end")
CAPTURE_FILENAMES: dict[str, str] = {
    "start": "repo_start.json",
    "end": "repo_end.json",
}


class CaptureExistsError(GitError):
    """Raised when a phase capture already exists; captures are never rewritten."""

    def __init__(self, path: Path, state: RepoStateCapture | None = None) -> None:
        super().__init__(f"capture already exists at {path}")
        self.path = path
        self.state = state


@dataclass(frozen=True)
class CaptureRecord:
    """One immutable phase capture written next to a session's raw files."""

    phase: str
    path: Path
    state: RepoStateCapture
    host: str | None = None
    session_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "phase": self.phase,
            "path": str(self.path),
            "root": self.state.root,
            "head_sha": self.state.head_sha,
            "head_tree": self.state.head_tree,
            "branch": self.state.branch,
            "clean": self.state.clean,
            "captured_at": self.state.captured_at,
        }
        if self.host is not None:
            payload["host"] = self.host
        if self.session_id is not None:
            payload["session_id"] = self.session_id
        return payload


def require_capture_phase(phase: str) -> str:
    if phase not in CAPTURE_PHASES:
        raise GitError(f"capture phase must be one of {CAPTURE_PHASES}, got {phase!r}")
    return phase


def capture_path(raw_dir: Path, phase: str) -> Path:
    return Path(raw_dir) / CAPTURE_FILENAMES[require_capture_phase(phase)]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_exclusive(path: Path, content: str) -> None:
    """Create ``path`` with O_EXCL semantics and fully written content.

    The payload is staged in the destination directory and published with
    ``os.link``, so a concurrent writer loses the race instead of truncating an
    existing capture, and readers never observe a partial file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, staged_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    staged = Path(staged_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(staged, path)
        except FileExistsError as error:
            raise CaptureExistsError(path) from error
        except OSError:
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            except FileExistsError as exists:
                raise CaptureExistsError(path) from exists
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
    finally:
        try:
            staged.unlink()
        except FileNotFoundError:
            pass
    directory = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def write_session_capture(
    raw_dir: Path,
    phase: str,
    *,
    cwd: Path | None = None,
    captured_at: str | None = None,
) -> CaptureRecord:
    """Capture the working tree state for ``phase`` and publish it immutably.

    This is the contract behind ``retro capture start|end``: it runs exactly the
    §5.3 command set (``rev-parse --show-toplevel``, ``rev-parse HEAD``,
    ``rev-parse HEAD^{tree}``, ``status --porcelain=v2 -z --untracked-files=all``
    and ``submodule status --recursive``) against the live worktree and writes
    ``repo_start.json``/``repo_end.json`` with O_EXCL semantics. An existing
    capture is never overwritten, so selection can trust it as evidence.
    """
    require_capture_phase(phase)
    origin = Path(cwd) if cwd is not None else Path.cwd()
    if not origin.exists():
        raise GitError(f"capture directory does not exist: {origin}")
    root = repo_root(origin)
    if root is None:
        raise GitError(f"not inside a Git repository: {origin}")
    path = capture_path(raw_dir, phase)
    if path.exists():
        raise CaptureExistsError(path, read_capture(raw_dir, phase))
    state = capture_repo_state(root, captured_at=captured_at or _utc_now())
    _write_exclusive(path, json.dumps(state.to_dict(), indent=2, ensure_ascii=False) + "\n")
    return CaptureRecord(phase=phase, path=path, state=state)


def read_capture(raw_dir: Path, phase: str) -> RepoStateCapture | None:
    return load_repo_state(capture_path(raw_dir, phase))


def capture_repository_state(
    *,
    layout: Layout,
    host: Host,
    session_id: str,
    cwd: Path | None = None,
    phase: str = "start",
) -> CaptureRecord:
    """CLI entry point for ``retro capture start|end``.

    Writes ``raw/<host>/<session_id>/repo_<phase>.json`` from the live worktree
    at ``cwd``. The capture is immutable: a second call for the same phase
    raises :class:`CaptureExistsError` instead of rewriting evidence. Importers
    preserve these sidecars, so a capture made before the session starts remains
    the exact-base proof after a post-hoc import.
    """
    require_capture_phase(phase)
    if host not in BUILTIN_HOSTS:
        raise GitError(
            f"capture host must be one of {BUILTIN_HOSTS}, got {host!r}"
        )
    if not _SAFE_CAPTURE_ID_RE.fullmatch(session_id):
        raise GitError("capture session id contains unsupported characters")
    raw_dir = layout.raw_dir(host, session_id)
    raw_dir.mkdir(parents=True, exist_ok=True)
    record = write_session_capture(raw_dir, phase, cwd=cwd)
    return replace(record, host=host, session_id=session_id)


def load_repo_state(path: Path) -> RepoStateCapture | None:
    if not path.is_file():
        return None
    return RepoStateCapture.from_dict(json.loads(path.read_text(encoding="utf-8")))


def load_captured_start(raw_dir: Path) -> RepoStateCapture | None:
    return read_capture(raw_dir, "start")


# ---------------------------------------------------------------------------
# rollout evidence
# ---------------------------------------------------------------------------


def _event_output_text(event: NormalizedEvent) -> str:
    payload = event.payload or {}
    chunks: list[str] = []
    for key in ("output", "stdout", "result", "content", "text"):
        value = payload.get(key)
        if isinstance(value, str):
            chunks.append(value)
    if not chunks:
        chunks.append(event_text(event))
    return "\n".join(chunks)


def _porcelain_dirty_entries(output: str) -> list[str]:
    """Return dirty or malformed porcelain records, handling LF and NUL framing."""
    dirty: list[str] = []
    for raw_record in re.split(r"[\0\n]", output):
        record = raw_record.rstrip("\r")
        if not record:
            continue
        if record.startswith("## ") or _PORCELAIN_V2_HEADER_RE.match(record):
            continue
        if (
            _PORCELAIN_V1_ENTRY_RE.match(record)
            or record.startswith(("1 ", "2 ", "u ", "? ", "! "))
        ):
            dirty.append(record)
            continue
        # Porcelain output has a closed record grammar. Unknown non-empty text
        # cannot safely establish a clean worktree.
        dirty.append(record)
    return dirty


def is_mutating_event(event: NormalizedEvent) -> bool:
    if event.event_type in _MUTATING_EVENT_TYPES:
        return True
    if event.event_type in ("command", "tool_call"):
        command = event_command_text(event)
        if command and _MUTATING_COMMAND_RE.search(command):
            return True
    return False


def first_mutating_index(events: Sequence[NormalizedEvent]) -> int | None:
    for index, event in enumerate(events):
        if is_mutating_event(event):
            return index
    return None


def rollout_head_observations(
    events: Sequence[NormalizedEvent],
    *,
    before_index: int | None = None,
) -> list[tuple[str, str]]:
    """Return ``(sha, event_id)`` for successful ``git rev-parse HEAD`` results."""
    limit = len(events) if before_index is None else before_index
    observations: list[tuple[str, str]] = []
    pending: dict[str, str] = {}
    for event in events[:limit]:
        command = event_command_text(event)
        payload = event.payload or {}
        call_id = str(payload.get("call_id") or payload.get("tool_call_id") or "")
        if command and _REV_PARSE_HEAD_RE.search(command):
            output = _event_output_text(event)
            match = _HEX40_RE.search(output)
            if match:
                observations.append((match.group(0), event.event_id))
                continue
            if call_id:
                pending[call_id] = event.event_id
            else:
                pending["__last__"] = event.event_id
            continue
        if event.event_type in ("tool_result", "command"):
            source_event = pending.pop(call_id, None) or pending.pop("__last__", None)
            if source_event is None:
                continue
            match = _HEX40_RE.search(_event_output_text(event))
            if match:
                observations.append((match.group(0), source_event))
    return observations


# ---------------------------------------------------------------------------
# base and outcome resolution
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# materialization and diffs
# ---------------------------------------------------------------------------


__all__ = [
    "CAPTURE_SCHEMA",
    "CaptureExistsError",
    "CaptureRecord",
    "GitError",
    "RepoStateCapture",
    "canonical_remote",
    "capture_path",
    "capture_repo_state",
    "capture_repository_state",
    "commit_exists",
    "first_mutating_index",
    "is_mutating_event",
    "load_captured_start",
    "load_repo_state",
    "read_capture",
    "repo_root",
    "resolve_rev",
    "rollout_head_observations",
    "require_capture_phase",
    "run_git",
    "write_session_capture",
]
