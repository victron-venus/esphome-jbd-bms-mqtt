#!/usr/bin/env python3
# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Explicit beta validation policy and fail-closed release gate contracts."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
from typing import Any

WORKFLOW = "release-quality-gate.yml"
CHANNELS = {"nightly", "beta", "rc", "stable"}


def channel_workflows(policy: dict[str, Any]) -> list[str] | None:
    """Only hosted, versioned releases may opt beta into different validators."""
    if "channel_validation_workflows" not in policy:
        return None
    config = policy["channel_validation_workflows"]
    if (
        not isinstance(config, dict)
        or set(config) != {"beta"}
        or policy.get("mode", "release") != "release"
        or policy.get("ci_execution", "github") != "github"
        or policy.get("single_entry_ci") is not True
        or not isinstance(policy.get("versioning"), dict)
    ):
        raise ValueError(
            "channel_validation_workflows requires versioned single-entry releases and only beta"
        )
    names = config["beta"]
    if (
        not isinstance(names, list)
        or not names
        or any(
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]+\.ya?ml", name)
            or name
            in {
                WORKFLOW,
                "quality-gate.yml",
                "release-pipeline.yml",
                "release-build.yml",
            }
            for name in names
        )
        or len(set(names)) != len(names)
    ):
        raise ValueError(
            "Beta validation requires unique, nonempty local validator filenames"
        )
    return names


def profile(policy: dict[str, Any], channel: str) -> dict[str, Any] | None:
    """Describe the selected checks without changing legacy manifest contracts."""
    beta = channel_workflows(policy)
    if beta is None:
        return None
    if channel not in CHANNELS:
        raise ValueError("Unknown release validation channel")
    selected = list(policy["validation_workflows"])
    if channel == "beta":
        selected += list(beta)
    return {"schema": 1, "channel": channel, "workflows": selected}


def expected_results(policy: dict[str, Any], channel: str) -> dict[str, str]:
    """Require every selected job and exactly the declared unselected skips."""
    beta = channel_workflows(policy)
    if beta is None or channel not in CHANNELS:
        raise ValueError(
            "Release validation needs an explicit policy and known channel"
        )
    results = dict.fromkeys(
        ("scope", "attribution", "agent-config", "workflow-contracts", "release-contracts"),
        "success",
    )
    # A channel profile adds its own validators; the tree's default checks are
    # owed on every channel, so a release cannot prove less than the mainline.
    for index, _ in enumerate(policy["validation_workflows"]):
        results[f"check-{index}"] = "success"
    for index, _ in enumerate(beta):
        results[f"beta-check-{index}"] = "success" if channel == "beta" else "skipped"
    for report in policy.get("coverage", {}).get("reports", []):
        results["coverage-" + report["name"]] = "success"
    return results


def bypassed_legs(policy: dict[str, Any], channel: str = "stable") -> tuple[str, ...]:
    """Name the validation legs a direct stable skips, as the checks call records them."""
    if channel != "stable":
        raise ValueError("Direct stable bypasses validation only for stable")
    names = ["scope", "attribution", "agent-config"]
    for index, _ in enumerate(policy.get("validation_workflows", [])):
        names.append(f"check-{index}")
    if policy.get("runner_ladder") is not None:
        names.append("suite")
    if policy.get("single_entry_ci"):
        names.append("workflow-contracts")
    if policy.get("mode", "release") == "release":
        names.append("release-contracts")
    for report in policy.get("coverage", {}).get("reports", []):
        names.append("coverage-" + report["name"])
    return tuple("checks/" + name for name in names)


def evidence():
    """The reader of this run's jobs, imported only where a gate reads them.

    Every module that asks a policy question imports this one - the release engine,
    the workflow contracts, the runner selection - and none of them judges a run, so
    the reader arrives with the gate action rather than with the module.
    """
    if __package__:
        from . import unevaluated_legs
    else:
        import unevaluated_legs
    return unevaluated_legs


def check_results(
    policy: dict[str, Any],
    channel: str,
    results: dict[str, Any],
    jobs: list[dict[str, Any]] | None = None,
) -> tuple[str, ...]:
    """Missing, canceled, failed and unexpected skipped checks all fail closed.

    One shape does not, on every channel: a job no runner was ever placed on settled
    `cancelled` (or `timed_out`, or `abandoned` in the `needs` context) with
    `runner_name: ""` and no step, so it evaluated nothing and refuses a release for
    a runner that never arrived. The judgement is per job, because a validator is a
    container of them: one that ran and failed still fails the validator, and one of
    forty that starved is named while the other thirty-nine pass. `jobs` is this
    run's job list, and those jobs are returned as the unevaluated legs the release
    record has to name. Everything else still fails everywhere: a job that took a
    step before it settled, a `failure`, a skip nobody declared, and an evidence
    that cannot be read - with `jobs` absent, a cancellation is unreadable and
    refuses.
    """
    expected = expected_results(policy, channel)
    if set(results) != set(expected):
        raise ValueError("Release validation job inventory differs")
    if results["scope"].get("outputs", {}).get("run") != "true":
        raise ValueError("Release validation scope must run real checks")
    failed: dict[str, Any] = {}
    unevaluated: list[str] = []
    for name, result in results.items():
        outcome = result.get("result")
        if outcome == expected[name]:
            continue
        if (
            str(outcome or "") in evidence().NEVER_EVALUATED
            and expected[name] == "success"
        ):
            reader = evidence()
            starved, why = reader.verdict(reader.matched(jobs, name), name)
            if starved:
                unevaluated.extend(name + ":" + label for label in starved)
                continue
            failed[name] = {"actual": outcome, "expected": expected[name], "evidence": why}
            continue
        failed[name] = outcome
    if failed:
        raise ValueError(f"Release validation did not pass: {failed}")
    return tuple(unevaluated)


def check_event(channel: str) -> None:
    """The release caller supplies prepare's frozen channel, never a PR shortcut."""
    event = os.environ.get("GITHUB_EVENT_NAME")
    expected = {"push": "beta", "schedule": "nightly"}.get(event)
    if event == "workflow_dispatch":
        expected = (
            json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
            .get("inputs", {})
            .get("channel")
        )
    if channel not in CHANNELS or expected != channel:
        raise ValueError("Validation channel differs from the release event")


def check_run_jobs(jobs: list[dict[str, Any]], channel: str, sha: str) -> None:
    """Bind opt-in publication to both its CI gate and selected channel marker."""
    markers = [
        job
        for job in jobs
        if str(job.get("name", "")).startswith("checks / Validation profile (")
    ]
    if len(markers) != 1:
        raise ValueError("Release validation must have exactly one channel profile")
    for name in ("checks / CI gate", f"checks / Validation profile ({channel})"):
        matches = [job for job in jobs if job.get("name") == name]
        if (
            len(matches) != 1
            or matches[0].get("head_sha") != sha
            or matches[0].get("status") != "completed"
            or matches[0].get("conclusion") != "success"
        ):
            raise ValueError(
                "Release validation profile and CI gate must succeed at the source SHA"
            )


def publish(unevaluated: tuple[str, ...]) -> None:
    """Name and count the legs the release did not evaluate, where its record reads."""
    line = evidence().declared_line(
        os.environ.get("GITHUB_REPOSITORY") or "", unevaluated)
    for name in unevaluated:
        print("unevaluated leg: " + name + " settled with no runner assigned and no step run")
    print(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as handle:  # noqa: PTH123
                handle.write("\n" + line + "\n")
        except OSError:
            pass
    # A fully green release declares nothing: an empty value is the absence of
    # unevaluated legs, while the count text belongs on the summary and on a
    # non-empty tuple only.
    declared = line if unevaluated else ""
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        # The release record reads this declaration, so a failed write must fail
        # the gate rather than publish an empty value that reads as "all checked".
        with open(output, "a", encoding="utf-8") as handle:  # noqa: PTH123
            handle.write("unevaluated=" + declared + "\n")
    environment = os.environ.get("GITHUB_ENV")
    if environment:
        with open(environment, "a", encoding="utf-8") as handle:  # noqa: PTH123
            handle.write("UNELEVALUATED_LEGS=" + declared + "\n")


def main() -> None:
    """Run the generated workflow's policy/event and aggregate checks."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("select", "gate"))
    parser.add_argument("--channel", required=True)
    args = parser.parse_args()
    policy = json.loads(Path(".release-policy.json").read_text())
    profile(policy, args.channel)
    check_event(args.channel)
    if args.action == "gate":
        observed = check_results(
            policy, args.channel, json.loads(os.environ["RESULTS"]),
            evidence().for_this_run()[0])
        publish(observed)
    print(f"Release validation profile: {args.channel}")


if __name__ == "__main__":
    main()
