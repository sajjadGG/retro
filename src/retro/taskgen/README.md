# taskgen

Turn a dataset of captured rollouts into tasksets that a model can be run
against to produce scores.

```
D_t          a dataset of traces (rollouts)           -> retro.taskgen.TraceDataset
T            a task-generation method                 -> registered in retro.taskgen.api
T(D_t)       a taskset: tasks + a way to score them   -> retro.taskgen.TaskGenResult
score(M, T(D_t))  run model M on the taskset          -> rank models (eval) or train them (train)
```

taskgen reuses Retro for capture, normalization, and cataloging. It owns
everything after that.

## Layout

| Path | Role |
|------|------|
| `dataset.py` | `D_t`: `TraceDataset.from_archive(layout, ...)` selects included catalog sessions with filters (`hosts`, `projects`, `since`/`until`, `interactive_only`, `require_git`, `min_tool_calls`, `predicate`). It supports `filter`, seeded `sample`, and `split_by_time`. `Trace.events` loads normalized events lazily. |
| `api.py` | `T`: `register_taskgen`, `get_method`, `list_methods`, and `generate`. |
| `runner.py` | `run_eval`: solves each eval task from its start commit with a Ghostlab agent (one resumable pipeline), grades the edited copy, and writes `eval-runs/<eval_id>/<label>/`; `list_eval_runs` reads them back. |
| `library.py` | Runs and evals: `list_runs`/`load_run` read `benchmarks/<run_id>`; `TaskRef` addresses a task as `<run_id>/<task_id>`; `create_eval`, `add_tasks`, `remove_tasks`, `update_eval`, `delete_eval` and `export_eval` manage curated evals under `evals/`. |
| `common/` | Helpers shared by all methods. `contracts` holds `SchemaError` and validators. `git_state` captures repository state at session start/end and recovers the commit a trace started from. |
| `methods/oneshot_eval/` | Eval method `one-shot`: one Ghostlab agent call per trace either declines (`NO`) or writes `problem.md`, a runnable `grader.py`, and a start commit. Retro validates the output and publishes `tasks/`, `tasks.jsonl`, `decisions.jsonl`, and the agent runs. |
| `methods/diverse_judged/` | Eval method `diverse-judged`: samples up to `per_project` traces from each of the `projects` largest projects (spread over time, repeated prompts dropped, backfilled to `total`), reuses the one-shot generator with a distinctiveness addendum, runs each grader on a detached worktree of the start commit, and has a reviewer agent score and keep or drop each task. Near-duplicates within a project are dropped; dropped tasks go to `filtered/` and `filtered.jsonl`. |

## Writing a method

```python
# src/retro/taskgen/methods/my_method/method.py
from retro.taskgen.api import TaskGenResult, register_taskgen

@register_taskgen("my-method", description="...", purpose="eval", scorer="exact-match")
def generate_my_method(dataset, /, *, taskset_id, out_dir, **options) -> TaskGenResult:
    tasks = []
    for trace in dataset:
        ...  # trace.record (catalog), trace.events (NormalizedEvent tuple)
    out_dir.mkdir(parents=True, exist_ok=True)
    ...  # write a run under out_dir only, atomically: manifest.json (with "method"),
         # tasks.jsonl, decisions.jsonl and tasks/<task_id>/
    return TaskGenResult("my-method", out_dir, len(tasks), tuple(dataset.keys()))
```

Then import the module in `methods/__init__.py`. To run it:

```python
from retro.storage import default_layout
from retro.taskgen import TraceDataset, generate

d_t = TraceDataset.from_archive(default_layout(), require_git=True, min_tool_calls=5)
result = generate("my-method", d_t, taskset_id="my-method-v1")
```

If `out_dir` is omitted, output goes to the archive at `benchmarks/<taskset_id>`.

## One-shot eval

```python
from pathlib import Path
from retro.storage import default_layout
from retro.taskgen import TraceDataset, generate

d_t = TraceDataset.from_archive(default_layout(), keys=["vscode-copilot/<session-id>"])
generate("one-shot", d_t, taskset_id="oneshot-v1", repo_root=Path("."))
```

The generator runs GitHub Copilot CLI with `mai-code-2-flash` locally by default
(`harness=`, `model=`, `timeout=`, or a custom `agent=ghostlab.Agent(...)`). `repo_root` lets it inspect the repository read-only.
The work runs as a Ghostlab pipeline (`prepare` → `generate`, with `concurrency=` and
`retries=`) checkpointed under `<out_dir>/pipeline`, so re-running the same call resumes.
Output that breaks the task contract is retried with a fresh agent call.
After `retro dashboard build`, review the run under **Tasks** (`#/tasks`) and add tasks to an eval.
The start commit comes from the agent if it names an existing commit; otherwise from the
captured `repo_start.json`, a `git rev-parse HEAD` observed before the first edit, or the
last branch commit before the session started, in that order. Graders follow one contract:
`python grader.py --repo <worktree> [--answer <file>]` prints
`{"score", "passed", "checks"}` as its last stdout line and exits 0 when grading completed.

## Diverse-judged

```bash
retro taskgen generate mix-v1 --method diverse-judged --min-tool-calls 3 \
  -o projects=5 -o per_project=20 -o total=100 --concurrency 4
```

Stages: `prepare` → `generate` → `baseline` → `review`, one Ghostlab pipeline, so a
re-run resumes. A grader that already passes on the untouched start commit is
filtered before review. The reviewer (same harness and model as the generator unless
`reviewer_model=` is set) scores `grounded`, `clear`, `self_contained`, `grader_valid`
and `non_trivial` from 1 to 5, assigns a `kind`, and keeps a task only when every score
is at least 3. Kept tasks whose title and summary overlap a better-scored task from the
same project (token Jaccard ≥ 0.5) are filtered last. Baselines execute generated
grader code locally against a temporary worktree.

## Rules

- Consume traces only through `TraceDataset`. It applies catalog exclusions;
  never re-implement ignore logic.
- Read event payloads through `retro.utils` accessors (`event_text`,
  `event_tool_input`, `event_tool_output`).
- Keep every task evidence-linked to its source `trace.key` and `event_id`s.
- Make output deterministic for a given dataset and seed, and write it under
  `out_dir` only.
- Put a helper in `common/` once a second method needs it. Until then it stays
  inside its method.

## CLI

```
retro taskgen methods                     # list registered T
retro taskgen traces [filters] [--json]   # inspect D_t
retro taskgen generate <run-id> [filters] [-o KEY=VALUE]  # run a method over D_t
retro taskgen runs [<run-id>]             # list runs, or one run's tasks
retro eval create|add|remove|list|show|export|delete   # curate evals from run tasks
retro eval run <eval> --harness H --model M | --agent cfg.yaml   # solve + grade with Ghostlab
retro eval results <eval>                 # compare agent runs task by task
```
