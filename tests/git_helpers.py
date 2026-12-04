"""Shared fixtures for the rollout-to-task-and-scorer pipeline tests."""
from __future__ import annotations

import subprocess
from pathlib import Path

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Retro Tests",
    "GIT_AUTHOR_EMAIL": "retro@example.invalid",
    "GIT_COMMITTER_NAME": "Retro Tests",
    "GIT_COMMITTER_EMAIL": "retro@example.invalid",
    "GIT_AUTHOR_DATE": "2026-08-01T10:00:00+00:00",
    "GIT_COMMITTER_DATE": "2026-08-01T10:00:00+00:00",
}


def git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    import os

    merged = dict(os.environ)
    merged.update(GIT_ENV)
    if env:
        merged.update(env)
    process = subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=False,
        env=merged,
    )
    assert process.returncode == 0, f"git {' '.join(args)}: {process.stderr}"
    return process.stdout.strip()


def make_repo(root: Path) -> dict[str, str]:
    """Base commit with a failing feature case, outcome commit implementing it."""
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "--initial-branch=main")
    git(root, "config", "user.email", "retro@example.invalid")
    git(root, "config", "user.name", "Retro Tests")
    (root / "README.md").write_text("# demo project\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    src = root / "src"
    src.mkdir()
    (src / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    tests = root / "tests"
    tests.mkdir()
    (tests / "test_calc.py").write_text(
        "from src.calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    git(root, "add", "-A")
    git(root, "commit", "-m", "initial project")
    base_sha = git(root, "rev-parse", "HEAD")
    base_tree = git(root, "rev-parse", "HEAD^{tree}")

    (src / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef divide(a, b):\n"
        "    if b == 0:\n        raise ValueError('division by zero')\n    return a / b\n",
        encoding="utf-8",
    )
    (tests / "test_divide.py").write_text(
        "import pytest\n\nfrom src.calc import divide\n\n\n"
        "def test_divide_by_zero():\n    with pytest.raises(ValueError):\n        divide(1, 0)\n",
        encoding="utf-8",
    )
    git(root, "add", "-A")
    git(root, "commit", "-m", "add divide with zero guard")
    outcome_sha = git(root, "rev-parse", "HEAD")
    outcome_tree = git(root, "rev-parse", "HEAD^{tree}")
    return {
        "base_sha": base_sha,
        "base_tree": base_tree,
        "outcome_sha": outcome_sha,
        "outcome_tree": outcome_tree,
    }
