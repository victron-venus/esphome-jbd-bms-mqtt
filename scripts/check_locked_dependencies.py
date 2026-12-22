#!/usr/bin/env python3
# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Refuse a pyproject.toml whose exact pins uv.lock does not record.

A dependency bot regenerates the lock artifact on the branch it proposes. When
that regeneration fails, the bot reports the failure in a comment and leaves the
branch as it was: the pull request stays green and mergeable while ``uv.lock``
still pins the versions that ``pyproject.toml`` has already moved past. Nothing
in a locked install notices, because ``uv sync --frozen`` installs the old
versions happily.

This compares the two files instead of resolving, so it needs no network, no
interpreter download and no build. Only single exact pins are asserted; a range,
an extra or a marker keeps whatever the lock already resolved, which a
resolution would have to judge and this cannot.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

PIN = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*"
    r"(?:\[(?P<extras>[^\]]*)\])?\s*"
    r"(?P<specifier>[^;]*)"
    r"(?:;(?P<marker>.*))?$"
)
EXACT = re.compile(r"^(?:===?)\s*([^\s,]+)$")


def normalized(name: str) -> str:
    """PEP 503 normalization, which is how uv keys its lock entries."""
    return re.sub(r"[-_.]+", "-", name).lower()


def exact_pin(requirement: str) -> tuple[str, str] | None:
    """Return (name, version) for a requirement that pins one exact version."""
    match = PIN.match(requirement)
    if match is None:
        return None
    clauses = [clause.strip() for clause in match.group("specifier").split(",")]
    clauses = [clause for clause in clauses if clause]
    if len(clauses) != 1 or clauses[0].startswith("!="):
        return None
    version = EXACT.match(clauses[0])
    if version is None or "*" in version.group(1):
        return None
    return match.group("name"), version.group(1)


def declared(project: dict) -> list[tuple[str, str]]:
    """Every exact pin the project or one of its groups declares."""
    table = project.get("project", {})
    requirements: list[str] = list(table.get("dependencies", []))
    for extra in table.get("optional-dependencies", {}).values():
        requirements.extend(extra)
    for group in project.get("dependency-groups", {}).values():
        requirements.extend(item for item in group if isinstance(item, str))
    pins: set[tuple[str, str]] = set()
    for requirement in requirements:
        pin = exact_pin(requirement)
        if pin:
            pins.add((normalized(pin[0]), pin[1]))
    return sorted(pins)


def local_sources(project: dict) -> set[str]:
    """Names the lock records from a path, so no registry pin is expected."""
    sources = project.get("tool", {}).get("uv", {}).get("sources", {})
    local: set[str] = set()
    for name, entries in sources.items():
        for entry in entries if isinstance(entries, list) else [entries]:
            if isinstance(entry, dict) and (
                {"path", "workspace", "editable"} & set(entry)
            ):
                local.add(normalized(name))
    return local


def recorded(lock: dict) -> tuple[dict[str, set[str]], set[str]]:
    """Registry-sourced versions by name, and names the lock sources locally."""
    versions: dict[str, set[str]] = {}
    local: set[str] = set()
    for package in lock.get("package", []):
        name = package.get("name")
        version = package.get("version")
        if not isinstance(name, str):
            continue
        source = package.get("source")
        if isinstance(source, dict) and "registry" in source and isinstance(version, str):
            versions.setdefault(normalized(name), set()).add(version)
        else:
            local.add(normalized(name))
    return versions, local


def mismatches(project: dict, lock: dict) -> list[str]:
    """One line per pin the lock does not record exactly."""
    versions, local = recorded(lock)
    local |= local_sources(project)
    problems: list[str] = []
    for name, version in declared(project):
        if name in local:
            continue
        locked = versions.get(name)
        if not locked:
            problems.append(f"pyproject.toml pins {name}=={version}, uv.lock has no entry")
        elif version not in locked:
            found = ", ".join(sorted(locked))
            problems.append(
                f"pyproject.toml pins {name}=={version}, uv.lock records {found}"
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    root = Path(arguments[0]).resolve() if arguments else Path.cwd()
    project_file = root / "pyproject.toml"
    lock_file = root / "uv.lock"
    if not project_file.is_file() or not lock_file.is_file():
        print(f"{root}: no pyproject.toml and uv.lock pair, nothing to check")
        return 0
    # NOSONAR(S8707) local operator-supplied root, not remote input.
    project = tomllib.loads(project_file.read_text(encoding="utf-8"))  # NOSONAR(S8707)
    lock = tomllib.loads(lock_file.read_text(encoding="utf-8"))  # NOSONAR(S8707)
    problems = mismatches(project, lock)
    if problems:
        print("uv.lock does not match the exact pins in pyproject.toml:", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        print(
            "Regenerate the lock with a reviewed "
            "`uv lock` and commit it with the requirement change.",
            file=sys.stderr,
        )
        return 1
    print(f"uv.lock records every exact pin in {project_file} ({len(declared(project))} requirements)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
