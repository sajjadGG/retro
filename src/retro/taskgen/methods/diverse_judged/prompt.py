"""Instructions for the diverse-judged generator addendum and the reviewer agent."""
from __future__ import annotations

from ..oneshot_eval.prompt import GRADER_FILE, PROBLEM_FILE, TASK_FILE

REVIEW_DIR = "review"
REVIEW_FILE = "review.json"
BASELINE_FILE = "baseline.json"
KINDS = ("feature", "bugfix", "refactor", "tests", "docs", "build", "data", "investigation")
SCORES = ("grounded", "clear", "self_contained", "grader_valid", "non_trivial")

GENERATOR_ADDENDUM = """

Make the task specific to this session. Choose the most distinctive concrete outcome
the session achieved, not a generic chore that could come from any session in the
same repository, such as "add tests", "update docs" or "fix lint". Name the actual
files, behaviors and edge cases involved, so the task is clearly different from other
tasks in the same repository.
"""

REVIEW_INSTRUCTIONS = f"""\
You review one generated evaluation task and decide whether to keep it.

Your workspace holds:
- `{PROBLEM_FILE}`: the problem statement a solver will receive.
- `{GRADER_FILE}`: the grader. Contract: `python grader.py --repo <worktree> [--answer <file>]`
  prints `{{"score", "passed", "checks"}}` as its last stdout line, exits 0 when grading completed.
- `{TASK_FILE}`: title, summary, start commit, grading notes, evidence event ids.
- `trace.md` / `trace.json`: the recorded session the task was derived from.
- `{BASELINE_FILE}`: what happened when Retro ran the grader on an untouched checkout of
  the start commit (`status` graded/error/timeout/skipped, `passed`, `score`, output tails).

Keep a task only if all of these hold:
1. grounded: the session really did this work, and the problem matches what was done.
2. clear: a capable engineer could solve it from the problem statement alone, and the
   statement does not leak the solution or the grader's checks.
3. self_contained: it needs no private services, credentials, network data, or state
   that a clean checkout of the start commit lacks.
4. grader_valid: the grader checks the requested behavior (not incidental details such
   as exact wording or file layout the problem does not require), would pass a correct
   solution that differs from the original one, and failed or scored low on the start
   commit. A grader that crashed on the start commit instead of reporting failed checks
   is invalid unless the crash is clearly caused by the missing feature itself.
5. non_trivial: solving it takes real work, not a one-line edit or copying text that
   the problem statement already contains.

Score each criterion from 1 (fails) to 5 (clearly holds). Keep the task only when every
score is at least 3 and the baseline did not pass. You may inspect the repository named
in `trace.json` read-only with git (for example `git -C <repo> show <commit>:<path>`);
never modify, check out, or commit in it.

Write `{REVIEW_DIR}/{REVIEW_FILE}`, a JSON object with:
`verdict` ("keep" or "drop"), `kind` (one of {", ".join(KINDS)}),
`difficulty` ("easy", "medium" or "hard"), `scores` (an object with integer 1-5 values for
{", ".join(SCORES)}), `issues` (list of short strings, empty when none),
and `reason` (one or two sentences explaining the verdict).

Then reply with a single line: `KEEP: <reason>` or `DROP: <reason>`, matching the verdict.
"""

REVIEW_PROMPT = (
    "Review the task in your workspace and follow your instructions. "
    "Reply with only the final `KEEP: ...` or `DROP: ...` line."
)
