# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""The jobs of one run attempt, so a leg nobody ran is told apart from a red.

A validator that no runner was ever placed on settles `cancelled` - and the `needs`
context, which is all an aggregate job otherwise reads, reports it as `cancelled` or
`abandoned` with no further detail. Those two words are the same word a job that ran
some steps and was then cancelled also reports, and the difference decides whether a
tree is being held back for a defect or for a runner that never arrived.

This module is that difference, once: the reader, the name matching and the judgement.
The promoted aggregate in `quality-gate.yml` cannot import anything - its job has no
checkout - so its rendered step carries its own copy of the same rule, and both are
exercised by their own contracts.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

# The words an aggregate reports for a job that settled without finishing. `abandoned`
# is what the `needs` context says when a job was cancelled before it started.
NEVER_EVALUATED = frozenset({"cancelled", "abandoned", "timed_out"})
TIMEOUT = 30


def read(repository: str, run_id: str, attempt: str, token: str,
         base: str = "") -> tuple[list | None, str]:
    """Every job this run attempt recorded, or None and the reason it could not be read.

    A read that fails returns None and never an empty list: a list nobody read is not
    evidence that no runner was assigned.
    """
    api = (base or os.environ.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
    path = (api + "/repos/" + repository + "/actions/runs/" + str(run_id) +
            "/attempts/" + str(attempt or "1") + "/jobs?per_page=100")
    request = urllib.request.Request(path, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "venus-os-ci-toolkit-unevaluated-legs",
    })
    try:
        # The URL is this run's own API, composed from the runner's environment.
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # nosec B310
            return json.load(response).get("jobs") or [], ""
    except (urllib.error.HTTPError, OSError, ValueError) as error:
        return None, str(error)


def for_this_run(environ=None) -> tuple[list | None, str]:
    """The jobs of the run this process is part of, read from the runner's environment."""
    values = os.environ if environ is None else environ
    repository = values.get("GITHUB_REPOSITORY") or ""
    token = values.get("GH_TOKEN") or values.get("GITHUB_TOKEN") or ""
    if not repository or not token:
        return None, "no repository or token is exported, so the run's jobs cannot be read"
    return read(repository, values.get("GITHUB_RUN_ID") or "", values.get("GITHUB_RUN_ATTEMPT") or "1",
                token, values.get("GITHUB_API_URL") or "")


def matched(jobs, key: str) -> list:
    """This run's jobs under one `needs` key, by the job's own name segments.

    A called workflow's job is named after the caller's key, so `check-2` is a segment
    of `check-2 / Secret recovery (macos-26, 3.12)` and of the deeper
    `checks / check-2 / ...` a caller one level up records. Matching the segment and
    not the string keeps `check-2` from matching `check-20`.
    """
    return [job for job in jobs or []
            if key in [part.strip() for part in str(job.get("name") or "").split(" / ")]]


def title(job: dict, key: str) -> str:
    """The job's own name below its caller, so a matrix worker is named as it is."""
    segments = [part.strip() for part in str(job.get("name") or "").split(" / ")]
    return (segments[-1] if segments[-1] else key) if segments else key


def verdict(jobs_for_key: list, key: str = "") -> tuple[list[str] | None, str]:
    """The jobs behind one validator that never got a runner, or why none was read.

    Each job is judged on its own, because a validator is a container of them: a job
    that took a step ran, and one that ran and did not succeed fails the validator; a
    job with no runner and no step evaluated nothing and is named. A validator where
    all forty jobs starved and one where two of forty did are the same absence told
    with a different count, and neither is a verdict on the tree.
    """
    if not jobs_for_key:
        return None, "no job of this run carries this name, so what ran cannot be told"
    starved: list[str] = []
    for job in jobs_for_key:
        if str(job.get("status") or "") != "completed":
            return None, ("it has not settled: the job is " +
                          str(job.get("status") or "unknown"))
        runner = str(job.get("runner_name") or "").strip()
        steps = job.get("steps") or []
        if not steps:
            if runner:
                return None, ("runner " + runner + " was assigned and no step is recorded, so "
                              "whether anything was evaluated cannot be told")
            starved.append(title(job, key))
            continue
        if str(job.get("conclusion") or "") not in ("success", "skipped"):
            return None, ("it settled " + str(job.get("conclusion") or "unknown") +
                          " after " + str(len(steps)) + " step(s) on " +
                          (runner or "no runner") + " as " + title(job, key))
    if not starved:
        return None, ("every job behind it settled without a failure, so what it did "
                      "not evaluate cannot be told")
    return starved, ""


def declared_line(repository: str, names) -> str:
    """`unevaluated: N (repo#job, …)` - a count and its names, never a sentence."""
    entries = [repository + "#" + str(name) for name in names]
    return "unevaluated: " + str(len(entries)) + (
        " (" + ", ".join(entries) + ")" if entries else "")


def bypassed_line(repository: str, names) -> str:
    """`bypassed: N (repo#leg, …)` - the validation legs a direct stable skipped."""
    entries = [repository + "#" + str(name) for name in names]
    return "bypassed: " + str(len(entries)) + (
        " (" + ", ".join(entries) + ")" if entries else "")
