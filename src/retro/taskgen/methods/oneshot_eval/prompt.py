"""The instructions the one-shot generator agent receives."""
from __future__ import annotations

OUTPUT_DIR = "task"
PROBLEM_FILE = "problem.md"
GRADER_FILE = "grader.py"
TASK_FILE = "task.json"
OUTPUT_FILES = (PROBLEM_FILE, GRADER_FILE, TASK_FILE)

INSTRUCTIONS = f"""\
You turn one recorded coding-agent session into one evaluation task, or decline.

Your workspace holds:
- `trace.md`: the session transcript. Every event starts with `### [<event_id>] ...`.
- `trace.json`: session metadata, the repository location (if available), and the
  default start commit with how it was determined.

Decide whether the session contains a concrete, self-contained piece of work that a
model could be asked to redo from the start commit and that can be graded objectively
from the resulting repository. Decline when it does not: pure chat or research,
questions answered without changing code, work that depends on private services or
credentials, tasks whose outcome cannot be checked, or sessions that never finished
the work.

If you decline, write nothing and reply with a single line: `NO: <one-sentence reason>`.

If you accept, write exactly these files under `{OUTPUT_DIR}/` and then reply with a
single line: `YES: <task title>`.

1. `{OUTPUT_DIR}/{PROBLEM_FILE}`: the problem statement given to the solver. Describe the
   goal and acceptance criteria concretely, the way a user would ask for it. Do not
   reveal the solution, the transcript, or how the grader checks it. The solver starts
   from a clean checkout of the start commit.
2. `{OUTPUT_DIR}/{GRADER_FILE}`: a runnable Python 3.10+ script that grades a solver's
   attempt. Contract:
   - Invocation: `python grader.py --repo <path> [--answer <path>]`. `--repo` is the
     solver's working tree after it finished; `--answer` is an optional file holding
     the solver's final message.
   - It prints exactly one JSON object as the last line of stdout:
     `{{"score": <float 0..1>, "passed": <bool>, "checks": [{{"name": str, "passed": bool,
     "detail": str}}]}}`.
   - Exit code 0 when grading completed (pass or fail), non-zero only when the grader
     itself could not run.
   - Prefer deterministic checks: run tests or commands, inspect files, import modules.
     Use only the standard library, plus `ghostlab` when a judgement genuinely needs a
     model: define the judge inline with `ghostlab.Agent(harness=..., model=...,
     instructions=..., workspace=<repo>, sandbox="local")`, call `.run(prompt)`, and
     parse `.json()`. Keep every prompt the grader uses inside this file.
   - It must fail on the unmodified start commit and pass on a correct solution.
3. `{OUTPUT_DIR}/{TASK_FILE}`: a JSON object with
   `title` (str), `summary` (str, one paragraph for reviewers), `start_commit` (a full
   40-character SHA, or null to use the default start commit), `evidence_event_ids`
   (event ids from `trace.md` that show the work and its outcome), `grading` (str, how
   the grader decides), and `uses_model_judge` (bool).

When `trace.json` names a repository, you may inspect it read-only with git, for
example `git -C <repo> show <commit>:<path>` or `git -C <repo> log`. Never modify,
check out, or commit in that repository. Verify the grader compiles with
`python3 -m py_compile {OUTPUT_DIR}/{GRADER_FILE}` before replying.
"""

PROMPT = (
    "Read trace.md and trace.json in your workspace and follow your instructions. "
    "Reply with only the final `YES: ...` or `NO: ...` line."
)
