"""Built-in taskgen methods. Importing this package registers them."""
from __future__ import annotations

from .oneshot_eval import method as _oneshot_eval_method  # noqa: F401
from .task_scorer import method as _task_scorer_method  # noqa: F401
from .time_consistent import method as _time_consistent_method  # noqa: F401
