#!/usr/bin/env python3
# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
# Vendored release toolkit; change the toolkit source, then render again.
"""Build release fixtures without rediscovering the single-source rule.

A test that copies committed manifests into a scratch checkout and asks for the
base version reads the declared manifest, which a single-source tree fills with
a placeholder. Fixtures therefore need one of two things, and hand-copying paths
gets both of them wrong sooner or later:

* the committed base, which comes from the authored file when a policy declares
  `version_state` and from the declared manifest otherwise; or
* a checkout whose declared inputs carry a real base, for fixtures that exercise
  the legacy reader or synchronizer, written over proven placeholders so the
  fixture cannot quietly start from a release number.

Both answers are returned as data. The helper reads and validates paths through
the planner's own confinement and never writes: the fixture owns its scratch tree.
"""

from __future__ import annotations

import sys
from pathlib import Path

try:  # scripts on sys.path, the way the workflows run them
    import version_plan
    import version_state
except ModuleNotFoundError:  # imported as a package member, scripts not on the path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import version_plan
    import version_state

COUNTERS = version_state.COUNTERS


def committed_base(root, policy):
    """Return the base a tree commits, from the authored file when there is one."""
    return version_state.base_version(Path(root), policy)


def input_paths(policy):
    """Return the authored file and every declared input a fixture must copy."""
    files = version_plan.validate_policy(policy)["files"]
    authored = version_state.state_file(policy)
    declared = {str(item["path"]) for item in files}
    return ([authored] if authored else []) + sorted(declared - {authored})


def input_bytes(source, policy):
    """Return the authored file and every declared input as bytes, keyed by path."""
    source = Path(source)
    return {
        name: version_plan._path(source, name).read_bytes()
        for name in input_paths(policy)
    }


def materialized_inputs(root, policy, base):
    """Return declared inputs carrying a real committed base where a placeholder sits.

    A counter keeps its placeholder: only a frozen plan allocates a build number.
    Only inputs that change are returned. The rewrite is the one the state layer
    performs for a build with no plan, so a fixture and a repository's own build
    stamp cannot disagree about what a materialised tree looks like.
    """
    return version_state.materialized_inputs(root, policy, base)
