#!/usr/bin/env python3
# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Prove a merged default-branch head against a quality gate its tree already passed.

A pull request proves one tree; merging to the default branch renames that tree
and changes nothing inside it. This module reads the immutable local commit,
lists the completed quality gates the Actions API still remembers, and reports
whether one of them ran the whole gate over byte-identical content. Because the
gate's own definition is part of the tree, a matching tree also proves that the
same gate ran, not a later or an earlier one.

Every uncertainty answers "not proven", which leaves the caller running the gate
again rather than letting a release proceed on an unproven head. Nothing here
writes to GitHub and nothing here fetches a revision the checkout does not have.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
import subprocess  # nosec B404: fixed read-only Git argv, shell is never enabled
import sys
import tempfile
from pathlib import Path

if __package__:
    from .async_process import resolve_executable
else:
    from async_process import resolve_executable

WORKFLOW_FILE = "quality-gate.yml"
# Present only when the gate classified the change as needing real validation, so
# a documentation-only pass can never stand in for a full one.
FULL_SCOPE_JOB = "Release tooling contracts"
GATE_JOB = "CI gate"
PROVING_EVENTS = frozenset({"pull_request", "merge_group"})
LOOKBACK = timedelta(days=7)
MAX_LISTED_RUNS = 100
MAX_TREE_LOOKUPS = 12
API_TIMEOUT = 60
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
REPO_BODY = r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*"
REPO_RE = re.compile(REPO_BODY + r"\Z")
READ_PATH_RE = re.compile(
    r"repos/" + REPO_BODY + r"/(?:git/commits/[0-9a-f]{40}"
    r"|actions/runs/[1-9]\d*/jobs\?per_page=100"
    r"|actions/workflows/quality-gate\.yml/runs\?status=success&per_page=\d{1,3})\Z"
)


def read_git(checkout, operation, revision=""):
    """Read one local object; the three allowed operations are fixed argv arrays."""
    directory = Path(checkout).resolve(strict=True)
    if not directory.is_dir():
        raise ValueError("Expected a repository directory")
    if operation == "shallow":
        arguments = ["git", "rev-parse", "--is-shallow-repository"]
    elif not isinstance(revision, str) or not SHA_RE.fullmatch(revision):
        raise ValueError("Expected one exact object ID")
    elif operation == "tree":
        arguments = ["git", "cat-file", "-p", "--", revision]
    elif operation == "commit-type":
        arguments = ["git", "cat-file", "-t", "--", revision]
    else:
        raise ValueError("Unsupported Git read operation")
    environment = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1")
    result = subprocess.run(  # nosec B603
        arguments,
        cwd=directory,
        check=True,
        capture_output=True,
        timeout=30,
        env=environment,
    )
    return result.stdout


def tree_of_object(checkout, revision):
    """Return the tree identity from a commit object's own header."""
    header = read_git(checkout, "tree", revision).split(b"\n", 1)[0].split()
    if len(header) != 2 or header[0] != b"tree":
        raise ValueError("Expected a commit object")
    tree = header[1].decode("ascii", "strict")
    if not SHA_RE.fullmatch(tree):
        raise ValueError("Expected a tree identity")
    return tree


def gh_json(path):
    """Read one bounded API document through the qualified command line client."""
    if not READ_PATH_RE.fullmatch(path):
        raise ValueError("Unsupported read path")
    result = subprocess.run(  # nosec B603
        [resolve_executable("gh"), "api", "--hostname", "github.com", "--", path],
        check=False,
        capture_output=True,
        timeout=API_TIMEOUT,
        env=dict(os.environ, GH_HOST="github.com"),
    )
    if result.returncode != 0 or len(result.stdout) > MAX_RESPONSE_BYTES:
        raise ValueError("GitHub read failed")
    return json.loads(result.stdout.decode("utf-8", "strict"))


def decision(reason, *, head=None, tree=None, proof=None):
    """Keep the recorded evidence small and free of arbitrary API content."""
    return {
        "schema": 1,
        "proven": reason == "proven",
        "reason": reason,
        "head": head,
        "tree": tree,
        "proof": proof,
    }


def resolve_head(checkout, event_name, event, runner_sha, default_branch):
    """Accept only an ordinary push of the default branch at the runner's revision."""
    if event_name != "push" or not isinstance(event, dict):
        return None, None, "not-main-push"
    if event.get("ref") != "refs/heads/" + default_branch:
        return None, None, "not-main-push"
    if any(event.get(flag) is not False for flag in ("created", "deleted", "forced")):
        return None, None, "non-ordinary-push"
    head = event.get("after")
    if not isinstance(head, str) or not SHA_RE.fullmatch(head) or runner_sha != head:
        return None, None, "mismatched-revision"
    try:
        if read_git(checkout, "shallow").decode("ascii", "strict").strip() != "false":
            return None, None, "incomplete-history"
        if read_git(checkout, "commit-type", head).decode("ascii", "strict").strip() != "commit":
            return None, None, "invalid-revision"
        return head, tree_of_object(checkout, head), None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, None, "unreadable-revision"


def listed_runs(document):
    """Yield the runs of one successful-quality-gate listing."""
    if not isinstance(document, dict):
        return ()
    runs = document.get("workflow_runs")
    if not isinstance(runs, list) or len(runs) > MAX_LISTED_RUNS:
        return ()
    return tuple(run for run in runs if isinstance(run, dict))


def fresh(run, now):
    """A proof is bounded in age so an old success cannot authorise a new release."""
    try:
        created = datetime.fromisoformat(str(run["created_at"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return False
    return now - LOOKBACK <= created <= now + timedelta(minutes=5)


def proving_head(run, *, repo, now):
    """Return the run's head when the run could prove a full gate; otherwise None."""
    head = run.get("head_sha")
    if not isinstance(head, str) or not SHA_RE.fullmatch(head):
        return None
    if run.get("conclusion") != "success" or run.get("event") not in PROVING_EVENTS:
        return None
    if not isinstance(run.get("id"), int) or isinstance(run.get("id"), bool):
        return None
    if (run.get("head_repository") or {}).get("full_name") != repo:
        return None
    return head if fresh(run, now) else None


def full_scope(job_document):
    """Require the job only a fully validated run executes, and its own gate."""
    jobs = job_document.get("jobs") if isinstance(job_document, dict) else None
    if not isinstance(jobs, list):
        return False
    concluded = {
        job.get("name"): job.get("conclusion")
        for job in jobs
        if isinstance(job, dict) and isinstance(job.get("name"), str)
    }
    return concluded.get(FULL_SCOPE_JOB) == "success" and concluded.get(GATE_JOB) == "success"


def gather(repo, tree, now):
    """Walk the newest successful gates and bind each to the tree it validated."""
    listing = gh_json(
        "repos/%s/actions/workflows/%s/runs?status=success&per_page=%d"
        % (repo, WORKFLOW_FILE, MAX_LISTED_RUNS)
    )
    ordered, seen = [], set()
    for run in listed_runs(listing):
        found = proving_head(run, repo=repo, now=now)
        # One head proves its tree once; a re-run of the same head adds nothing.
        if found is not None and found not in seen:
            seen.add(found)
            ordered.append((found, run))
    heads, trees, scope = [], {}, []
    for found, run in ordered[:MAX_TREE_LOOKUPS]:
        commit = gh_json("repos/%s/git/commits/%s" % (repo, found))
        validated = (commit.get("tree") or {}).get("sha") if isinstance(commit, dict) else None
        if not isinstance(validated, str) or not SHA_RE.fullmatch(validated):
            continue
        heads.append(found)
        trees[found] = validated
        if validated == tree and full_scope(
            gh_json("repos/%s/actions/runs/%d/jobs?per_page=100" % (repo, run["id"]))
        ):
            scope.append((run["id"], found, run["created_at"]))
    return heads, trees, scope


def evaluate(head, tree, heads, trees, scope):
    """Decide from evidence already gathered; ambiguity and absence both refuse."""
    matching = [found for found in heads if trees.get(found) == tree]
    if not matching:
        return decision("no-full-gate-at-this-tree", head=head, tree=tree)
    proofs = [proof for proof in scope if proof[1] in matching]
    if not proofs:
        return decision("no-full-gate-at-this-tree", head=head, tree=tree)
    if len(proofs) != 1:
        # Two differently-named heads over one tree are indistinguishable
        # evidence for a release, so this refuses rather than picking one.
        return decision("ambiguous-proof", head=head, tree=tree)
    run_id, proven_head, created = proofs[0]
    return decision(
        "proven",
        head=head,
        tree=tree,
        proof={
            "run_id": run_id,
            "head": proven_head,
            "created_at": created,
            "workflow": WORKFLOW_FILE,
            "job": FULL_SCOPE_JOB,
        },
    )


def prove(repo, head, tree, now=None):
    """Answer for one already-resolved head and tree."""
    try:
        return evaluate(head, tree, *gather(repo, tree, now or datetime.now(timezone.utc)))
    except (OSError, ValueError, subprocess.SubprocessError):
        return decision("api-unavailable", head=head, tree=tree)


PROVEN_JOB = "proven"
PROOF_STEP = "Prove the merged tree against the gate that already passed it"
PROOF_ARTIFACT = "release-proven-head"
CHECKED_JOBS = re.compile(r"dict\.fromkeys\(\('prepare', 'checks', 'build'(?:, 'sign')?\)")
VERDICT_LINE = "failed = {}\n"
# A build that needs the validators (because it carries signing credentials) must
# still run when a starved leg left the called checks aggregate abandoned, or when
# the proof stands the validators down, while a failed validator still blocks it.
# `!cancelled()` keeps GitHub's implicit success() guard from skipping the build
# over a checks dependency that did not conclude success.
STARVED_CHECKS = ("abandoned", "cancelled", "timed_out")
CHECKS_TOLERATED = " || ".join(
    ["needs.checks.result == 'success'"]
    + [f"needs.checks.result == '{result}'" for result in STARVED_CHECKS]
    + ["(needs.checks.result == 'skipped' && needs.prepare.outputs.direct == 'true')"]
)
BUILD_CONDITION = (
    "${{ !cancelled() && needs.prepare.outputs.build == 'true' && ("
    + CHECKS_TOLERATED
    + " || (needs.checks.result == 'skipped' && needs.proven.outputs.proven == 'true')) }}"
)
PROOF_BLOCK = (
    "if results['checks']['result'] == 'skipped':\n"
    "    if os.environ.get('DIRECT') == 'true':\n"
    "        expected['checks'] = 'skipped'\n"
    "    else:\n"
    "        proof = results['proven']\n"
    "        if proof.get('result') != 'success' or proof.get('outputs', {}).get('proven') != 'true':\n"
    "            raise SystemExit('Release blocked: no proof covers this tree')\n"
    "        expected['checks'] = 'skipped'\n"
    "        print('Release gate: ' + str(proof.get('outputs', {}).get('reason')))\n"
)


def proof_job(runners, upload, checkout, token, condition):
    """Answer whether a full gate already passed this exact tree, before any rerun."""
    return {
        "name": "Proven quality gate",
        "needs": "prepare",
        "if": condition,
        "runs-on": runners,
        "timeout-minutes": 5,
        "permissions": {"contents": "read", "actions": "read"},
        "outputs": {
            "proven": "${{ steps.proof.outputs.proven }}",
            "reason": "${{ steps.proof.outputs.reason }}",
        },
        "steps": [
            {
                "uses": checkout,
                "with": {"persist-credentials": False, "fetch-depth": 0},
            },
            {
                "id": "proof",
                "name": PROOF_STEP,
                "env": {"GH_TOKEN": token},
                "run": (
                    'python3 scripts/release_proven_head.py --repo "$GITHUB_REPOSITORY" '
                    '--output proven-head.json'
                ),
            },
            {
                # A refusal is evidence too: it names the reason the gate was rerun.
                "name": "Retain the proof or the reason it was refused",
                "if": "${{ always() }}",
                "uses": upload,
                "with": {
                    "name": PROOF_ARTIFACT + "-${{ github.run_id }}-${{ github.run_attempt }}",
                    "path": "${{ runner.temp }}/proven-head.json",
                    "include-hidden-files": True,
                    "if-no-files-found": "warn",
                    "retention-days": 14,
                },
            },
        ],
    }


def gate_script(job):
    """Return the one step that owns the release verdict, wherever hardening left it."""
    steps = [step for step in job.get("steps", []) if "run" in step]
    scripts = [step["run"] for step in steps if "dict.fromkeys" in step["run"]]
    if len(scripts) != 1:
        raise ValueError("Release gate has no single verdict step")
    return scripts[0]


def apply(workflow, *, runners, upload, checkout, token, due):
    """Run the proof first and keep the full gate as the fallback it falls back to.

    `due` is the caller's own clause for when the validators are owed. It is
    passed in rather than restated here: the proof has to stand the gate down
    exactly where the pipeline would otherwise run it, and a second copy of that
    condition stops matching the moment the pipeline's own clause changes.
    """
    jobs = workflow.get("jobs", {})
    checks = jobs.get("checks")
    gate = jobs.get("gate")
    if not isinstance(checks, dict) or not isinstance(gate, dict) or "prepare" not in jobs:
        raise ValueError("Release pipeline has no prepared quality gate")
    if checks.get("uses") not in (None, "./.github/workflows/quality-gate.yml"):
        raise ValueError("Proven heads require the shared quality gate")
    condition = (
        "${{ !cancelled() && needs.prepare.result == 'success' && " + due + " }}"
    )
    rebuilt = {}
    for name, job in jobs.items():
        rebuilt[name] = job
        if name == "prepare":
            rebuilt[PROVEN_JOB] = proof_job(runners, upload, checkout, token, condition)
    workflow["jobs"] = rebuilt
    checks["needs"] = ["prepare", PROVEN_JOB]
    rewritten = (checks.get("if") or "").replace(
        " && " + due,
        " && " + due + " && needs.proven.result == 'success' "
        "&& needs.proven.outputs.proven != 'true'",
    )
    if rewritten.count("needs.proven.outputs.proven") != 1:
        raise ValueError("Release quality gate condition changed; review the proof")
    checks["if"] = rewritten
    build = jobs.get("build")
    if isinstance(build, dict):
        needs = build.get("needs")
        if isinstance(needs, str):
            needs = [needs]
        if isinstance(needs, list) and "checks" in needs:
            if PROVEN_JOB not in needs:
                needs.append(PROVEN_JOB)
            build["needs"] = needs
            build["if"] = BUILD_CONDITION
    if PROVEN_JOB not in gate["needs"]:
        gate["needs"].append(PROVEN_JOB)
    source = gate_script(gate)
    if len(CHECKED_JOBS.findall(source)) != 1 or source.count(VERDICT_LINE) != 1:
        raise ValueError("Release gate structure changed; review the proof")
    rewritten_gate = CHECKED_JOBS.sub(
        lambda match: match.group(0)[:-1] + ", 'proven')", source
    ).replace(VERDICT_LINE, PROOF_BLOCK + VERDICT_LINE)
    for step in gate["steps"]:
        if step.get("run") == source:
            step["run"] = rewritten_gate
    return workflow


def validate_workflow(workflow):
    """Reject regeneration that drops the proof, widens it, or rewrites the gate."""
    jobs = workflow.get("jobs", {})
    if PROVEN_JOB not in jobs:
        return
    proven, checks, gate = jobs[PROVEN_JOB], jobs.get("checks", {}), jobs.get("gate", {})
    build = jobs.get("build")
    build_needs = build.get("needs") if isinstance(build, dict) else None
    if isinstance(build_needs, str):
        build_needs = [build_needs]
    build_requires_checks = isinstance(build_needs, list) and "checks" in build_needs
    if (
        proven.get("needs") != "prepare"
        or proven.get("uses") is not None
        or "continue-on-error" in proven
        or proven.get("outputs")
        != {"proven": "${{ steps.proof.outputs.proven }}",
            "reason": "${{ steps.proof.outputs.reason }}"}
        or checks.get("needs") != ["prepare", PROVEN_JOB]
        or PROVEN_JOB not in gate.get("needs", [])
        or "proven" not in gate_script(gate)
        or PROOF_BLOCK not in gate_script(gate)
        or (build_requires_checks and (
            PROVEN_JOB not in build_needs or build.get("if") != BUILD_CONDITION))
    ):
        raise ValueError("Release proof differs from reviewed policy")


def current(repo, checkout, default_branch):
    """Read only the bounded runner event and the checkout's own objects."""
    try:
        with Path(os.environ.get("GITHUB_EVENT_PATH", "")).open("rb") as stream:
            raw = stream.read(MAX_RESPONSE_BYTES + 1)
        event = json.loads(raw) if len(raw) <= MAX_RESPONSE_BYTES else None
    except (OSError, ValueError):
        event = None
    head, tree, reason = resolve_head(
        checkout,
        os.environ.get("GITHUB_EVENT_NAME", ""),
        event,
        os.environ.get("GITHUB_SHA", ""),
        default_branch,
    )
    if reason is not None:
        return decision(reason, head=head)
    return prove(repo, head, tree)


def evidence_path(name):
    """Accept a plain evidence file name, never a path that leaves the temp directory."""
    if not name:
        return None
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
        raise SystemExit("Evidence needs a plain file name")
    root = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
    return root / name


def emit(result, output):
    """Write the evidence file and, under Actions, the job outputs."""
    if output is not None:
        output.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")
    if carried := os.environ.get("GITHUB_OUTPUT"):
        with open(carried, "a", encoding="utf-8") as stream:
            stream.write("proven=%s\n" % ("true" if result["proven"] else "false"))
            stream.write("reason=%s\n" % result["reason"])
    print(
        "proven=%s reason=%s tree=%s"
        % ("true" if result["proven"] else "false", result["reason"], result.get("tree"))
    )
    if result["proven"]:
        print(
            "  proof: run %d at %s passed the full gate over the same tree"
            % (result["proof"]["run_id"], result["proof"]["head"])
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--default-branch", default="main")
    parser.add_argument("--directory", default=".")
    parser.add_argument("--output", default="")
    arguments = parser.parse_args(argv)
    if not REPO_RE.fullmatch(arguments.repo):
        raise SystemExit("Expected OWNER/REPO")
    result = current(arguments.repo, arguments.directory, arguments.default_branch)
    emit(result, evidence_path(arguments.output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
