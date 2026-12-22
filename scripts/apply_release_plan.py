#!/usr/bin/env python3
# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
# Vendored release toolkit; change the toolkit source, then render again.
"""Apply one frozen release plan: stamp a single-source tree, sync a legacy one.

A repository that declares `version_state` keeps placeholders in every declared
version input, so the legacy `sync` reads the committed fields as a disagreement
with the plan. The state layer stamps the planned identity over them instead.
Both shapes get one command here, so a rendered workflow needs no policy branch.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

try:  # scripts on sys.path, the way the workflows run them
    import version_plan
    import version_state
except ModuleNotFoundError:  # imported as a package member, scripts not on the path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import version_plan
    import version_state

EVIDENCE = ".release-inputs.json"


def apply_plan(root, policy, plan_path, output=EVIDENCE):
    """Write the frozen plan over the tree this policy declares."""
    root = Path(root).resolve(strict=True)
    if version_state.state_file(policy) is not None:
        return version_state.stamp(root, policy, plan_path)
    plan = json.loads(
        version_plan._rooted_bytes(root, Path(plan_path), "plan", version_plan.MAX_METADATA)
    )
    version_plan.validate_plan(plan, policy)
    version_plan.verify_checkout(root, policy, plan)
    evidence = version_plan.sync_versions(root, policy, plan)
    version_plan._write_input_evidence(root, Path(output), policy, plan, evidence)
    return {"version": plan["version"], "inputs": [item["path"] for item in evidence]}


def main(argv=None):
    """Run one frozen-plan application."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--policy", type=Path, default=Path(".release-policy.json"))
    parser.add_argument("--plan", type=Path, default=Path(".release-plan.json"))
    parser.add_argument("--output", type=Path, default=Path(EVIDENCE))
    options = parser.parse_args(argv)
    try:
        root = options.root.resolve(strict=True)
        policy = json.loads(
            version_plan._rooted_bytes(root, options.policy, "policy",
                                       version_plan.MAX_METADATA)
        )
        result = apply_plan(root, policy, options.plan, options.output)
        print(json.dumps(result, indent=2))
        return 0
    except (
        version_state.VersionStateError,
        version_plan.VersionError,
        OSError,
        json.JSONDecodeError,
        KeyError,
    ) as error:
        print(f"apply-release-plan: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
