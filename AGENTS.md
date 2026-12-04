# AGENTS.md

Instructions for AI coding agents working on this project.

## Project overview

`retro` is a local-first CLI tool that captures Codex, Claude Code, and GitHub Copilot (CLI, VS Code agent host, VS Code chat) agent sessions, normalizes them into a common event schema, catalogs them into consolidated projects with ignore rules, evaluates them with signals, mines them into reusable prompt-time memory, and generates a static HTML dashboard. Published on PyPI as `retro-ai`; the installed CLI command is `retro`.

## Architecture

The pipeline is layered and composable — each stage reads from disk and can be re-run independently:

```
raw/ (immutable source copy)
  → normalized/ (NormalizedEvent JSONL, rebuildable with `retro import renormalize`)
    → catalog/ (one record per session: client, project, tags, exclusion)
      → signals/ (definitions + one record per included session)
      → mined/ (memory candidates per method)
      → rendered/ (markdown views of included sessions)
      → dashboard/ (static HTML shell + data shards)
state/ (archive lock + staged sync state, inside the archive)
```

`retro sync` runs the stages `capture → catalog → render → signals → memory → dashboard`,
persisting state after each stage so a late failure never forces earlier work to be redone.

Key packages under `src/retro/`:

| Package | Purpose |
|---------|---------|
| `schema.py` | `NormalizedEvent` dataclass — the canonical event type everything consumes |
| `storage.py` | `Layout` — filesystem path conventions for `rollout-memory/` |
| `utils.py` | Shared helpers: `iter_jsonl`, `event_text`, `event_tool_input`, `event_tool_output`, `iter_messages`, `truncate` |
| `sdk/` | Stable public contracts and lazy registry for installed source adapters |
| `extensions.py` | Built-in provider adapters and managed staged publication |
| `importers/` | Host-specific importers (Claude Code, Codex, VS Code Copilot) that produce normalized events |
| `catalog/` | Session catalog: client/interactive/subagent detection, Git-based project consolidation, `#retro:` markers, `.retroignore`, rules, annotations, exclusion |
| `signals/` | Single-pass `SessionProfile`, registered signals with metadata, incremental store, token/cost accounting, aggregation helpers |
| `mining/` | Methods that extract reusable memory candidates from normalized events |
| `taskgen/` | Task generation `T(D_t)`: `TraceDataset` (D_t), method registry (T), shared helpers in `common/`, built-in methods in `methods/` (see `taskgen/README.md`) |
| `renderer.py` | Markdown transcript renderer |
| `dashboard/` | Static dashboard over `catalog/` + `signals/` (readers, fact table, shard writers, atomic publish, terminal view, assets) |
| `cli.py` | Typer CLI entry point |

## Plugin system

Source adapters register installable provider classes through the
`retro.sources` Python entry-point group. Public contracts live in `retro.sdk`;
providers must not import Retro internals. Add external adapters as independent
packages under `adapters/`, register one canonical path-safe host ID, and cover
the installed entry point plus capture/normalization with fixtures.

Signals and mining methods use decorator-based registration. To add a new one:

- **Signal:** Add a function of a `SessionProfile` in `signals/definitions.py` decorated with `@register("<category>.<name>", title=..., category=..., kind=..., unit=..., method=..., description=...)`. Bump its `version` whenever the algorithm changes; the store recomputes affected sessions automatically.
- **Mining method:** Create `mining/methods/your_method.py` with `@register_method(name, ...)`. Import it in `mining/methods/__init__.py`.
- **Mining filter:** Create `mining/filters/your_filter.py` with `@register_filter(name, ...)`. Import it in `mining/filters/__init__.py`.

## How to build and test

```bash
python3.13 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pip install -e "./adapters/retro-opencode[dev]"

# Run tests
.venv/bin/pytest tests/ -v
.venv/bin/pytest adapters/retro-opencode/tests/ -v

# Lint
.venv/bin/ruff check src/retro/ tests/

# Type check
.venv/bin/mypy src/retro/

# Smoke test CLI
.venv/bin/retro --help
.venv/bin/retro methods
.venv/bin/retro signal list
.venv/bin/retro extensions doctor
```

## Conventions

- **Python ≥ 3.10.** Modules use `from __future__ import annotations`, so prefer `X | None` over `Optional[X]` except in runtime-reflected APIs such as Typer command callbacks.
- **No comments unless the why is non-obvious.** Code should be self-documenting.
- **Tests required.** New signals, importers, and mining methods must have test coverage. Tests live in `tests/` and use pytest. Fixture JSONL files are in `tests/fixtures/`.
- **Shared helpers live in `utils.py`.** Don't duplicate `event_text`, `iter_jsonl`, `truncate`, or `iter_messages` locally.
- **`Host` type is defined once** in `schema.py`. Import it from there.
- **`raw/` is immutable.** Re-imports refuse to overwrite unless `--force` is passed.
- **Unknown events are preserved, not dropped.** Importers emit `event_type="unknown"` with the original payload so nothing is silently lost.
- **Everything is evidence-linked.** Signal readings and mined memories carry `event_id` references back to source events.
- **Excluded sessions stay out of analysis.** Signals, rendering, mining, memory, taskgen, and dashboards consult the catalog (`retro.catalog.load_catalog`) and skip `excluded` records; never re-implement ignore logic locally.
- **Read payloads through accessors.** Normalized payloads keep host-native keys only; use `event_text`, `event_tool_input`, and `event_tool_output` from `utils.py` instead of hard-coded keys.
- **The default archive is per-user, not cwd-local.** Resolve paths through `config.py` / `default_layout()` and keep tests isolated with `RETRO_DATA_DIR`.
- **Archive publication is atomic.** Migration, sync, signal, normalized-event, and dashboard writes must stage and replace rather than expose partial files.
- **Source providers write only to their supplied `Layout`.** The extension runtime stages and atomically publishes provider output.

## Decision-relevant communication

- Optimize specifications and research for the concrete decision or implementation at hand, not breadth.
- State exact contracts, algorithms, thresholds, failure states, and repository gaps when they are knowable.
- Do not pad an answer with generic practices, repository popularity, or paper lists. Include external work only when it changes a design decision, and explain that change.
- Distinguish what the current code supports from what must be implemented. Never present a proposed interface as an existing feature.
- Prefer a small number of strong, current, primary sources over an undirected literature catalog.

## Common tasks

### Adding a new event type to an importer

1. Add the type string to `EventType` in `schema.py`.
2. Handle it in the relevant importer's `_normalize()` method.
3. Add a test case with a fixture JSONL line in `tests/fixtures/`.

### Adding a source adapter

1. Create an installable package under `adapters/`.
2. Implement the contracts exported by `retro.sdk`.
3. Register the provider in the `retro.sources` entry-point group.
4. Preserve unknown records and artifact-relative raw references.
5. Add package-local fixtures and an installed-entry-point CLI test.

### Adding a new signal

1. Derive any new facts once in `signals/profile.py` (`SessionProfile`), not inside the signal.
2. Write the signal in `signals/definitions.py` with `@register(...)` metadata (category, kind, unit, polarity, method, version).
3. Add a test in `tests/test_signals.py`.

### Adding a catalog rule

1. Built-in rules live in `catalog/rules.py`; user rules live in the per-user config (`retro rules add`).
2. Rules only tag sessions; the `exclude_tags` setting decides what is excluded.
3. Add tests in `tests/test_catalog*.py`, including a `retro rules test` dry run.

### Adding a taskgen method

1. Create `taskgen/methods/your_method/method.py` with `@register_taskgen(name, description=..., purpose=..., scorer=...)`.
2. Consume traces only through `TraceDataset`; write only under `out_dir`, in the run layout `retro.taskgen.library` reads (`manifest.json` with `method`, `tasks.jsonl`, `decisions.jsonl`, `tasks/<task_id>/`) so the run shows up under Tasks and its tasks can be added to evals.
3. Import it in `taskgen/methods/__init__.py`; promote helpers to `taskgen/common/` once a second method needs them.
4. Add tests under `tests/test_taskgen_*.py`.

### Adding a new mining method

1. Create `mining/methods/your_method.py`.
2. Use `@register_method(name, description=...)`.
3. Import in `mining/methods/__init__.py`.
4. Add tests in `tests/test_mining.py`.

## What to avoid

- Don't add cloud dependencies. This is a local-first tool.
- Don't mutate files in `raw/` after import.
- Don't publish a source provider that collides with a built-in host ID.
- Don't add `event_text` / `iter_jsonl` / `truncate` helpers locally — use `utils.py`.
- Don't skip tests for new functionality.
- Don't hardcode model pricing — add entries to `src/retro/pricing/litellm-pricing.json` and run `python dashboard/pricing/refresh.py`.

## Specs

Active design and research specs live in `specs/`:

- `memory_storage_backend_spec.md` — SQLite memory index over flat files (partially implemented)
- `self_evolving_memory_generation_spec.md` — self-evolving memory generation lifecycle (partially implemented)
- `learning/trajectory_environment_releases.md` — trajectory-derived environment releases and future RL/validity work
- `learning/experience_learning_algorithm.md` — research design for experience learning from rollouts
- `learning/user_task_distribution_benchmark.md` — research design for user task distribution benchmarking
