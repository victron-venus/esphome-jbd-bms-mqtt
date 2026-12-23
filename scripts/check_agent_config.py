#!/usr/bin/env python3
# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Refuse a repository that tracks an agent instruction file, wherever it came from.

The commit hook refuses the staging of a new one, but a hook is per clone and
optional: a contributor who never ran `scripts/install-hooks.sh`, and an agent that
commits through the API, both reach the default branch with the hook out of the
path. So this check judges the tree the change results in, not the lines it moves:
a file that is already tracked and untouched by a pull request is still a file the
repository publishes, and a check that reads only the diff would call that clean.

The names are data, rendered beside this script from one list the hook and the
render's own `.gitignore` block read too, so the surfaces cannot disagree. It is a
rule about paths and never about text: a document about these names, a changelog
entry, a test fixture listing them and the list itself all pass.

Two facts keep the rule from reddening a tree that is being repaired rather than
damaged. A name that was already tracked at the base of the change is a warning
until `GRACE_UNTIL` and a refusal after it, which is the window the six trees whose
histories are being rewritten need; a name the change introduces is refused
immediately, grace or not. Beyond that, a tree declares a copy it means to keep in
`.github/agent-config-exceptions.txt`: one path or one directory prefix per line, and
the reason the tree cannot act about it. The exemption is a property of the path,
never a date, because a date that expires into a red is deferred breakage - an
upstream fork's untouched file would turn the check red for a repository that could
never have passed it, and the only escapes from that are a weakened check or a
divergence from upstream. The reason may not be a date or a ticket number: that is
a snooze, not an exception. An exception naming a file the tree no longer tracks is
refused, because state a check exempts has to be cleared by the tree that made it.

This module reads the event file and the repository it is given. It never contacts
GitHub and never writes to the repository.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess  # nosec B404
import sys
from pathlib import Path

# The names this estate refuses, beside this script, so the commit hook and the
# render's `.gitignore` block and this check read one list rather than three copies
# of it. A tree without the list refuses to judge rather than passing everything.
LIST_NAME = "agent-config-paths.txt"
# Where a tree says which copy it means to keep, and why it cannot act about it.
# Tree-owned: no render can know which of them carries a vendored or upstream file,
# and a hidden default would make the exception invisible. It lives in that
# repository and applies there alone, so an exception can only ever excuse a path in
# the tree that declared it.
EXCEPTIONS_PATH = ".github/agent-config-exceptions.txt"
# The last day a pre-existing agent instruction file is a warning rather than a
# refusal. The six trees whose histories carry one are being rewritten now, and a
# pin render landing before that rewrite would otherwise redden a tree nobody
# damaged. A change that introduces one is refused from the first run, so the date
# bounds an inherited defect and never licenses a new one. Moving it forward is a
# reviewed change to this list, deliberately, not an edit in a hundred trees.
GRACE_UNTIL = datetime.date(2027, 1, 15)
REVISION = re.compile(r"[0-9a-f]{40}\Z")
# A reason that is a date, a number or a ticket key records when somebody last looked
# rather than why the tree cannot act, which is the one thing an exception is for.
NOT_A_REASON = (
    re.compile(r"\d{4}-\d{2}-\d{2}\Z"),
    re.compile(r"(?i)until=\S+\Z"),
    re.compile(r"#?\d+\Z"),
    re.compile(r"[A-Z][A-Z0-9]+-\d+\Z"),
)
NOTHING_TRACKED = "0" * 40


def names(path):
    """Return the refused names, lower-cased, as whole paths and bare file names.

    A line with a separator is a path and has to match the whole repository-relative
    path; a line without one is a file name and matches at any depth, because an
    agent finds an instruction file in every directory it descends into. Comparison
    is case-insensitive: a filesystem that ignores case treats `Agents.md` as
    `AGENTS.md`, so a case-sensitive list would be a rule the machine does not have.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise ValueError(f"cannot read the refused names at {path}: {error}") from error
    entries = []
    for line in text.splitlines():
        entry = line.split("#", 1)[0].strip().lower()
        if entry:
            entries.append(entry)
    if not entries:
        raise ValueError(f"{path} lists no name, so nothing could be judged")
    return entries


def refused(relative, entries):
    """Whether one repository-relative path is a name this list refuses."""
    candidate = relative.lower()
    basename = candidate.rsplit("/", 1)[-1]
    for entry in entries:
        if ("/" in entry and candidate == entry) or (
            "/" not in entry and basename == entry
        ):
            return True
    return False


def git(repo, arguments, timeout=120):
    """Run one read-only git command in the repository and return its bytes."""
    directory = Path(repo).resolve(strict=True)
    executable = shutil.which("git")
    if executable is None:
        raise ValueError("Git is required to read this tree")
    completed = subprocess.run(  # nosec B603
        [str(Path(executable).resolve()), "-C", str(directory), *arguments],
        check=False,
        capture_output=True,
        timeout=timeout,
        env=dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1"),
    )
    if completed.returncode != 0:
        raise ValueError(
            "git "
            + " ".join(arguments)
            + ": "
            + completed.stderr.decode("utf-8", "replace").strip()
        )
    return completed.stdout


def head_revision(repo):
    """The commit whose tree this check judges, so a refusal can name it."""
    revision = (
        git(repo, ["rev-parse", "--verify", "HEAD"]).decode("ascii", "replace").strip()
    )
    if not REVISION.match(revision):
        raise ValueError("HEAD is not a commit this check can name")
    return revision


def tracked(repo, revision):
    """Every path the tree at one commit tracks, at any depth."""
    found = set()
    for record in git(repo, ["ls-tree", "-r", "-z", "--name-only", revision]).split(
        b"\x00"
    ):
        relative = record.decode("utf-8", "replace").strip()
        if relative:
            found.add(relative)
    return found


def base_revision(event_name, event):
    """The tree the change started from, as the event states it.

    `before` on a push is the commit the branch pointed at, and the base of a pull
    request or a merge group is the tree the change would replace. A dispatch names
    no base, so the caller falls back to the parent of HEAD rather than treating the
    whole tree as newly added.
    """
    if event_name == "pull_request":
        return ((event.get("pull_request") or {}).get("base") or {}).get("sha")
    if event_name == "merge_group":
        return (event.get("merge_group") or {}).get("base_sha")
    if event_name == "push":
        return event.get("before")
    return None


def base_tree(repo, event_name, event):
    """Return (revision, paths) for the tree the change started from, or (None, None).

    An unreadable base is reported rather than guessed at: the caller then treats
    every match as introduced by this change, which is strict, and says so.
    """
    revision = base_revision(event_name, event)
    if revision is None:
        revision = (
            git(repo, ["rev-parse", "--verify", "HEAD^"])
            .decode("ascii", "replace")
            .strip()
        )
    if not REVISION.match(str(revision)) or revision == NOTHING_TRACKED:
        return None, None
    try:
        return revision, tracked(repo, revision)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, None


def exceptions(path):
    """Read a tree's declared exceptions, one path or directory prefix per line.

    Each line is `path<TAB>reason`. An exception without a reason is
    indistinguishable from a hole, and a reason that is a date or a ticket number
    records when somebody last looked rather than why this tree cannot act - so
    both are refused here, at the declaration, rather than tolerated silently. A
    path ending in `/` covers the directory it names and everything under it; any
    other line names exactly one file. Nothing may cover the whole tree: an
    exemption that reaches every path is a repository-wide allow, which is the hole
    this file exists to keep out of. A malformed line is an error rather than a
    skip, because a declaration that cannot be read must not quietly become either
    an exemption or a refusal.
    """
    if not path.is_file():
        return {}
    declared = {}
    for number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = line.split("\t") if "\t" in line else line.split(None, 1)
        relative = fields[0].strip()
        reason = fields[1].strip() if len(fields) > 1 else ""
        if not reason or any(pattern.match(reason) for pattern in NOT_A_REASON):
            raise ValueError(
                f"{path.name} line {number} is not `path<TAB>reason`: a reason says "
                f"why this tree cannot act, not when it will: {line.strip()}"
            )
        if relative in {"", ".", "./", "/", "*", "**"} or (
            relative.endswith("/") and not relative.strip("/")
        ):
            raise ValueError(
                f"{path.name} line {number} would exempt the whole tree: {line.strip()}"
            )
        declared[relative] = {"reason": reason, "line": number}
    return declared


def covers(declaration, relative):
    """Whether one declaration covers one path: the file itself, or the directory."""
    return declaration == relative or (
        declaration.endswith("/") and relative.startswith(declaration)
    )


def declared_for(relative, declared):
    """The exception covering one path, whether it names the file or its directory."""
    entry = declared.get(relative)
    if entry is not None:
        return entry
    for declaration, entry in declared.items():
        if covers(declaration, relative):
            return entry
    return None


def inherited_verdict(relative, today):
    """Judge one name the tree tracked before this change."""
    if today > GRACE_UNTIL:
        return "violation", {
            "rule": "inherited",
            "path": relative,
            "detail": (
                "it was tracked before this change, and the grace ended on "
                + GRACE_UNTIL.isoformat()
            ),
        }
    return "warning", (
        relative,
        f"tracked before this change; refused after {GRACE_UNTIL.isoformat()}",
    )


def verdict(relative, declared, in_base, today):
    """Classify one tracked name: an exception, an inherited name, or an addition.

    Neither a declaration nor the base of the change can excuse a name this change
    introduced, so an addition is the fall-through rather than a case: whatever the
    other two answer, the tree is what it is.
    """
    entry = declared_for(relative, declared)
    if entry is not None:
        return "excepted", (relative, entry)
    if in_base is not None and relative in in_base:
        return inherited_verdict(relative, today)
    return "violation", {
        "rule": "added",
        "path": relative,
        "detail": "this change tracks it"
        if in_base is not None
        else "the base of this change could not be read, so it is judged as new",
    }


def stale_exceptions(declared, present):
    """An exception for a file the tree no longer tracks has to be removed."""
    return [
        {
            "rule": "exception-stale",
            "path": relative,
            "line": declared_entry["line"],
            "detail": "the exception outlived the file; delete the line",
        }
        for relative, declared_entry in sorted(declared.items())
        if not any(covers(relative, path) for path in present)
    ]


def check(repo, event_name, event, entries, today=None):
    """Judge the resulting tree and report every name it still tracks."""
    today = today or datetime.date.today()
    revision = head_revision(repo)
    present = tracked(repo, revision)
    declared = exceptions(Path(repo) / EXCEPTIONS_PATH)
    base, in_base = base_tree(repo, event_name, event)
    result = {
        "revision": revision,
        "base": base,
        "judged": len(present),
        "violations": [],
        "warnings": [],
        "excepted": [],
    }
    for relative in sorted(present):
        if not refused(relative, entries):
            continue
        kind, detail = verdict(relative, declared, in_base, today)
        {
            "violation": result["violations"],
            "warning": result["warnings"],
            "excepted": result["excepted"],
        }[kind].append(detail)
    result["violations"].extend(stale_exceptions(declared, present))
    return result


def report(result):
    """Name each refused path and commit, and say what was judged when nothing was."""
    revision = result["revision"][:12]
    for violation in result["violations"]:
        if violation["rule"] == "exception-stale":
            text = (
                f"agent-config: refused {EXCEPTIONS_PATH} line {violation['line']}: "
                f"{violation['path']} is not tracked in {revision}; {violation['detail']}"
            )
        else:
            text = (
                f"agent-config: refused {violation['path']} tracked in {revision}: "
                f"{violation['detail']}. An agent instruction file is local "
                "configuration, never a committed one"
            )
        print("::error::" + text)
        print(text, file=sys.stderr)
    for relative, detail in result["warnings"]:
        text = f"agent-config: warning: {relative} tracked in {revision}: {detail}"
        print("::warning::" + text)
        print(text, file=sys.stderr)
    for relative, declared_entry in result["excepted"]:
        print(
            f"agent-config: {relative} is declared at {EXCEPTIONS_PATH} line "
            f"{declared_entry['line']}: {declared_entry['reason']}"
        )
    if result["violations"]:
        print(
            f"agent-config: {len(result['violations'])} refusal(s) in a tree of "
            f"{result['judged']} file(s) at {result['revision']}",
            file=sys.stderr,
        )
        print(
            "agent-config: fix: git rm --cached <path>, keep the file outside the tree, "
            "and let the rendered .gitignore block hide the name",
            file=sys.stderr,
        )
        return 1
    if result["warnings"]:
        print(
            f"agent-config: {len(result['warnings'])} inherited name(s); the tree is not "
            f"clean but this change did not add one"
        )
        return 0
    print(
        f"agent-config: {result['judged']} tracked file(s) at {result['revision']}, "
        "none of them an agent instruction file."
    )
    return 0


def main(argv=None):
    """Read the event that woke this check and exit non-zero on a refusal."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    args = parser.parse_args(argv)
    try:
        event = {}
        path = os.environ.get("GITHUB_EVENT_PATH", "")
        if path:
            event = json.loads(Path(path).read_text(encoding="utf-8"))
            if not isinstance(event, dict):
                raise ValueError("Expected an event object")
        entries = names(Path(__file__).resolve().with_name(LIST_NAME))
        result = check(Path.cwd(), args.event_name, event, entries)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print("agent-config: cannot judge this tree: " + str(error), file=sys.stderr)
        return 1
    return report(result)


if __name__ == "__main__":
    sys.exit(main())
