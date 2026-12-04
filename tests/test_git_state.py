"""Git provenance tests: cwd resolution, clean-state proof, base/outcome anchoring."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from retro.taskgen.common import git_state
from tests.git_helpers import (
    make_repo,
)


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "project"
    return root, make_repo(root)


def test_capture_repo_state_records_clean_and_dirty(repo):
    root, shas = repo
    clean = git_state.capture_repo_state(root, captured_at="2026-08-01T18:00:00Z")
    assert clean.clean is True
    assert clean.head_sha == shas["outcome_sha"]
    assert clean.head_tree == shas["outcome_tree"]

    (root / "src" / "calc.py").write_text("dirty\n", encoding="utf-8")
    dirty = git_state.capture_repo_state(root)
    assert dirty.clean is False
    assert dirty.dirty_entries


def test_repo_root_returns_none_outside_git(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert git_state.repo_root(plain) is None


def test_write_session_capture_runs_exactly_the_specified_command_set(tmp_path, monkeypatch):
    root = tmp_path / "project"
    make_repo(root)
    raw_dir = tmp_path / "raw"
    calls: list[list[str]] = []

    real_run = subprocess.run

    def record(args, *rest, **kwargs):
        if isinstance(args, (list, tuple)) and args and args[0] == "git":
            calls.append([str(item) for item in args])
        return real_run(args, *rest, **kwargs)

    monkeypatch.setattr(git_state.subprocess, "run", record)
    record_out = git_state.write_session_capture(raw_dir, "start", cwd=root)

    git_args = [call[3:] for call in calls if call[1] == "-C"]
    assert ["rev-parse", "--show-toplevel"] in git_args
    assert ["rev-parse", "HEAD"] in git_args
    assert ["rev-parse", "HEAD^{tree}"] in git_args
    assert ["status", "--porcelain=v2", "-z", "--untracked-files=all"] in git_args
    assert ["submodule", "status", "--recursive"] in git_args
    assert not any("log" in args or "reflog" in args for args in git_args)
    assert record_out.state.clean is True


def test_write_session_capture_publishes_both_phases_immutably(tmp_path):
    root = tmp_path / "project"
    shas = make_repo(root)
    raw_dir = tmp_path / "raw"

    start = git_state.write_session_capture(raw_dir, "start", cwd=root)
    assert start.path == raw_dir / "repo_start.json"
    assert start.state.head_sha == shas["outcome_sha"]
    payload = json.loads(start.path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == git_state.CAPTURE_SCHEMA
    assert payload["captured_at"].endswith("Z")
    assert start.to_dict()["clean"] is True

    end = git_state.write_session_capture(raw_dir, "end", cwd=root / "src")
    assert end.path == raw_dir / "repo_end.json"
    assert end.state.root == start.state.root

    before = start.path.read_bytes()
    with pytest.raises(git_state.CaptureExistsError) as error:
        git_state.write_session_capture(raw_dir, "start", cwd=root)
    assert error.value.path == start.path
    assert error.value.state == start.state
    assert start.path.read_bytes() == before
    assert not [item for item in raw_dir.iterdir() if item.name.startswith(".")]


def test_write_session_capture_records_dirty_state_without_judging_it(tmp_path):
    root = tmp_path / "project"
    make_repo(root)
    (root / "src" / "calc.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
    (root / "untracked.txt").write_text("scratch\n", encoding="utf-8")
    raw_dir = tmp_path / "raw"

    record = git_state.write_session_capture(raw_dir, "start", cwd=root)
    assert record.state.clean is False
    assert any("calc.py" in entry for entry in record.state.dirty_entries)
    assert any("untracked.txt" in entry for entry in record.state.dirty_entries)
    assert git_state.read_capture(raw_dir, "start") == record.state


def test_capture_phase_and_location_are_validated(tmp_path):
    root = tmp_path / "project"
    make_repo(root)
    with pytest.raises(git_state.GitError, match="capture phase"):
        git_state.write_session_capture(tmp_path / "raw", "middle", cwd=root)
    with pytest.raises(git_state.GitError, match="capture phase"):
        git_state.capture_path(tmp_path / "raw", "middle")
    with pytest.raises(git_state.GitError, match="does not exist"):
        git_state.write_session_capture(tmp_path / "raw", "start", cwd=tmp_path / "missing")
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(git_state.GitError, match="not inside a Git repository"):
        git_state.write_session_capture(tmp_path / "raw", "start", cwd=outside)
    assert git_state.read_capture(tmp_path / "raw", "start") is None


def test_capture_is_never_partially_visible(tmp_path, monkeypatch):
    root = tmp_path / "project"
    make_repo(root)
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()

    def explode(source, destination):
        raise RuntimeError("link failed after staging")

    monkeypatch.setattr(git_state.os, "link", explode)
    with pytest.raises(RuntimeError):
        git_state.write_session_capture(raw_dir, "start", cwd=root)
    assert list(raw_dir.iterdir()) == []


def test_capture_loses_a_concurrent_race_instead_of_overwriting(tmp_path, monkeypatch):
    root = tmp_path / "project"
    make_repo(root)
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    real_capture = git_state.capture_repo_state

    def capture_then_race(*args, **kwargs):
        state = real_capture(*args, **kwargs)
        (raw_dir / "repo_start.json").write_text('{"winner": true}', encoding="utf-8")
        return state

    monkeypatch.setattr(git_state, "capture_repo_state", capture_then_race)
    with pytest.raises(git_state.CaptureExistsError):
        git_state.write_session_capture(raw_dir, "start", cwd=root)
    assert (raw_dir / "repo_start.json").read_text(encoding="utf-8") == '{"winner": true}'
    assert [item.name for item in raw_dir.iterdir()] == ["repo_start.json"]


def test_capture_falls_back_to_o_excl_when_links_are_unsupported(tmp_path, monkeypatch):
    root = tmp_path / "project"
    make_repo(root)
    raw_dir = tmp_path / "raw"

    def unsupported(source, destination):
        raise OSError("hard links unsupported")

    monkeypatch.setattr(git_state.os, "link", unsupported)
    record = git_state.write_session_capture(raw_dir, "start", cwd=root)
    assert git_state.read_capture(raw_dir, "start") == record.state

    with pytest.raises(git_state.CaptureExistsError):
        git_state.write_session_capture(raw_dir, "start", cwd=root)
    assert [item.name for item in raw_dir.iterdir()] == ["repo_start.json"]


def test_o_excl_fallback_also_loses_a_concurrent_race(tmp_path, monkeypatch):
    root = tmp_path / "project"
    make_repo(root)
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    real_capture = git_state.capture_repo_state

    def capture_then_race(*args, **kwargs):
        state = real_capture(*args, **kwargs)
        (raw_dir / "repo_end.json").write_text('{"winner": true}', encoding="utf-8")
        return state

    def unsupported(source, destination):
        raise OSError("hard links unsupported")

    monkeypatch.setattr(git_state, "capture_repo_state", capture_then_race)
    monkeypatch.setattr(git_state.os, "link", unsupported)
    with pytest.raises(git_state.CaptureExistsError):
        git_state.write_session_capture(raw_dir, "end", cwd=root)
    assert (raw_dir / "repo_end.json").read_text(encoding="utf-8") == '{"winner": true}'
    assert [item.name for item in raw_dir.iterdir()] == ["repo_end.json"]


def test_capture_filenames_match_importer_sidecar_contract():
    from retro.importers import base as importer_base

    assert set(git_state.CAPTURE_FILENAMES.values()) == set(importer_base._REPO_STATE_FILES)
    assert tuple(git_state.CAPTURE_FILENAMES) == git_state.CAPTURE_PHASES
