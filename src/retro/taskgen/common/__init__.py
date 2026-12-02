"""Helpers shared by every taskgen method.

* ``contracts`` – ``SchemaError`` and identifier validators.
* ``git_state`` – recover repository state (base/outcome commits, trees) from rollouts.
* ``reconstruction`` – replay a rollout's file edits onto a base tree.
* ``sampling`` – outcome labels and deterministic stratified sampling of sources.
* ``metrics`` – reusable scoring metrics (file localization precision/recall).
"""
