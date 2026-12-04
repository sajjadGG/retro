"""Typer CLI for retro.

Commands:
  retro list                       -> show discoverable sessions per host
  retro import claude|codex|copilot [...]  -> capture + normalize a session
  retro import all                 -> capture + normalize all discoverable sessions
  retro render <host> <id>         -> re-render markdown from normalized
  retro show   <host> <id>         -> show artifact paths + counts
"""
from __future__ import annotations

import dataclasses
import json
import re
import shutil
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

import typer
from rich.console import Console
from rich.table import Table

from .catalog import Catalog, SessionRecord, load_catalog, update_catalog
from .catalog.cli import projects_app, rules_app, sessions_app
from .config import (
    config_path,
    load_config,
    resolve_dashboard_dir,
    save_config,
    update_config,
    user_data_dir,
    user_log_dir,
)
from .extensions import (
    SourceHandle,
    canonical_source_host,
    create_source,
    doctor_sources,
    extension_records,
    source_host_names,
)
from .locking import archive_lock
from .mining import (
    FILTER_REGISTRY as MINING_FILTERS,
)
from .mining import (
    METHOD_REGISTRY as MINING_METHODS,
)
from .mining import (
    mine_with_method,
    write_mining_artifacts,
)
from .renderer import render_file
from .renormalize import parse_since, renormalize_archive
from .schema import Host, read_events
from .sdk import SessionDescriptor
from .signals import REGISTRY as SIGNAL_REGISTRY
from .signals import (
    definitions_version,
    load_signal_store,
    summarize,
    update_signals,
)
from .storage import Layout, default_layout
from .taskgen.common.git_state import (
    CaptureExistsError,
    GitError,
    capture_repository_state,
)

if TYPE_CHECKING:
    from .capture_hooks import HookChange

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Capture Codex, Claude Code, and VS Code Copilot rollouts as durable local artifacts.",
)
import_app = typer.Typer(no_args_is_help=True, help="Import a session from a host.")
app.add_typer(import_app, name="import")

capture_app = typer.Typer(
    no_args_is_help=True,
    help="Capture immutable repository state at coding-session boundaries.",
)
app.add_typer(capture_app, name="capture")

capture_hooks_app = typer.Typer(
    no_args_is_help=True,
    help="Install agent-host session hooks that run capture automatically.",
)
capture_app.add_typer(capture_hooks_app, name="hooks")

signal_app = typer.Typer(
    no_args_is_help=True,
    help="Compute, list, and inspect signal readings over captured sessions.",
)
app.add_typer(signal_app, name="signal")

taskgen_app = typer.Typer(
    no_args_is_help=True,
    help="Generate tasks T(D_t) from a dataset of rollouts D_t; each run is a set of tasks.",
)
app.add_typer(taskgen_app, name="taskgen")

eval_app = typer.Typer(
    no_args_is_help=True,
    help="Curate evals: named lists of tasks picked from taskgen runs.",
)
app.add_typer(eval_app, name="eval")
dashboard_app = typer.Typer(
    no_args_is_help=True,
    help="Build the static dashboard, or serve it on localhost with eval editing.",
)
app.add_typer(dashboard_app, name="dashboard")

memory_app = typer.Typer(
    no_args_is_help=True,
    help="Build and query the local memory index.",
)
app.add_typer(memory_app, name="memory")

config_app = typer.Typer(no_args_is_help=True, help="Inspect and update per-user configuration.")
app.add_typer(config_app, name="config")

archive_app = typer.Typer(no_args_is_help=True, help="Plan and execute archive migrations.")
app.add_typer(archive_app, name="archive")

schedule_app = typer.Typer(no_args_is_help=True, help="Manage periodic local capture.")
app.add_typer(schedule_app, name="schedule")

extensions_app = typer.Typer(
    no_args_is_help=True,
    help="Inspect built-in and installed source providers.",
)
app.add_typer(extensions_app, name="extensions")
app.add_typer(sessions_app, name="sessions")
app.add_typer(rules_app, name="rules")
app.add_typer(projects_app, name="projects")

console = Console()
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")


def _layout(root: Optional[Path]) -> Layout:
    lay = default_layout(root)
    lay.ensure()
    return lay


# ---- repository-state capture ------------------------------------------------


@capture_app.command("start")
def capture_start_cmd(
    host: str = typer.Option(..., "--host", help="claude|codex|copilot"),
    session_id: str = typer.Option(..., "--session-id", help="Host session identifier"),
    cwd: Path = typer.Option(
        ...,
        "--cwd",
        exists=True,
        file_okay=False,
        resolve_path=True,
        help="Repository working directory at session start",
    ),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Capture exact Git state before the first coding-agent action."""
    _capture_session_repo_state("start", host, session_id, cwd, root)


@capture_app.command("end")
def capture_end_cmd(
    host: str = typer.Option(..., "--host", help="claude|codex|copilot"),
    session_id: str = typer.Option(..., "--session-id", help="Host session identifier"),
    cwd: Path = typer.Option(
        ...,
        "--cwd",
        exists=True,
        file_okay=False,
        resolve_path=True,
        help="Repository working directory after the final coding-agent action",
    ),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Capture exact Git state after the final coding-agent action."""
    _capture_session_repo_state("end", host, session_id, cwd, root)


def _capture_session_repo_state(
    phase: str,
    host: str,
    session_id: str,
    cwd: Path,
    root: Optional[Path],
) -> None:
    if not _SAFE_SESSION_ID_RE.fullmatch(session_id):
        raise typer.BadParameter("session id contains unsupported characters")
    lay = _layout(root)
    try:
        record = capture_repository_state(
            layout=lay,
            host=_expand_host(host),
            session_id=session_id,
            cwd=cwd,
            phase=phase,
        )
    except CaptureExistsError as exc:
        console.print(f"[red]repository state already captured: {exc.path}[/red]")
        raise typer.Exit(2) from exc
    except GitError as exc:
        console.print(f"[red]repository state capture failed: {exc}[/red]")
        raise typer.Exit(1) from exc
    console.print(json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True))


# ---- capture hooks -----------------------------------------------------------


def _hook_hosts(values: Optional[list[str]]) -> Optional[list[str]]:
    if not values:
        return None
    return [value for value in values if value.strip()] or None


def _render_hook_changes(changes: list[HookChange]) -> None:
    table = Table(title="Retro capture hooks")
    table.add_column("host")
    table.add_column("action")
    table.add_column("path")
    table.add_column("detail")
    failures = 0
    for change in changes:
        if change.action == "error":
            failures += 1
        detail_parts = [part for part in (change.message,) if part]
        if change.backup:
            detail_parts.append(f"backup: {change.backup}")
        if change.dry_run and change.changed:
            detail_parts.append("dry run: nothing written")
        table.add_row(
            change.label,
            change.action,
            change.path,
            "; ".join(detail_parts) or "-",
        )
    console.print(table)
    if failures:
        raise typer.Exit(1)


@capture_hooks_app.command("install")
def capture_hooks_install(
    host: Optional[list[str]] = typer.Option(
        None, "--host", help="Limit to claude|codex|copilot (repeatable)"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report the planned edits without writing anything"
    ),
    root: Optional[Path] = typer.Option(
        None, help="rollout-memory root recorded in the installed hook command"
    ),
) -> None:
    """Install session start/end hooks that run `retro capture` automatically."""
    from .capture_hooks import install_hooks

    try:
        changes = install_hooks(_hook_hosts(host), dry_run=dry_run, root=root)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    _render_hook_changes(changes)


@capture_hooks_app.command("uninstall")
def capture_hooks_uninstall(
    host: Optional[list[str]] = typer.Option(
        None, "--host", help="Limit to claude|codex|copilot (repeatable)"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report the planned edits without writing anything"
    ),
) -> None:
    """Remove Retro's session capture hooks, preserving every other hook."""
    from .capture_hooks import uninstall_hooks

    try:
        changes = uninstall_hooks(_hook_hosts(host), dry_run=dry_run)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    _render_hook_changes(changes)


@capture_hooks_app.command("status")
def capture_hooks_status(
    host: Optional[list[str]] = typer.Option(
        None, "--host", help="Limit to claude|codex|copilot (repeatable)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable status"),
) -> None:
    """Show where capture hooks are installed for each agent host."""
    from .capture_hooks import hook_status

    try:
        statuses = hook_status(_hook_hosts(host))
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if as_json:
        console.print_json(data=[status.to_dict() for status in statuses])
        return
    table = Table(title="Retro capture hooks")
    table.add_column("host")
    table.add_column("state")
    table.add_column("start")
    table.add_column("end")
    table.add_column("path")
    table.add_column("detail")
    for status in statuses:
        table.add_row(
            status.label,
            status.summary(),
            "yes" if status.start_installed else "no",
            "yes" if status.end_installed else "no",
            status.path,
            status.message or status.docs_url or "-",
        )
    console.print(table)


@capture_app.command("hook", hidden=True)
def capture_hook_cmd(
    host: str = typer.Option("", "--host", help="claude|codex|copilot"),
    event: str = typer.Option("", "--event", help="start|end"),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Capture repository state from a host hook payload on stdin (never fails)."""
    from .capture_hooks import run_hook_entry

    run_hook_entry(host, event, root=root)


# ---- list -------------------------------------------------------------------


@app.command("list")
def list_cmd(
    host: Optional[str] = typer.Option(None, help="Filter to one registered source host"),
    limit: int = typer.Option(20, help="Max rows per host"),
    root: Optional[Path] = typer.Option(
        None,
        help="rollout-memory root (default ./rollout-memory)",
    ),
):
    """List sessions discoverable on this machine."""
    lay = _layout(root)
    hosts = [_expand_host(host)] if host else source_host_names()
    failures = 0
    for source_host in hosts:
        try:
            source = create_source(source_host, lay)
            _print_source_table(source, limit, lay)
        except Exception as exc:
            failures += 1
            console.print(
                f"[red]Unable to list {source_host!r}: {type(exc).__name__}: {exc}[/red]"
            )
    if host and failures:
        raise typer.Exit(1)


def _print_source_table(source: SourceHandle, limit: int, lay: Layout) -> None:
    all_sessions = source.discover()
    sessions = all_sessions[:limit]
    imported = set(lay.list_imported(source.host))
    table = Table(
        title=f"{source.display_name}  ({len(sessions)}/{len(all_sessions)} shown)"
    )
    table.add_column("imported", justify="center")
    table.add_column("session_id")
    table.add_column("cwd")
    table.add_column("title")
    for session in sessions:
        mark = "✓" if session.session_id in imported else ""
        table.add_row(
            mark,
            session.session_id,
            session.cwd or "",
            session.title,
        )
    console.print(table)
    if source.host == "claude-code":
        _print_claude_retention_note(all_sessions)


def _print_claude_retention_note(sessions: list[SessionDescriptor]) -> None:
    """Surface Claude's ~30-day log retention if logs are aging out.

    Claude Code retains transcripts for ~30 days by default (`cleanupPeriodDays`
    in Claude settings). Warn so users know to capture before logs disappear.
    """
    timestamps = [
        float(session.updated_at)
        for session in sessions
        if isinstance(session.updated_at, (int, float))
    ]
    if not timestamps:
        return
    import time

    oldest = min(timestamps)
    age_days = (time.time() - oldest) / 86400
    if age_days >= 25:
        console.print(
            f"[yellow]⚠  Oldest discoverable Claude transcript is "
            f"{age_days:.1f} days old. Claude Code retains logs for ~30 days "
            f"by default — capture older sessions before they age out, or "
            f"raise `cleanupPeriodDays` in Claude settings.[/yellow]"
        )


@extensions_app.command("list")
def extensions_list() -> None:
    """List source providers without importing optional extension modules."""
    records = extension_records()
    collisions = {
        name
        for name, count in Counter(record.name for record in records).items()
        if count > 1
    }
    table = Table(title=f"Retro source providers ({len(records)})")
    table.add_column("host")
    table.add_column("source")
    table.add_column("API")
    table.add_column("status")
    for record in sorted(records, key=lambda item: (item.name, item.source)):
        status = "collision" if record.name in collisions else record.status
        table.add_row(
            record.name,
            record.source,
            record.api_version or "—",
            status,
        )
    console.print(table)


@extensions_app.command("doctor")
def extensions_doctor() -> None:
    """Validate provider imports, API versions, names, and required methods."""
    results = doctor_sources()
    table = Table(title="Retro source extension doctor")
    table.add_column("status")
    table.add_column("host")
    table.add_column("source")
    table.add_column("detail")
    for result in sorted(
        results,
        key=lambda item: (item.record.name, item.record.source),
    ):
        table.add_row(
            "✓" if result.ok else "✗",
            result.record.name,
            result.record.source,
            result.message,
        )
    console.print(table)
    failures = sum(not result.ok for result in results)
    if failures:
        console.print(f"[red]{failures} source extension check(s) failed[/red]")
        raise typer.Exit(1)
    console.print(f"[green]All {len(results)} source provider checks passed.[/green]")


# ---- import claude / codex / copilot ----------------------------------------


@import_app.command("claude")
def import_claude(
    session_id: Optional[str] = typer.Option(None, "--session-id", help="Specific session id"),
    latest: bool = typer.Option(False, "--latest", help="Import the most-recent session"),
    all_sessions: bool = typer.Option(False, "--all", help="Import every discoverable Claude Code session"),
    limit: Optional[int] = typer.Option(None, "--limit", help="Optional max sessions to import with --all"),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing raw capture"),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
    no_render: bool = typer.Option(False, "--no-render", help="Skip markdown render"),
):
    """Import a Claude Code session."""
    lay = _layout(root)
    source = create_source("claude-code", lay)
    if all_sessions:
        _import_many(
            source,
            [
                (session.session_id, session.title or session.session_id)
                for session in source.discover()[:limit]
            ],
            force=force,
            lay=lay,
            render=not no_render,
        )
        return
    if not session_id and not latest:
        raise typer.BadParameter("Pass --session-id <id>, --latest, or --all")
    if latest:
        sessions = source.discover()
        if not sessions:
            console.print("[red]No Claude Code sessions found.[/red]")
            raise typer.Exit(1)
        session_id = sessions[0].session_id
    assert session_id is not None  # guaranteed by the --session-id/--latest check above
    _do_import(source, session_id, force=force, lay=lay, render=not no_render)


@import_app.command("codex")
def import_codex(
    thread_id: Optional[str] = typer.Option(None, "--thread-id", help="Specific thread id"),
    latest: bool = typer.Option(False, "--latest", help="Import the most-recent thread"),
    all_sessions: bool = typer.Option(False, "--all", help="Import every discoverable Codex thread"),
    limit: Optional[int] = typer.Option(None, "--limit", help="Optional max threads to import with --all"),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing raw capture"),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
    no_render: bool = typer.Option(False, "--no-render", help="Skip markdown render"),
):
    """Import a Codex thread."""
    lay = _layout(root)
    source = create_source("codex", lay)
    if all_sessions:
        _import_many(
            source,
            [
                (session.session_id, session.title or session.session_id)
                for session in source.discover()[:limit]
            ],
            force=force,
            lay=lay,
            render=not no_render,
        )
        return
    if not thread_id and not latest:
        raise typer.BadParameter("Pass --thread-id <id>, --latest, or --all")
    if latest:
        sessions = source.discover()
        if not sessions:
            console.print("[red]No Codex threads found.[/red]")
            raise typer.Exit(1)
        thread_id = sessions[0].session_id
    assert thread_id is not None  # guaranteed by the --thread-id/--latest check above
    _do_import(source, thread_id, force=force, lay=lay, render=not no_render)


@import_app.command("copilot")
def import_copilot(
    session_id: Optional[str] = typer.Option(None, "--session-id", help="Specific chat session id"),
    latest: bool = typer.Option(False, "--latest", help="Import the most-recent Copilot chat"),
    all_sessions: bool = typer.Option(
        False,
        "--all",
        help="Import every discoverable VS Code Copilot chat session",
    ),
    limit: Optional[int] = typer.Option(None, "--limit", help="Optional max sessions to import with --all"),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing raw capture"),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
    user_data_dir: Optional[Path] = typer.Option(
        None,
        "--user-data-dir",
        help="Explicit VS Code User data directory",
    ),
    session_state_dir: Optional[Path] = typer.Option(
        None,
        "--session-state-dir",
        help="Explicit Copilot Agent Host session-state directory",
    ),
    no_render: bool = typer.Option(False, "--no-render", help="Skip markdown render"),
):
    """Import a VS Code GitHub Copilot or Agent Host session."""
    lay = _layout(root)
    source = create_source(
        "vscode-copilot",
        lay,
        user_data_dir=user_data_dir,
        session_state_dir=session_state_dir,
    )
    if all_sessions:
        _import_many(
            source,
            [
                (session.session_id, session.title or session.session_id)
                for session in source.discover()[:limit]
            ],
            force=force,
            lay=lay,
            render=not no_render,
        )
        return
    if not session_id and not latest:
        raise typer.BadParameter("Pass --session-id <id>, --latest, or --all")
    if latest:
        sessions = source.discover()
        if not sessions:
            console.print("[red]No local VS Code Copilot sessions found.[/red]")
            raise typer.Exit(1)
        session_id = sessions[0].session_id
    assert session_id is not None
    _do_import(source, session_id, force=force, lay=lay, render=not no_render)


@import_app.command("all")
def import_all(
    force: bool = typer.Option(False, "--force", help="Overwrite existing raw captures"),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
    no_render: bool = typer.Option(False, "--no-render", help="Skip markdown render"),
    limit_per_host: Optional[int] = typer.Option(
        None, "--limit-per-host", help="Optional max sessions per host"
    ),
):
    """Import every discoverable session from all registered source providers."""
    lay = _layout(root)
    failures: list[str] = []
    for host in source_host_names():
        try:
            source = create_source(host, lay)
            sessions = source.discover()[:limit_per_host]
        except Exception as exc:
            message = f"{host}: {type(exc).__name__}: {exc}"
            failures.append(message)
            console.print(f"[red]failed {message}[/red]")
            continue
        failures.extend(
            _import_many(
                source,
                [
                    (session.session_id, session.title or session.session_id)
                    for session in sessions
                ],
                force=force,
                lay=lay,
                render=not no_render,
                exit_on_failure=False,
            )
        )
    if failures:
        raise typer.Exit(1)


@import_app.command("renormalize")
def import_renormalize(
    root: Optional[Path] = typer.Option(None, "--root", help="rollout-memory root"),
    host: Optional[str] = typer.Option(None, "--host", help="Only rebuild this host"),
    session_id: Optional[str] = typer.Option(
        None,
        "--session",
        help="Only rebuild this archived session ID",
    ),
    since: Optional[str] = typer.Option(
        None,
        "--since",
        help="Only consider raw captures updated at or after this ISO-8601 time",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Report outdated sessions without writing derived artifacts",
    ),
    no_render: bool = typer.Option(
        False,
        "--no-render",
        help="Rebuild normalized JSONL without rendered markdown",
    ),
) -> None:
    """Rebuild derived events from archived raw captures without touching raw/."""
    lay = _layout(root)
    try:
        host_full = canonical_source_host(host) if host else None
        since_value = parse_since(since)
        report = renormalize_archive(
            lay,
            host=host_full,
            session_id=session_id,
            since=since_value,
            dry_run=dry_run,
            render=not no_render,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    action = "would rebuild" if dry_run else "rebuilt"
    console.print(
        f"[bold]{action} {report.outdated if dry_run else report.rebuilt}/"
        f"{report.scanned} archived sessions[/bold]"
    )
    console.print(
        f"  skipped current: {report.skipped:,}  failures: {len(report.failures):,}"
    )
    if not dry_run:
        console.print(
            f"  events: {report.event_count:,}  unknown: "
            f"{report.unknown_event_count:,}  rendered: {report.rendered:,}"
        )
        rate = report.rebuilt / report.elapsed_seconds if report.elapsed_seconds else 0.0
        console.print(
            f"  normalized: {report.normalized_bytes:,} bytes  "
            f"elapsed: {report.elapsed_seconds:.2f}s  rate: {rate:.2f} sessions/s"
        )
    for failure in report.failures:
        console.print(
            f"[red]failed {failure.host}/{failure.session_id}: {failure.error}[/red]"
        )
    if report.failures:
        raise typer.Exit(1)


def _do_import(
    source: SourceHandle,
    identifier: str,
    *,
    force: bool,
    lay: Layout,
    render: bool,
) -> None:
    try:
        result = source.import_session(identifier=identifier, force=force)
    except FileExistsError as e:
        console.print(f"[yellow]{e}[/yellow]")
        raise typer.Exit(2) from None
    except FileNotFoundError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1) from None
    except Exception as e:
        console.print(f"[red]{type(e).__name__}: {e}[/red]")
        raise typer.Exit(1) from None
    console.print(f"[green]captured {result.host}/{result.session_id}[/green]")
    console.print(f"  raw:        {result.raw_dir}")
    console.print(f"  normalized: {result.normalized_path}  ({result.event_count} events)")
    if result.unknown_event_count:
        console.print(
            f"  [yellow]gaps:[/yellow] {result.unknown_event_count} unknown events "
            f"(types: {', '.join(result.gaps)})"
        )
    if render:
        dest = lay.rendered_path(result.host, result.session_id)
        n = render_file(result.normalized_path, dest)
        console.print(f"  rendered:   {dest}  ({n:,} bytes)")

    try:
        from .signals import build_profile, session_tips

        profile = build_profile(
            key=f"{result.host}/{result.session_id}",
            host=result.host,
            session_id=result.session_id,
            events=list(read_events(result.normalized_path)),
            raw_dir=result.raw_dir,
        )
        for tip in session_tips(profile):
            console.print(f"[yellow]retro tip:[/yellow] {tip}")
    except Exception as exc:
        console.print(
            f"[yellow]operator diagnostics unavailable: "
            f"{type(exc).__name__}: {exc}[/yellow]"
        )


def _import_many(
    source: SourceHandle,
    targets: list[tuple[str, str]],
    *,
    force: bool,
    lay: Layout,
    render: bool,
    exit_on_failure: bool = True,
) -> list[str]:
    if not targets:
        console.print("[yellow]No sessions found.[/yellow]")
        return []
    imported = 0
    skipped = 0
    failures: list[str] = []
    for identifier, label in targets:
        try:
            _do_import(source, identifier, force=force, lay=lay, render=render)
            imported += 1
        except typer.Exit as e:
            if e.exit_code == 2 and not force:
                skipped += 1
                console.print(f"[dim]skipped existing {identifier}[/dim]")
                continue
            failures.append(f"{identifier}: exit {e.exit_code}")
            console.print(f"[red]failed {identifier} ({label}): exit {e.exit_code}[/red]")
            if exit_on_failure:
                raise
        except Exception as e:
            failures.append(f"{identifier}: {e}")
            console.print(f"[red]failed {identifier} ({label}): {e}[/red]")
            if exit_on_failure:
                raise

    console.print(
        f"[bold]imported {imported}/{len(targets)} sessions[/bold]"
        + (f"  [dim]({skipped} already existed)[/dim]" if skipped else "")
    )
    if failures:
        console.print(f"[red]{len(failures)} failures[/red]")
    return failures


def _make_extension_import_command(host: Host):
    def import_extension(
        session_id: Optional[str] = typer.Option(
            None,
            "--session-id",
            help="Specific session id",
        ),
        latest: bool = typer.Option(False, "--latest", help="Import the most-recent session"),
        all_sessions: bool = typer.Option(
            False,
            "--all",
            help="Import every discoverable session",
        ),
        limit: Optional[int] = typer.Option(
            None,
            "--limit",
            help="Optional max sessions with --all",
        ),
        force: bool = typer.Option(
            False,
            "--force",
            help="Overwrite an existing raw capture",
        ),
        root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
        no_render: bool = typer.Option(False, "--no-render", help="Skip markdown render"),
    ) -> None:
        lay = _layout(root)
        try:
            source = create_source(host, lay)
            sessions = source.discover()
        except Exception as exc:
            console.print(
                f"[red]Unable to load source provider {host!r}: "
                f"{type(exc).__name__}: {exc}[/red]"
            )
            raise typer.Exit(1) from None
        if all_sessions:
            _import_many(
                source,
                [
                    (session.session_id, session.title or session.session_id)
                    for session in sessions[:limit]
                ],
                force=force,
                lay=lay,
                render=not no_render,
            )
            return
        if not session_id and not latest:
            raise typer.BadParameter("Pass --session-id <id>, --latest, or --all")
        if latest:
            if not sessions:
                console.print(f"[red]No {source.display_name} sessions found.[/red]")
                raise typer.Exit(1)
            session_id = sessions[0].session_id
        assert session_id is not None
        _do_import(
            source,
            session_id,
            force=force,
            lay=lay,
            render=not no_render,
        )

    import_extension.__name__ = f"import_{host.replace('-', '_')}"
    import_extension.__doc__ = f"Import a session using the installed {host} provider."
    return import_extension


def _register_extension_import_commands() -> None:
    records = extension_records()
    collisions = {
        name
        for name, count in Counter(record.name for record in records).items()
        if count > 1
    }
    for record in records:
        if record.builtin or record.name in collisions:
            continue
        try:
            if canonical_source_host(record.name) != record.name:
                continue
        except ValueError:
            continue
        import_app.command(record.name)(_make_extension_import_command(record.name))


_register_extension_import_commands()


# ---- render / show ----------------------------------------------------------


@app.command("mine")
def mine_cmd(
    host: str = typer.Argument(..., help="registered or archived host ID, or *"),
    session_id: str = typer.Argument(..., help="session id, thread id, or *"),
    method: str = typer.Option(
        "reme_refine_poc",
        "--method",
        help="Mining method name, or `all` to run every registered method.",
    ),
    filter_names: Optional[str] = typer.Option(
        None,
        "--filter",
        help="Comma-separated list of filters to apply after mining (e.g. risk_aware).",
    ),
    all_sessions: bool = typer.Option(
        False, "--all", help="Mine all imported normalized sessions for the host"
    ),
    include_excluded: bool = typer.Option(
        False,
        "--include-excluded",
        help="Mine sessions excluded by the catalog.",
    ),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
):
    """Mine prompt-time memory from an imported normalized rollout."""
    # Resolve method choices.
    if method == "all":
        method_list = sorted(MINING_METHODS)
    else:
        if method not in MINING_METHODS:
            raise typer.BadParameter(
                f"unknown method {method!r}; registered: {sorted(MINING_METHODS)}"
            )
        method_list = [method]

    filter_list = [f.strip() for f in (filter_names or "").split(",") if f.strip()]
    for f in filter_list:
        if f not in MINING_FILTERS:
            raise typer.BadParameter(
                f"unknown filter {f!r}; registered: {sorted(MINING_FILTERS)}"
            )

    lay = _layout(root)
    with archive_lock(lay):
        update_catalog(lay)
    targets = _mine_targets(
        lay,
        host,
        session_id,
        all_sessions=all_sessions,
        include_excluded=include_excluded,
    )
    if not targets:
        console.print("[yellow]No normalized sessions found to mine.[/yellow]")
        raise typer.Exit(0)

    failures: list[str] = []
    for host_full, target_session_id in targets:
        for m in method_list:
            try:
                _mine_one(lay, host_full, target_session_id, m, filter_list)
            except Exception as e:  # keep bulk mining moving across sessions
                failures.append(f"{host_full}/{target_session_id} [{m}]: {e}")
                console.print(f"[red]failed {host_full}/{target_session_id} [{m}]: {e}[/red]")

    runs = len(targets) * len(method_list)
    if runs > 1:
        console.print(f"[bold]mined {runs - len(failures)}/{runs} (session × method) runs[/bold]")
    if failures:
        raise typer.Exit(1)


def _mine_one(
    lay: Layout,
    host_full: Host,
    session_id: str,
    method: str,
    filters: list[str],
) -> None:
    normalized = lay.normalized_path(host_full, session_id)
    if not normalized.exists():
        raise FileNotFoundError(f"No normalized events at {normalized}")

    result = mine_with_method(normalized, method=method, filters=filters)
    json_path = lay.mined_json_path(host_full, session_id, result.method)
    prompt_path = lay.mined_prompt_path(host_full, session_id, result.method)
    write_mining_artifacts(result, json_path, prompt_path)

    flt = f"  filters: {', '.join(filters)}" if filters else ""
    console.print(f"[green]mined {result.host}/{result.session_id} with {result.method}[/green]")
    console.print(f"  json:   {json_path}")
    console.print(f"  prompt: {prompt_path}")
    console.print(f"  candidates: {len(result.candidates)}{flt}")


@app.command("methods")
def methods_cmd():
    """List registered mining methods and filters."""
    m_table = Table(title=f"Mining methods ({len(MINING_METHODS)})")
    m_table.add_column("name")
    m_table.add_column("description")
    for name in sorted(MINING_METHODS):
        m_table.add_row(name, MINING_METHODS[name].description)
    console.print(m_table)

    f_table = Table(title=f"Mining filters ({len(MINING_FILTERS)})")
    f_table.add_column("name")
    f_table.add_column("description")
    for name in sorted(MINING_FILTERS):
        f_table.add_row(name, MINING_FILTERS[name].description)
    console.print(f_table)


def _mine_targets(
    lay: Layout,
    host: str,
    session_id: str,
    *,
    all_sessions: bool,
    include_excluded: bool = False,
) -> list[tuple[Host, str]]:
    hosts = (
        lay.list_normalized_hosts()
        if host.lower() in ("*", "all")
        else [_expand_host(host)]
    )
    if all_sessions or session_id == "*":
        targets: list[tuple[Host, str]] = []
        for h in hosts:
            targets.extend((h, sid) for sid in lay.list_normalized(h))
        return _included_mining_targets(lay, targets, include_excluded)
    if len(hosts) != 1:
        raise typer.BadParameter("When host is *, session_id must be * or --all must be used")
    return _included_mining_targets(
        lay,
        [(hosts[0], session_id)],
        include_excluded,
    )


def _included_mining_targets(
    lay: Layout,
    targets: list[tuple[Host, str]],
    include_excluded: bool,
) -> list[tuple[Host, str]]:
    if include_excluded:
        return targets
    catalog = load_catalog(lay)
    return [
        (host, session_id)
        for host, session_id in targets
        if not (
            (record := catalog.get(f"{host}/{session_id}"))
            and record.excluded
        )
    ]


@taskgen_app.command("methods")
def taskgen_methods_cmd() -> None:
    """List registered taskgen methods T."""
    from .taskgen import list_methods

    table = Table(title="Taskgen methods")
    table.add_column("name")
    table.add_column("purpose")
    table.add_column("scorer")
    table.add_column("description")
    for method in list_methods():
        table.add_row(method.name, method.purpose, method.scorer, method.description)
    console.print(table)


@taskgen_app.command("traces")
def taskgen_traces_cmd(
    host: Optional[list[str]] = typer.Option(None, "--host", help="Restrict to these hosts."),
    project: Optional[list[str]] = typer.Option(None, "--project", help="Restrict to project ids."),
    since: Optional[str] = typer.Option(None, help="Only traces started at/after this ISO time."),
    until: Optional[str] = typer.Option(None, help="Only traces started before this ISO time."),
    interactive_only: bool = typer.Option(False, "--interactive-only"),
    require_git: bool = typer.Option(False, "--require-git"),
    min_tool_calls: int = typer.Option(0, "--min-tool-calls", min=0),
    sample: Optional[int] = typer.Option(None, "--sample", min=0, help="Seeded sample size."),
    seed: int = typer.Option(0, help="Seed for --sample."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON lines instead of a table."),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Show the trace dataset D_t a taskgen method would consume."""
    from .taskgen import TraceDataset

    dataset = TraceDataset.from_archive(
        _layout(root),
        hosts=host or None,
        projects=project or None,
        since=since,
        until=until,
        interactive_only=interactive_only,
        require_git=require_git,
        min_tool_calls=min_tool_calls,
    )
    if sample is not None:
        dataset = dataset.sample(sample, seed=seed)
    if as_json:
        for trace in dataset:
            record = trace.record
            typer.echo(
                json.dumps(
                    {
                        "key": trace.key,
                        "host": trace.host,
                        "session_id": trace.session_id,
                        "project": trace.project_id,
                        "started_at": record.started_at,
                        "tool_calls": record.counts.get("tool_calls", 0),
                        "events_path": str(trace.events_path),
                        "first_prompt": record.first_prompt,
                    },
                    ensure_ascii=False,
                )
            )
        return
    table = Table(title=f"D_t: {len(dataset)} traces")
    table.add_column("started")
    table.add_column("key")
    table.add_column("project")
    table.add_column("tools", justify="right")
    table.add_column("first prompt")
    for trace in dataset:
        record = trace.record
        prompt = " ".join((record.first_prompt or "").split())
        table.add_row(
            (record.started_at or "")[:16],
            trace.key,
            trace.project_id,
            str(record.counts.get("tool_calls", 0)),
            prompt[:80],
        )
    console.print(table)


@taskgen_app.command("generate")
def taskgen_generate_cmd(
    run_id: str = typer.Argument(..., help="Id for this generation run (benchmarks/<run_id>)."),
    method: str = typer.Option("one-shot", "--method", help="Registered taskgen method."),
    key: Optional[list[str]] = typer.Option(None, "--key", help="Use exactly these trace keys."),
    host: Optional[list[str]] = typer.Option(None, "--host", help="Restrict to these hosts."),
    project: Optional[list[str]] = typer.Option(None, "--project", help="Restrict to project ids."),
    since: Optional[str] = typer.Option(None, help="Only traces started at/after this ISO time."),
    until: Optional[str] = typer.Option(None, help="Only traces started before this ISO time."),
    require_git: bool = typer.Option(True, "--require-git/--any-repo"),
    min_tool_calls: int = typer.Option(5, "--min-tool-calls", min=0),
    sample: Optional[int] = typer.Option(None, "--sample", min=0, help="Seeded sample size."),
    seed: int = typer.Option(0, help="Seed for --sample."),
    harness: Optional[str] = typer.Option(None, help="Generator harness (method default if omitted)."),
    model: Optional[str] = typer.Option(None, help="Generator model (method default if omitted)."),
    concurrency: int = typer.Option(1, min=1, help="Traces generated in parallel."),
    repo_root: Optional[Path] = typer.Option(None, help="Local checkout to inspect read-only."),
    option: Optional[list[str]] = typer.Option(
        None, "--option", "-o", help="Method option KEY=VALUE (VALUE parsed as JSON when it can be)."
    ),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Generate a run of tasks from selected traces (re-running the same id resumes)."""
    from .taskgen import TraceDataset, generate

    dataset = TraceDataset.from_archive(
        _layout(root),
        keys=key or None,
        hosts=host or None,
        projects=project or None,
        since=since,
        until=until,
        interactive_only=not key,
        require_git=require_git and not key,
        min_tool_calls=0 if key else min_tool_calls,
    )
    if sample is not None:
        dataset = dataset.sample(sample, seed=seed)
    if not len(dataset):
        console.print("[red]no traces match these filters[/red]")
        raise typer.Exit(1)
    options: dict[str, Any] = {"concurrency": concurrency}
    for entry in option or []:
        name, sep, raw = entry.partition("=")
        if not sep or not name.strip():
            console.print(f"[red]--option must be KEY=VALUE, got {entry!r}[/red]")
            raise typer.Exit(2)
        try:
            options[name.strip()] = json.loads(raw)
        except json.JSONDecodeError:
            options[name.strip()] = raw
    if harness:
        options["harness"] = harness
    if model:
        options["model"] = model
    if repo_root is not None:
        options["repo_root"] = repo_root
    console.print(f"generating {method} tasks from {len(dataset)} traces into run {run_id!r}")
    result = generate(method, dataset, taskset_id=run_id, **options)
    counts = ", ".join(f"{k}={v}" for k, v in dict(result.manifest.get("decision_counts") or {}).items())
    console.print(f"[green]{result.task_count} tasks[/green] ({counts}) -> {result.path}")


@taskgen_app.command("runs")
def taskgen_runs_cmd(
    run_id: Optional[str] = typer.Argument(None, help="Show this run's tasks instead of all runs."),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """List generation runs, or the tasks in one run."""
    from .taskgen.library import LibraryError, list_runs, load_run

    lay = _layout(root)
    if run_id is None:
        table = Table(title="Taskgen runs")
        for column in ("run", "method", "created", "generator", "traces", "tasks"):
            table.add_column(column)
        for run in list_runs(lay):
            generator = run.manifest.get("generator") or {}
            table.add_row(
                run.id,
                run.method,
                (run.created_at or "")[:16],
                " · ".join(str(v) for v in (generator.get("harness"), generator.get("model")) if v),
                str(run.manifest.get("trace_count", "?")),
                str(run.manifest.get("task_count", "?")),
            )
        console.print(table)
        return
    try:
        run = load_run(lay, run_id)
    except LibraryError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    table = Table(title=f"Run {run.id}")
    for column in ("task", "title", "project", "start"):
        table.add_column(column)
    for task_id, task in run.tasks().items():
        table.add_row(
            f"{run.id}/{task_id}",
            str(task.get("title") or ""),
            str((task.get("source") or {}).get("project") or ""),
            str(task.get("start_commit") or "")[:10],
        )
    console.print(table)


def _eval_call(action: Any) -> Any:
    from .taskgen.library import LibraryError

    try:
        return action()
    except LibraryError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc


def _task_refs(values: list[str]) -> list[Any]:
    from .taskgen.library import TaskRef

    return _eval_call(lambda: [TaskRef.parse(value) for value in values])


@eval_app.command("create")
def eval_create_cmd(
    name: str = typer.Argument(..., help="Display name; the id is derived from it."),
    eval_id: Optional[str] = typer.Option(None, "--id", help="Explicit eval id."),
    description: str = typer.Option("", help="What this eval measures."),
    task: Optional[list[str]] = typer.Option(None, "--task", help="<run_id>/<task_id> to add."),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Create an eval, optionally seeding it with tasks."""
    from .taskgen.library import create_eval

    lay = _layout(root)
    refs = _task_refs(task or [])
    item = _eval_call(
        lambda: create_eval(lay, name, eval_id=eval_id, description=description, tasks=refs)
    )
    console.print(f"[green]created eval {item.id}[/green] with {len(item.tasks)} tasks")


@eval_app.command("list")
def eval_list_cmd(root: Optional[Path] = typer.Option(None, help="rollout-memory root")) -> None:
    """List evals."""
    from .taskgen.library import list_evals

    table = Table(title="Evals")
    for column in ("id", "name", "tasks", "updated"):
        table.add_column(column)
    for item in list_evals(_layout(root)):
        table.add_row(item.id, item.name, str(len(item.tasks)), item.updated_at[:16])
    console.print(table)


@eval_app.command("show")
def eval_show_cmd(
    eval_id: str = typer.Argument(...),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Show an eval's tasks."""
    from .taskgen.library import eval_tasks, load_eval

    lay = _layout(root)
    item = _eval_call(lambda: load_eval(lay, eval_id))
    console.print(f"[bold]{item.name}[/bold] ({item.id}) {item.description}")
    table = Table()
    for column in ("task", "title", "start"):
        table.add_column(column)
    for entry in eval_tasks(lay, item):
        task = entry["task"] or {}
        title = "[red]missing[/red]" if entry["missing"] else str(task.get("title") or "")
        table.add_row(entry["ref"], title, str(task.get("start_commit") or "")[:10])
    console.print(table)


@eval_app.command("add")
def eval_add_cmd(
    eval_id: str = typer.Argument(...),
    tasks: list[str] = typer.Argument(..., help="<run_id>/<task_id> references."),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Add tasks to an eval."""
    from .taskgen.library import add_tasks

    lay = _layout(root)
    refs = _task_refs(tasks)
    item, added = _eval_call(lambda: add_tasks(lay, eval_id, refs))
    console.print(f"added {len(added)} task(s); {item.id} now has {len(item.tasks)}")


@eval_app.command("remove")
def eval_remove_cmd(
    eval_id: str = typer.Argument(...),
    tasks: list[str] = typer.Argument(..., help="<run_id>/<task_id> references."),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Remove tasks from an eval."""
    from .taskgen.library import remove_tasks

    lay = _layout(root)
    refs = _task_refs(tasks)
    item, removed = _eval_call(lambda: remove_tasks(lay, eval_id, refs))
    console.print(f"removed {len(removed)} task(s); {item.id} now has {len(item.tasks)}")


@eval_app.command("delete")
def eval_delete_cmd(
    eval_id: str = typer.Argument(...),
    yes: bool = typer.Option(False, "--yes", help="Do not ask for confirmation."),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Delete an eval (its tasks stay in their runs)."""
    from .taskgen.library import delete_eval

    if not yes:
        typer.confirm(f"Delete eval {eval_id}?", abort=True)
    lay = _layout(root)
    _eval_call(lambda: delete_eval(lay, eval_id))
    console.print(f"deleted eval {eval_id}")


@eval_app.command("export")
def eval_export_cmd(
    eval_id: str = typer.Argument(...),
    dest: Path = typer.Argument(..., help="Folder to write the self-contained eval into."),
    force: bool = typer.Option(False, "--force", help="Replace a non-empty destination."),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Copy an eval's problems, graders and metadata into one folder."""
    from .taskgen.library import export_eval

    lay = _layout(root)
    path = _eval_call(lambda: export_eval(lay, eval_id, dest, force=force))
    console.print(f"[green]exported {eval_id}[/green] -> {path}")


@eval_app.command("run")
def eval_run_cmd(
    eval_id: str = typer.Argument(...),
    agent: Optional[Path] = typer.Option(
        None, "--agent", help="Ghostlab agent config (YAML/JSON) to solve the tasks with."
    ),
    harness: Optional[str] = typer.Option(None, help="Harness, when no --agent config is given."),
    model: Optional[str] = typer.Option(None, help="Model, or override the --agent config's model."),
    label: Optional[str] = typer.Option(None, help="Result label (default: the agent's name)."),
    timeout: int = typer.Option(1800, help="Seconds per agent attempt (without --agent)."),
    concurrency: int = typer.Option(2, min=1, help="Tasks solved in parallel."),
    grader_timeout: int = typer.Option(900, min=1, help="Seconds per grader run."),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Solve every task of an eval with a Ghostlab agent and grade the attempts."""
    import ghostlab  # type: ignore[import-untyped]

    from .taskgen.runner import run_eval, solver_agent

    if agent is not None:
        try:
            solver = ghostlab.Agent.load(agent, **({"model": model} if model else {}))
        except (ghostlab.ConfigError, OSError) as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1) from exc
    elif harness and model:
        solver = solver_agent(harness=harness, model=model, timeout=timeout)
    else:
        console.print("[red]pass --agent <config> or both --harness and --model[/red]")
        raise typer.Exit(2)
    lay = _layout(root)
    result = _eval_call(lambda: run_eval(
        lay, eval_id, solver, label=label, concurrency=concurrency, grader_timeout=grader_timeout,
    ))
    summary = result.manifest["summary"]
    console.print(
        f"[green]{result.label}[/green]: {summary['passed']}/{summary['tasks']} passed, "
        f"mean score {summary['mean_score']:.2f} -> {result.path}"
    )


@eval_app.command("results")
def eval_results_cmd(
    eval_id: str = typer.Argument(...),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Compare every agent run of an eval, task by task."""
    from .taskgen.library import load_eval
    from .taskgen.runner import list_eval_runs

    lay = _layout(root)
    item = _eval_call(lambda: load_eval(lay, eval_id))
    runs = list_eval_runs(lay, eval_id)
    if not runs:
        console.print(f"no runs yet; try: retro eval run {eval_id} --harness copilot --model <model>")
        return
    table = Table(title=f"{item.name}: {len(runs)} agent run(s)")
    table.add_column("task")
    for run in runs:
        table.add_column(run.label, justify="right")
    results = [{r["ref"]: r for r in run.results()} for run in runs]
    for entry in item.tasks:
        ref = f"{entry['run_id']}/{entry['task_id']}"
        title = next((r[ref].get("title") for r in results if ref in r), None) or ref
        cells = []
        for by_ref in results:
            r = by_ref.get(ref)
            if r is None:
                cells.append("—")
            elif r.get("status") != "graded":
                cells.append(f"[yellow]{r.get('status')}[/yellow]")
            else:
                mark = "[green]pass[/green]" if r.get("passed") else "[red]fail[/red]"
                cells.append(f"{mark} {float(r.get('score') or 0):.2f}")
        table.add_row(str(title)[:70], *cells)
    table.add_section()
    summaries = [run.manifest.get("summary") or {} for run in runs]
    table.add_row("[bold]passed[/bold]", *[f"{s.get('passed', 0)}/{s.get('tasks', 0)}" for s in summaries])
    table.add_row("[bold]mean score[/bold]", *[f"{s.get('mean_score', 0):.2f}" for s in summaries])
    table.add_row("[bold]errors[/bold]", *[str(s.get("errors", 0)) for s in summaries])
    table.add_row(
        "[bold]mean agent time[/bold]",
        *[f"{s['mean_agent_seconds']:.0f}s" if s.get("mean_agent_seconds") else "—" for s in summaries],
    )
    console.print(table)


@app.command("render")
def render_cmd(
    host: str = typer.Argument(..., help="registered or archived host ID"),
    session_id: str = typer.Argument(...),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
    include_noise: bool = typer.Option(
        False,
        "--include-noise",
        help="Include lifecycle, metadata, and usage telemetry",
    ),
):
    """Re-render markdown from already-imported normalized events."""
    lay = _layout(root)
    host_full = _expand_host(host)
    normalized = lay.normalized_path(host_full, session_id)
    if not normalized.exists():
        console.print(f"[red]No normalized events at {normalized}[/red]")
        raise typer.Exit(1)
    dest = lay.rendered_path(host_full, session_id)
    n = render_file(normalized, dest, include_noise=include_noise)
    console.print(f"rendered {dest}  ({n:,} bytes)")


@app.command("show")
def show_cmd(
    host: str = typer.Argument(..., help="registered or archived host ID"),
    session_id: str = typer.Argument(...),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
):
    """Show artifact paths and basic stats for an imported session."""
    lay = _layout(root)
    host_full = _expand_host(host)
    raw_dir = lay.raw_dir(host_full, session_id)
    normalized = lay.normalized_path(host_full, session_id)
    rendered = lay.rendered_path(host_full, session_id)
    if not any((raw_dir.exists(), normalized.exists(), rendered.exists())):
        console.print(f"[red]No artifacts found for {host_full}/{session_id}[/red]")
        raise typer.Exit(1)

    table = Table(title=f"{host_full}/{session_id}")
    table.add_column("artifact")
    table.add_column("path")
    table.add_column("status")
    table.add_row("raw/", str(raw_dir), "✓" if raw_dir.exists() else "missing")
    table.add_row("normalized", str(normalized), "✓" if normalized.exists() else "missing")
    table.add_row("rendered", str(rendered), "✓" if rendered.exists() else "missing")
    console.print(table)

    if normalized.exists():
        counts: dict[str, int] = {}
        total = 0
        for ev in read_events(normalized):
            counts[ev.event_type] = counts.get(ev.event_type, 0) + 1
            total += 1
        console.print(f"\n[bold]Event counts[/bold] (total {total}):")
        for k, v in sorted(counts.items()):
            console.print(f"  {k:<14} {v}")


def _expand_host(host: str) -> Host:
    try:
        return canonical_source_host(host)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


# ---- global config / archive / sync -----------------------------------------


@config_app.command("show")
def config_show() -> None:
    """Show effective per-user paths and periodic settings."""
    config = load_config()
    table = Table(title=f"Retro configuration ({config_path()})")
    table.add_column("setting")
    table.add_column("value")
    for key, value in config.to_dict().items():
        table.add_row(key, str(value))
    console.print(table)


@config_app.command("set")
def config_set(
    key: str = typer.Argument(
        ...,
        help="archive-root|dashboard-dir|sync-interval|derived-interval|sync-on-login",
    ),
    value: str = typer.Argument(...),
) -> None:
    """Update one per-user setting."""
    normalized = key.lower().replace("_", "-")
    updates: dict[str, object]
    if normalized == "archive-root":
        updates = {"archive_root": str(Path(value).expanduser().resolve())}
    elif normalized == "dashboard-dir":
        updates = {"dashboard_dir": str(Path(value).expanduser().resolve())}
    elif normalized == "sync-interval":
        from .schedule import parse_interval

        updates = {"sync_interval_seconds": parse_interval(value)}
    elif normalized == "derived-interval":
        from .schedule import parse_interval

        updates = {"derived_interval_seconds": parse_interval(value)}
    elif normalized == "sync-on-login":
        lowered = value.lower()
        if lowered not in {"true", "false", "yes", "no", "1", "0"}:
            raise typer.BadParameter("sync-on-login must be true or false")
        updates = {"sync_on_login": lowered in {"true", "yes", "1"}}
    else:
        raise typer.BadParameter(
            "key must be archive-root, dashboard-dir, sync-interval, "
            "derived-interval, or sync-on-login"
        )
    update_config(**updates)
    path = config_path()
    console.print(f"[green]updated[/green] {path}")


@app.command("setup")
def setup_cmd(
    archive_root: Optional[Path] = typer.Option(
        None,
        "--archive-root",
        help="Global archive root",
    ),
    dashboard_dir: Optional[Path] = typer.Option(
        None,
        "--dashboard-dir",
        help="Generated dashboard directory",
    ),
    periodic: str = typer.Option("15m", "--periodic", help="Capture interval, e.g. 15m or 1h"),
    derived_every: str = typer.Option(
        "6h",
        "--derived-every",
        help="Minimum interval between scheduled signal/dashboard rebuilds",
    ),
    no_schedule: bool = typer.Option(False, "--no-schedule", help="Save config without launchd"),
    capture_hooks: bool = typer.Option(
        False,
        "--capture-hooks/--no-capture-hooks",
        help=(
            "Also install agent-host session hooks that run `retro capture` "
            "(edits ~/.claude, ~/.codex and ~/.copilot configuration)"
        ),
    ),
) -> None:
    """Configure global storage and optionally install periodic capture."""
    from .archive_health import archive_access
    from .schedule import install_schedule, parse_interval

    current = load_config()
    interval = parse_interval(periodic)
    derived_interval = parse_interval(derived_every)
    config = dataclasses.replace(
        current,
        archive_root=str((archive_root or Path(current.archive_root)).expanduser().resolve()),
        dashboard_dir=str((dashboard_dir or Path(current.dashboard_dir)).expanduser().resolve()),
        sync_interval_seconds=interval,
        derived_interval_seconds=derived_interval,
        sync_on_login=True,
    )
    for label, target in (
        ("archive", Path(config.archive_root)),
        ("dashboard", Path(config.dashboard_dir)),
    ):
        access = archive_access(target)
        if not access.mounted or not access.accessible:
            raise typer.BadParameter(
                access.message or f"{label} path is not accessible: {target}"
            )
    path = save_config(config)
    Layout(Path(config.archive_root)).ensure()
    Path(config.dashboard_dir).mkdir(parents=True, exist_ok=True)
    console.print(f"[green]configured Retro:[/green] {path}")
    console.print(f"  archive:   {config.archive_root}")
    console.print(f"  dashboard: {config.dashboard_dir}")
    if not no_schedule:
        plist = install_schedule(interval)
        console.print(f"  schedule:  {plist}  (every {interval}s)")
    if capture_hooks:
        from .capture_hooks import install_hooks

        for change in install_hooks():
            console.print(f"  hook {change.host}: {change.action}  {change.path}")
    else:
        console.print(
            "  hooks:     not installed "
            "(run `retro capture hooks install` for start/end repository state)"
        )


@archive_app.command("plan")
def archive_plan(
    sources: list[Path] = typer.Option(..., "--from", help="Source rollout-memory root"),
    into: Path = typer.Option(..., "--into", help="Canonical destination root"),
    experiments_from: Optional[list[Path]] = typer.Option(
        None,
        "--experiments-from",
        help="Repository root containing logs/ and root evaluation JSON",
    ),
    dashboard_dir: Optional[Path] = typer.Option(None, "--dashboard-dir"),
) -> None:
    """Create a checksummed migration plan without copying archive data."""
    from .archive import create_migration_plan

    plan = create_migration_plan(
        sources,
        into,
        experiment_roots=experiments_from,
        dashboard_dir=dashboard_dir,
    )
    data = json.loads(plan.read_text(encoding="utf-8"))
    console.print(f"[green]migration plan:[/green] {plan}")
    console.print(json.dumps(data["summary"], indent=2))


@archive_app.command("migrate")
def archive_migrate(
    plan: Path = typer.Option(..., "--plan"),
    rebuild: bool = typer.Option(False, "--rebuild-derived"),
) -> None:
    """Execute a migration plan using atomic, checksummed copies."""
    from .archive import execute_migration, rebuild_derived_artifacts

    result = execute_migration(plan)
    console.print(f"[green]copied migration {result['migration_id']}[/green]")
    console.print(json.dumps(result["summary"], indent=2))
    if rebuild:
        report = rebuild_derived_artifacts(plan)
        console.print(
            f"[green]rebuilt derived artifacts for "
            f"{report['rendered_sessions']} sessions[/green]"
        )


@archive_app.command("verify")
def archive_verify(
    plan: Path = typer.Option(..., "--plan"),
) -> None:
    """Verify migrated checksums, event references, sessions, and memory DB."""
    from .archive import verify_migration

    report = verify_migration(plan)
    console.print(json.dumps(report, indent=2))
    if not report["ok"]:
        raise typer.Exit(1)


@archive_app.command("cutover")
def archive_cutover(
    plan: Path = typer.Option(..., "--plan"),
    link_path: Path = typer.Option(..., "--link-path"),
) -> None:
    """Replace a verified legacy archive directory with a compatibility symlink."""
    from .archive import cutover_compatibility_link

    link = cutover_compatibility_link(plan, link_path)
    console.print(f"[green]compatibility path ready:[/green] {link} -> {link.resolve()}")


@archive_app.command("repair-refs")
def archive_repair_refs(
    root: Optional[Path] = typer.Option(None, help="Override configured archive root"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report without rewriting files"),
) -> None:
    """Make archive-internal normalized raw references relocatable."""
    from .archive import repair_archive_refs

    report = repair_archive_refs(default_layout(root), dry_run=dry_run)
    console.print_json(data=report)
    if not report["ok"]:
        raise typer.Exit(1)


@app.command("sync")
def sync_cmd(
    root: Optional[Path] = typer.Option(None, help="Override configured archive root"),
    dashboard_dir: Optional[Path] = typer.Option(None, "--dashboard-dir"),
    scheduled: bool = typer.Option(False, "--scheduled", hidden=True),
    force_derived: bool = typer.Option(
        False,
        "--force-derived",
        help="Recompute all signals, memory, and dashboard data",
    ),
) -> None:
    """Capture changed local sessions and refresh derived portfolio artifacts."""
    from .sync import run_sync

    report = run_sync(
        default_layout(root),
        dashboard_dir=dashboard_dir,
        scheduled=scheduled,
        force_derived=force_derived,
    )
    console.print(
        f"[{'green' if report.status == 'success' else 'yellow'}]"
        f"sync {report.status}[/]"
    )
    console.print(
        f"  imported={len(report.imported)} unchanged={len(report.unchanged)} "
        f"failures={len(report.failures)}"
    )
    if report.warning:
        console.print(f"[yellow]{report.warning}[/yellow]")
    for failure in report.failures:
        console.print(f"[red]{failure['session']}: {failure['error']}[/red]")
    if report.status == "skipped" and report.skip_reason:
        console.print(f"[yellow]{report.skip_reason}[/yellow]")
    if report.status not in {"success"} and not (
        scheduled and report.status == "skipped"
    ):
        raise typer.Exit(1)


@schedule_app.command("install")
def schedule_install(
    every: str = typer.Option("15m", "--every"),
) -> None:
    """Install or replace the current user's macOS LaunchAgent."""
    from .schedule import install_schedule, parse_interval

    interval = parse_interval(every)
    update_config(sync_interval_seconds=interval)
    path = install_schedule(interval)
    console.print(f"[green]schedule installed:[/green] {path}")


@schedule_app.command("status")
def schedule_status_cmd() -> None:
    """Show periodic capture installation and loaded state."""
    from .schedule import schedule_status

    console.print_json(data=schedule_status())


@schedule_app.command("run-now")
def schedule_run_now() -> None:
    """Ask launchd to start the periodic capture job now."""
    from .schedule import run_now

    run_now()
    console.print("[green]scheduled sync started[/green]")


@schedule_app.command("uninstall")
def schedule_uninstall() -> None:
    """Unload and remove Retro's user LaunchAgent."""
    from .schedule import uninstall_schedule

    path = uninstall_schedule()
    console.print(f"[green]schedule removed:[/green] {path}")


@app.command("doctor")
def doctor_cmd() -> None:
    """Report global archive, source, disk, and scheduler health."""
    from .archive_health import (
        archive_access,
        duplicate_volume_mounts,
        scheduled_archive_access,
    )
    from .capture_hooks import capture_coverage, hook_status
    from .schedule import schedule_status
    from .sync import STAGE_NAMES

    layout = default_layout()
    dashboard = resolve_dashboard_dir()
    access = archive_access(layout.root)
    scheduled_access = scheduled_archive_access(layout.root)
    errors: list[str] = []
    warnings: list[str] = []
    table = Table(title="Retro global archive")
    table.add_column("check")
    table.add_column("value")
    table.add_row("config", str(config_path()))
    table.add_row("archive", str(layout.root))
    table.add_row("dashboard", str(dashboard))
    table.add_row("archive volume", access.volume or "internal filesystem")
    table.add_row("archive volume mounted", str(access.mounted))
    table.add_row("scheduled archive access", str(scheduled_access["accessible"]))
    table.add_row("scheduled access evidence", str(scheduled_access["evidence"]))
    if access.message:
        table.add_row("archive access detail", access.message)
    if scheduled_access.get("message") and scheduled_access["message"] != access.message:
        table.add_row("scheduled access detail", str(scheduled_access["message"]))
    if not access.mounted or not access.accessible:
        errors.append(access.message or "archive is unavailable")
    elif not scheduled_access["accessible"]:
        errors.append(str(scheduled_access["message"]))
    if access.volume:
        duplicates = duplicate_volume_mounts(Path(access.volume))
        if duplicates:
            message = (
                f"Expected {access.volume}, but duplicate mounted volume(s) exist: "
                + ", ".join(str(path) for path in duplicates)
            )
            table.add_row("duplicate volume mounts", f"ERROR: {message}")
            errors.append(message)
    table.add_row("archive state", str(layout.state_dir()))
    table.add_row("archive lock", str(layout.lock_path()))
    table.add_row("sync state", str(layout.sync_state_path()))
    if access.mounted and access.accessible:
        usage_path = Path(access.volume) if access.volume else layout.root.parent
        while not usage_path.exists() and usage_path.parent != usage_path:
            usage_path = usage_path.parent
        free = shutil.disk_usage(usage_path).free
        table.add_row("free space", f"{free / 1024**3:.1f} GiB")
        normalized_count = (
            sum(
                len(layout.list_normalized(host))
                for host in layout.list_normalized_hosts()
            )
            if layout.root.is_dir()
            else 0
        )
        table.add_row("normalized sessions", str(normalized_count))
        coverage = capture_coverage(layout)
        table.add_row(
            f"capture coverage ({coverage.days}d)",
            f"{coverage.summary()} [{coverage.source}]",
        )
        if coverage.sessions and coverage.with_start == 0:
            message = (
                "no recent session has repo_start.json; run "
                "`retro capture hooks install` so benchmarks get an exact base state"
            )
            warnings.append(message)
            table.add_row("capture coverage detail", f"WARNING: {message}")
        try:
            sync_state = json.loads(
                layout.sync_state_path().read_text(encoding="utf-8")
            )
        except FileNotFoundError:
            sync_state = {}
        except (OSError, json.JSONDecodeError) as exc:
            sync_state = {}
            message = f"cannot read sync state: {type(exc).__name__}: {exc}"
            warnings.append(message)
            table.add_row("sync state detail", f"WARNING: {message}")
        stages = sync_state.get("stages") if isinstance(sync_state, dict) else {}
        for name in STAGE_NAMES:
            record = stages.get(name) if isinstance(stages, dict) else None
            value = (
                record.get("status", "never run")
                if isinstance(record, dict)
                else "never run"
            )
            table.add_row(f"last sync {name}", str(value))
    legacy_root = user_data_dir() / "rollout-memory"
    if legacy_root != layout.root and legacy_root.is_dir():
        try:
            has_legacy_data = next(legacy_root.iterdir(), None) is not None
        except OSError:
            has_legacy_data = True
        if has_legacy_data:
            message = f"legacy archive data remains at {legacy_root}"
            warnings.append(message)
            table.add_row("legacy archive", f"WARNING: {message}")
    stale_dashboard = (
        sorted(dashboard.parent.glob(".retro-dashboard-*"))
        if dashboard.parent.is_dir()
        else []
    )
    if stale_dashboard:
        message = ", ".join(str(path) for path in stale_dashboard)
        warnings.append(f"stale dashboard staging directories: {message}")
        table.add_row("dashboard staging", f"WARNING: {message}")
    for result in doctor_sources():
        table.add_row(
            f"source provider {result.record.name}",
            "ok" if result.ok else f"ERROR: {result.message}",
        )
        if not result.ok:
            errors.append(
                f"{result.record.name} provider failed: {result.message}"
            )
    status = schedule_status()
    table.add_row("schedule installed", str(status.get("installed")))
    table.add_row("schedule loaded", str(status.get("loaded")))
    table.add_row("schedule logs", str(user_log_dir()))
    for hook in hook_status():
        table.add_row(f"capture hook {hook.host}", f"{hook.summary()}  {hook.path}")
    for warning in warnings:
        table.add_row("warning", warning)
    console.print(table)
    if errors:
        raise typer.Exit(1)


# ---- signals ----------------------------------------------------------------


@signal_app.command("list")
def signal_list(
    category: Optional[str] = typer.Option(
        None,
        "--category",
        help="Filter by category: usage|activity|outcome|friction|efficiency|collaboration|risk|quality|work",
    ),
    describe: bool = typer.Option(
        False, "--describe", help="Include the full definition of each signal"
    ),
):
    """List registered signals with their metadata."""
    table = Table(
        title=f"Signals ({len(SIGNAL_REGISTRY)} registered, set {definitions_version()})"
    )
    table.add_column("id", no_wrap=True, style="cyan")
    table.add_column("category", no_wrap=True)
    table.add_column("kind", no_wrap=True)
    table.add_column("unit", no_wrap=True)
    table.add_column("polarity", no_wrap=True)
    table.add_column("method", no_wrap=True)
    table.add_column("v", justify="right", no_wrap=True)
    if describe:
        table.add_column("description", overflow="fold", ratio=2)
    for signal_id in sorted(SIGNAL_REGISTRY):
        definition = SIGNAL_REGISTRY[signal_id]
        if category and definition.category != category:
            continue
        row = [
            definition.id,
            definition.category,
            definition.kind,
            definition.unit or "",
            definition.polarity,
            definition.method,
            str(definition.version),
        ]
        if describe:
            row.append(definition.description)
        table.add_row(*row)
    console.print(table)


class _CatalogSlice:
    """Included catalog records, optionally narrowed to one host or session list."""

    def __init__(
        self,
        catalog: Catalog,
        *,
        host: str | None,
        session_ids: list[str] | None,
    ) -> None:
        self._catalog = catalog
        self._host = host
        self._session_ids = set(session_ids) if session_ids else None

    def included(self) -> Iterator[SessionRecord]:
        for record in self._catalog.included():
            if self._host is not None and record.host != self._host:
                continue
            if self._session_ids is not None and record.session_id not in self._session_ids:
                continue
            yield record


@signal_app.command("run")
def signal_run(
    host: Optional[str] = typer.Option(None, help="Restrict to one host ID"),
    session_id: Optional[str] = typer.Option(
        None, "--session-id", help="Restrict to session ids (comma separated)"
    ),
    force: bool = typer.Option(False, "--force", help="Recompute every session"),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
):
    """Update signals/sessions.jsonl for every included catalog session."""
    lay = _layout(root)
    host_full = _expand_host(host) if host else None
    sids = [s.strip() for s in session_id.split(",") if s.strip()] if session_id else None
    with archive_lock(lay):
        update_catalog(lay)
        source = _CatalogSlice(load_catalog(lay), host=host_full, session_ids=sids)
        update = update_signals(
            lay,
            source,
            force=force,
            host=host_full,
            session_ids=sids,
            prune=not (host_full or sids),
        )
    console.print(
        f"[green]signals up to date[/green] set={update.version} sessions={update.total:,} "
        f"added={len(update.added_keys):,} changed={len(update.changed_keys):,} "
        f"removed={len(update.removed_keys):,} reused={update.reused:,} "
        f"in {update.duration_s:.1f}s"
    )
    signals_root = lay.root / "signals"
    console.print(f"  definitions {signals_root / 'definitions.json'}")
    console.print(f"  sessions    {signals_root / 'sessions.jsonl'}")


@signal_app.command("show")
def signal_show(
    host: str = typer.Argument(..., help="registered or archived host ID"),
    session_id: str = typer.Argument(...),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
):
    """Show every stored signal value for one session."""
    lay = _layout(root)
    host_full = _expand_host(host)
    key = f"{host_full}/{session_id}"
    store = load_signal_store(lay)
    record = store.record(key)
    if record is None:
        console.print(
            f"[yellow]No stored signals for {key}. Run `retro signal run` first.[/yellow]"
        )
        raise typer.Exit(1)
    definitions = {item["id"]: item for item in store.definitions}
    evidence = store.evidence(key)
    confidence = store.confidence(key)

    table = Table(title=f"Signals for {key}")
    table.add_column("id")
    table.add_column("category")
    table.add_column("value")
    table.add_column("unit")
    table.add_column("conf", justify="right")
    table.add_column("evidence")
    for signal_id, value in sorted(record.get("values", {}).items()):
        definition = definitions.get(signal_id, {})
        refs = evidence.get(signal_id) or []
        table.add_row(
            signal_id,
            str(definition.get("category") or ""),
            str(value),
            str(definition.get("unit") or ""),
            f"{confidence.get(signal_id, 1.0):.2f}",
            ", ".join(refs[:2]),
        )
    console.print(table)


@signal_app.command("summary")
def signal_summary(
    signal: Optional[str] = typer.Option(
        None, "--signal", help="Restrict to signal ids (comma separated)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit the raw summary as JSON"),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
):
    """Aggregate stored signal values across every evaluated session."""
    lay = _layout(root)
    store = load_signal_store(lay)
    if not len(store):
        console.print("[yellow]No signal store yet. Run `retro signal run` first.[/yellow]")
        raise typer.Exit(1)
    wanted = {s.strip() for s in signal.split(",") if s.strip()} if signal else None
    summary = summarize(store.all_values(), store.definitions)
    blocks = summary["signals"]
    if wanted:
        blocks = {k: v for k, v in blocks.items() if k in wanted}
    if as_json:
        import json as _json

        console.print_json(_json.dumps({"sessions": summary["sessions"], "signals": blocks}))
        return
    table = Table(title=f"Signal summary ({summary['sessions']:,} sessions)")
    table.add_column("id")
    table.add_column("category")
    table.add_column("n", justify="right")
    table.add_column("summary")
    for signal_id, block in sorted(blocks.items()):
        if "true_rate" in block:
            text = f"true {block['true']}/{block['n']} ({block['true_rate']:.0%})"
        elif "counts" in block:
            text = ", ".join(f"{k}={v}" for k, v in list(block["counts"].items())[:4])
        else:
            text = (
                f"median {block['median']:g}  p90 {block['p90']:g}  "
                f"mean {block['mean']:g}  sum {block['sum']:g}"
            )
        table.add_row(signal_id, str(block.get("category") or ""), f"{block['n']:,}", text)
    console.print(table)


# ---- dashboard --------------------------------------------------------------


@dashboard_app.command("build")
def dashboard_build(
    mode: str = typer.Option(
        "auto",
        "--mode",
        help="auto reuses unchanged session-detail shards; full rebuilds every shard.",
    ),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
    out: Optional[Path] = typer.Option(None, "--out", help="dashboard directory"),
    publish: bool = typer.Option(
        True,
        "--publish/--no-publish",
        help="Publish a new generation atomically, or write straight into --out.",
    ),
):
    """Build the static dashboard from the session catalog and the signal store."""
    from .dashboard import BUILD_MODES, build_dashboard

    if mode not in BUILD_MODES:
        raise typer.BadParameter(f"mode must be one of: {', '.join(BUILD_MODES)}")

    layout = _layout(root)
    report = build_dashboard(layout, resolve_dashboard_dir(out), mode=mode, publish=publish)
    console.print(f"[green]dashboard ready:[/green] {report.index_path}")
    console.print(
        f"  sessions={report.sessions:,} included={report.included:,} "
        f"scored={report.with_signals:,} signals={report.signal_definitions}"
    )
    console.print(
        f"  shards: included={report.session_shards} excluded={report.excluded_shards} "
        f"signals={report.signal_shards} detail={report.detail_shards}"
        f"+{report.excluded_detail_shards} (reused {report.detail_cached})"
    )
    console.print(
        f"  size={report.bytes_total / 1_048_576:.1f} MiB "
        f"index={report.index_bytes / 1024:.0f} KiB in {report.duration_s:.1f}s"
    )
    for warning in report.warnings:
        console.print(f"[yellow]  ! {warning}[/yellow]")


@dashboard_app.command("view")
def dashboard_view(
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
    limit: int = typer.Option(25, "--limit", help="rows per table"),
    interactive: Optional[bool] = typer.Option(
        None,
        "--interactive/--no-interactive",
        help="Force or suppress the interactive loop (default: auto-detect a TTY).",
    ),
):
    """Browse the catalog, projects, sessions and signals in the terminal."""
    from .dashboard import run_terminal_dashboard

    run_terminal_dashboard(
        _layout(root),
        interactive=interactive,
        console=console,
        limit=limit,
    )


@dashboard_app.command("serve")
def dashboard_serve(
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
    out: Optional[Path] = typer.Option(None, "--out", help="dashboard directory"),
    port: int = typer.Option(8877, "--port", min=1, max=65535, help="Loopback-only HTTP port"),
) -> None:
    """Rebuild and serve the dashboard on localhost, with eval editing enabled."""
    from .dashboard import build_dashboard
    from .dashboard.server import DashboardServer, EvalController

    layout, directory = _layout(root), resolve_dashboard_dir(out)
    try:
        build_dashboard(layout, directory, mode="auto", publish=True)
        server = DashboardServer(EvalController(layout, directory), port)
    except OSError as exc:
        console.print(f"[red]dashboard server failed: {exc}[/red]")
        raise typer.Exit(1) from exc
    console.print(f"[green]local dashboard:[/green] http://127.0.0.1:{port}/index.html#/tasks")
    console.print("Evals can be created and edited from Tasks and Evals while this server runs.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        console.print("Stopping the local dashboard.")
    finally:
        server.server_close()


@app.command("analyze")
def analyze(
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
    host: Optional[str] = typer.Option(None, help="Restrict to one host ID"),
) -> None:
    """Analyze command and tool call patterns across imported sessions."""
    from .signals import analyze_sessions, generate_report, render_console_report

    lay = _layout(root)
    with archive_lock(lay):
        update_catalog(lay)
        source = _CatalogSlice(
            load_catalog(lay), host=_expand_host(host) if host else None, session_ids=None,
        )
    stats = analyze_sessions(lay, source)
    render_console_report(stats)

    report_path = lay.root / "analysis_report.md"
    generate_report(stats, report_path)
    console.print()
    console.print(f"[green]Wrote analysis report to:[/green] [bold]{report_path}[/bold]")


# ---- memory -----------------------------------------------------------------


@memory_app.command("init")
def memory_init(
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Create the memory directory and empty SQLite index."""
    from .memory_store import init

    lay = _layout(root)
    init(lay)
    console.print(f"[green]memory index ready:[/green] {lay.memory_index_path()}")


@memory_app.command("reindex")
def memory_reindex(
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Rebuild index.sqlite from flat-file memory sources."""
    from .memory_store import reindex

    lay = _layout(root)
    with archive_lock(lay):
        update_catalog(lay)
        report = reindex(lay)
    console.print(f"[green]indexed {report.indexed} memories[/green]")
    console.print(f"  items.jsonl records: {report.source_records}")
    console.print(f"  mined artifacts:     {report.mined_records}")
    console.print(f"  evidence refs:       {report.evidence_refs}")
    console.print(f"  wiki links:          {report.links}")
    console.print(f"  sqlite:              {lay.memory_index_path()}")


@memory_app.command("doctor")
def memory_doctor(
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Report memory index health and counts."""
    from .memory_store import doctor

    lay = _layout(root)
    report = doctor(lay)
    console.print(f"[bold]Memory index[/bold] {lay.memory_index_path()}")
    console.print(f"  memories:       {report.memory_count}")
    console.print(f"  statuses:       {_fmt_counts(report.counts_by_status)}")
    console.print(f"  scopes:         {_fmt_counts(report.counts_by_scope)}")
    console.print(f"  kinds:          {_fmt_counts(report.counts_by_kind)}")
    console.print(f"  dangling links: {report.dangling_links}")
    console.print(f"  sqlite-vec:     {'available' if report.sqlite_vec else 'not loaded'}")


@memory_app.command("import-authored")
def memory_import_authored(
    directory: Path = typer.Argument(..., help="Directory of markdown memory files"),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Import authored markdown memories into the flat-file memory log."""
    from .memory_store import import_authored

    lay = _layout(root)
    report = import_authored(lay, directory)
    console.print(f"[green]imported {report.imported} authored memories[/green]")
    if report.skipped:
        console.print(f"  skipped: {report.skipped}")
    console.print(f"  source:  {lay.memory_items_path()}")
    console.print(f"  sqlite:  {lay.memory_index_path()}")


@memory_app.command("retrieve")
def memory_retrieve(
    query: str = typer.Option(..., "--query", "-q", help="Search query"),
    cwd: Optional[Path] = typer.Option(None, "--cwd", help="Repo/cwd for repo-scoped recall"),
    limit: int = typer.Option(10, "--limit", "-n", help="Maximum memories to return"),
    include_candidates: bool = typer.Option(
        True,
        "--include-candidates/--accepted-only",
        help="Include candidate memories while the promotion workflow is being built.",
    ),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Retrieve ranked memories from FTS5 keyword recall."""
    from .memory_store import retrieve

    lay = _layout(root)
    rows = retrieve(
        lay,
        query,
        cwd=str(cwd.resolve()) if cwd else None,
        limit=limit,
        include_candidates=include_candidates,
    )
    if not rows:
        console.print("[yellow]No matching memories.[/yellow]")
        raise typer.Exit(0)

    table = Table(title=f"Memory recall: {query!r}")
    table.add_column("#", justify="right")
    table.add_column("score")
    table.add_column("kind")
    table.add_column("scope")
    table.add_column("status")
    table.add_column("memory")
    for row in rows:
        table.add_row(
            str(row.rank),
            f"{row.score:.3f}",
            row.kind,
            row.scope,
            row.status,
            row.text,
        )
    console.print(table)


@memory_app.command("weave")
def memory_weave(
    query: str = typer.Option(..., "--query", "-q", help="Search query"),
    cwd: Optional[Path] = typer.Option(None, "--cwd", help="Repo/cwd for repo-scoped recall"),
    limit: int = typer.Option(6, "--limit", "-n", help="Maximum memories to include"),
    include_candidates: bool = typer.Option(
        True,
        "--include-candidates/--accepted-only",
        help="Include candidate memories while the promotion workflow is being built.",
    ),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Emit a compact prompt-time memory block."""
    from .memory_store import weave

    lay = _layout(root)
    result = weave(
        lay,
        query,
        cwd=str(cwd.resolve()) if cwd else None,
        limit=limit,
        include_candidates=include_candidates,
    )
    block = result.to_markdown()
    if not block:
        console.print("[yellow]No matching memories.[/yellow]")
        raise typer.Exit(0)
    console.print(block)


@memory_app.command("update-utility")
def memory_update_utility(
    memory_id: str = typer.Option(..., "--memory-id", help="Memory id to update"),
    reward: float = typer.Option(..., "--reward", help="Reward in [0, 1]"),
    session_id: Optional[str] = typer.Option(None, "--session-id", help="Session that used the memory"),
    reason: Optional[str] = typer.Option(None, "--reason", help="Optional update reason"),
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
) -> None:
    """Append a utility event and update q_value."""
    from .memory_store import update_utility

    lay = _layout(root)
    try:
        report = update_utility(
            lay,
            memory_id,
            reward,
            session_id=session_id,
            reason=reason,
        )
    except KeyError:
        console.print(f"[red]No memory found with id {memory_id!r}[/red]")
        raise typer.Exit(1) from None
    console.print(
        f"[green]updated {report.memory_id}[/green] "
        f"q={report.old_q_value:.3f} → {report.new_q_value:.3f}"
    )
    console.print(
        f"  hits={report.hits} successes={report.successes} failures={report.failures}"
    )


def _fmt_counts(counts: dict[str, int]) -> str:
    if not counts:
        return "-"
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))


@app.callback()
def callback(
    root: Optional[Path] = typer.Option(None, help="rollout-memory root"),
):
    """retro: local-first coding agent session capture and memory tool."""


if __name__ == "__main__":
    app()
