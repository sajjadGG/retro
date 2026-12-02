# retro Project Wiki

![retro logo](assets/retro_logo.png)

`retro` captures Codex, Claude Code and VS Code Copilot Chat agent sessions, normalizes them into durable local artifacts, scores them with signals, mines reusable memory, turns trajectories into frozen benchmark tasks and experiments, and builds a static dashboard.

This site is the onboarding hub for users and contributors.

## Start Here

- [Onboarding](onboarding.md): install, import your first sessions, run signals, mine memory, and build the dashboard.
- [Guides](guides.md): common workflows for capture, mining, retrieval, and troubleshooting.
- [CLI reference](cli.md): command groups and examples.
- [Architecture](architecture.md): pipeline layers and source-of-truth rules.
- [Memory backend](memory-backend.md): SQLite index, FTS retrieval, wiki-links, utility updates, and weave.
- [Dashboard](dashboard.md): static HTML dashboard and cost modes.
- [Contributing](contributing.md): development setup, tests, lint, and plugin patterns.
- [Roadmap](roadmap.md): implemented work and remaining phases.

## Current Shape

```text
raw/ -> normalized/ -> signals/ -> mined/ -> memories/ -> dashboard/
```

Each stage reads from disk and can be re-run independently. Flat files remain canonical; SQLite and dashboard data are derived rebuildable artifacts.

## Dashboard Preview

![Retro dashboard overview](assets/dashboard-overview.png)

![Retro dashboard session drill-down](assets/dashboard-session.png)

![Retro dashboard tasks](assets/dashboard-tasks.png)

![Retro dashboard experiments](assets/dashboard-experiments.png)

![Retro dashboard data quality](assets/dashboard-quality.png)

## Source Documents

Active design and research specs remain in the repository:

- [`memory_storage_backend_spec.md`](https://github.com/sajjadGG/retro/blob/main/specs/memory_storage_backend_spec.md)
- [`self_evolving_memory_generation_spec.md`](https://github.com/sajjadGG/retro/blob/main/specs/self_evolving_memory_generation_spec.md)
- [`learning/trajectory_environment_releases.md`](https://github.com/sajjadGG/retro/blob/main/specs/learning/trajectory_environment_releases.md)
- [`learning/experience_learning_algorithm.md`](https://github.com/sajjadGG/retro/blob/main/specs/learning/experience_learning_algorithm.md)
- [`learning/user_task_distribution_benchmark.md`](https://github.com/sajjadGG/retro/blob/main/specs/learning/user_task_distribution_benchmark.md)
