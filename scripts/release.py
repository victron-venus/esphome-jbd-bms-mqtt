#!/usr/bin/env python3
# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Local entry point for the same checks, packages and release requests as CI.

This client never creates tags or publishes assets. Publication stays in the
reviewed default-branch workflow, including the protected stable environment.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
# Subprocess calls below use argument vectors with shell=False.
import subprocess  # nosec B404
import sys
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parents[1]
VERSION = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\Z", re.ASCII)
RC = re.compile(
    r"v((?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))-rc\.([1-9]\d*)\Z", re.ASCII
)
UPLOAD = re.compile(r"(?P<artifact>.+)-attempt-(?P<attempt>[1-9]\d*)\Z", re.ASCII)


def run(*args: str, capture: bool = False) -> str:
    """Run a checked command from the release repository root."""
    # Only reviewed repository policy commands; never release/event input.
    result = subprocess.run(  # nosec B603
        args,
        cwd=ROOT,
        check=True,
        text=True,
        stdout=subprocess.PIPE if capture else None,
    )
    return result.stdout.strip() if capture else ""


def policy() -> dict:
    """Read the checked-in release policy used by local and hosted operations."""
    return json.loads((ROOT / ".release-policy.json").read_text())


def base_version(value: str) -> str:
    # Repository metadata may already contain a SemVer prerelease suffix.
    """Normalize repository version metadata to a strict SemVer base version."""
    value = value.strip().removeprefix("v").split("-", 1)[0]
    if not VERSION.fullmatch(value):
        raise ValueError(f"Expected X.Y.Z version, got {value!r}")
    return value


def metadata_version(path: Path) -> str:
    """Read the base version from one confined repository metadata file."""
    if not path.resolve().is_relative_to(ROOT.resolve()):
        raise ValueError("version_file must stay inside the repository")
    data = path.read_text()
    if path.suffix == ".json":
        return base_version(json.loads(data)["version"])
    if path.suffix == ".toml":
        parsed = tomllib.loads(data)
        sections = [
            parsed.get("project", {}),
            parsed.get("package", {}),
            parsed.get("workspace", {}).get("package", {}),
        ]
        for section in sections:
            if isinstance(section.get("version"), str):
                return base_version(section["version"])
    match = re.search(
        r"(?im)^\s*(?:__version__|VERSION|version)\s*[:=]\s*[\"']?"
        r"([0-9]+\.[0-9]+\.[0-9]+(?:-[\w.]+)?)",
        data,
    )
    return base_version(match[1] if match else data)


def next_tag_version() -> str:
    """Resolve the next patch only when the policy explicitly opts into tags."""
    tags = run(
        "git", "tag", "--merged", "HEAD", "--list", "v*", capture=True
    ).splitlines()
    versions = [
        tuple(map(int, tag[1:].split(".")))
        for tag in tags
        if tag.startswith("v") and VERSION.fullmatch(tag[1:])
    ]
    if not versions:
        raise ValueError(
            "No stable version tags exist; configure a committed version source"
        )
    major, minor, patch = max(versions)
    return f"{major}.{minor}.{patch + 1}"


def stated_base(config: dict) -> str | None:
    """Return the base a release archive was cut from, when its own stamp agrees.

    A release build writes the package version into the declared version input, so
    the authored base is no longer readable there; the plan that cut the archive
    states it. The statement is taken only when this tree corroborates it, so a
    checkout or another repository's tree never inherits one.
    """
    stated = os.environ.get("TOOLKIT_RELEASE_BASE")
    name = config.get("version_file")
    if not stated or not isinstance(name, str):
        return None
    try:
        committed = (ROOT / name).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return stated if committed == stated or committed.startswith(f"{stated}-") else None


def resolve_version(config: dict, requested: str = "") -> str:
    """Resolve an explicit version or the configured committed version source."""
    if requested:
        if not VERSION.fullmatch(requested):
            raise ValueError(
                "Requested version must be X.Y.Z without a prefix or suffix"
            )
        return requested
    if config.get("version"):
        return base_version(config["version"])
    state = config.get("version_state") or (config.get("versioning") or {}).get("version_state") or {}
    if state.get("file"):
        authored = (ROOT / state["file"]).read_text().strip()
        if not VERSION.fullmatch(authored):
            # A stamped build tree carries the frozen candidate identity over
            # that file, so the plan is the only place the base still exists.
            plan = ROOT / ".release-plan.json"
            if plan.is_file():
                # The notes and tags are keyed on the base, not the candidate.
                return json.loads(plan.read_text())["base_version"]
            raise ValueError(f"Authored version must be X.Y.Z, got {authored!r}")
        return authored
    owned = (config.get("versioning") or {}).get("files") or []
    if config.get("version_file") and any(
        item.get("path") == config["version_file"] for item in owned
    ):
        # The policy owns the committed base in a declared field, so read it
        # through the adapter that writes it: a format outside this client's own
        # text, JSON and TOML shapes (a `key=value` properties file) then resolves
        # the same way the plan does. A policy that derives its base from a tag or
        # a manual input declares no version_file and keeps the paths below.
        if __package__:
            from . import version_plan  # pylint: disable=import-outside-toplevel
        else:
            import importlib  # pylint: disable=import-outside-toplevel

            directory = str(Path(__file__).resolve().parent)
            if directory not in sys.path:
                sys.path.insert(0, directory)
            version_plan = importlib.import_module("version_plan")
        return version_plan.read_base_version(ROOT, config)
    if config.get("version_file"):
        return metadata_version(ROOT / config["version_file"])
    if config.get("version_from_tags"):
        return next_tag_version()
    raise ValueError("Set version_file in .release-policy.json or pass --version X.Y.Z")


def gh_json(*args: str) -> dict:
    """Read and decode a GitHub CLI JSON response."""
    return json.loads(run("gh", *args, capture=True))


def repository(config: dict) -> str:
    """Resolve and validate the OWNER/REPO identity for GitHub operations."""
    repo = config.get("repository") or run(
        "gh",
        "repo",
        "view",
        "--json",
        "nameWithOwner",
        "--jq",
        ".nameWithOwner",
        capture=True,
    )
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Invalid repository name")
    return repo


def dispatch(args: argparse.Namespace, config: dict) -> None:
    """Request the default-branch workflow only from a matching clean checkout."""
    if config.get("mode", "release") != "release":
        raise ValueError(
            "This project has validation/deployment policy, not application releases"
        )
    repo = repository(config)
    details = gh_json("api", f"repos/{repo}")
    branch = details["default_branch"]
    head = gh_json("api", f"repos/{repo}/commits/{branch}")["sha"]
    local = run("git", "rev-parse", "HEAD", capture=True)
    dirty = run("git", "status", "--porcelain", capture=True)
    if dirty or local != head:
        raise ValueError(
            "Release requests require a clean checkout at GitHub's "
            "default-branch HEAD. Commit, review and merge changes first, "
            "then update this checkout."
        )
    fields = ["-f", f"channel={args.command}", "-f", f"expected_sha={head}"]
    if args.command == "stable":
        if not args.rc or not RC.fullmatch(args.rc):
            raise ValueError("stable requires --rc vX.Y.Z-rc.N")
        fields += ["-f", f"rc_tag={args.rc}"]
    else:
        fields += ["-f", f"version={resolve_version(config, args.version)}"]
    command = [
        "gh",
        "workflow",
        "run",
        "release-pipeline.yml",
        "--repo",
        repo,
        "--ref",
        branch,
        *fields,
    ]
    if args.dry_run:
        print(
            json.dumps(
                {"repository": repo, "source_sha": head, "command": command}, indent=2
            )
        )
        return
    run(*command)
    print(
        f"Requested {args.command} for {repo} at {head}. "
        f"Track: https://github.com/{repo}/actions/workflows/release-pipeline.yml"
    )
    if args.command == "stable":
        print("The stable job waits for the release environment's required reviewer.")


def arguments() -> argparse.Namespace:
    """Parse public commands and fixed internal artifact-directory arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("check", help="Run the checked-in local validation script")
    build = subs.add_parser(
        "package", help="Build candidate artifacts locally, without publishing"
    )
    build.add_argument("--version", default="")
    build.add_argument("--channel", choices=["nightly", "beta", "rc"], default="rc")
    for channel in ("nightly", "beta", "rc", "stable"):
        sub = subs.add_parser(
            channel, help="Request the default-branch release workflow"
        )
        sub.add_argument("--version", default="")
        sub.add_argument("--rc", default="")
        sub.add_argument("--dry-run", action="store_true")
    subs.add_parser("status", help="Read recent release workflow runs")
    subs.add_parser("doctor", help="Read release environment configuration")
    resolve = subs.add_parser("resolve", help=argparse.SUPPRESS)
    resolve.add_argument("--version", default="")
    prepare = subs.add_parser(
        "prepare-version", help="Synchronize version files or open a preparation PR"
    )
    choice = prepare.add_mutually_exclusive_group()
    choice.add_argument("--version", default="")
    choice.add_argument(
        "--bump",
        choices=["next-patch", "patch", "minor", "major"],
        default="next-patch",
    )
    prepare.add_argument("--pr", action="store_true")
    prepare.add_argument("--dry-run", action="store_true")
    collect = subs.add_parser("collect", help=argparse.SUPPRESS)
    collect.add_argument("source", choices=[".release-download"])
    collect.add_argument("destination", choices=[".release-assets"])
    return parser.parse_args()


def package(args: argparse.Namespace, config: dict) -> None:
    """Build artifacts through the checked-in adapter for this local platform."""
    version = resolve_version(config, args.version)
    scripts = ["scripts/package-release.sh", "scripts/release-build.sh"]
    script = next((p for p in scripts if (ROOT / p).is_file()), None)
    if not script:
        raise ValueError(
            "Packaging requires the hosted release-build.yml platform matrix"
        )
    run("bash", script, version, args.channel)


def download_attempt(entry: Path) -> tuple[str, int] | None:
    """Identify an artifact directory that carries its workflow attempt number."""
    matched = UPLOAD.fullmatch(entry.name) if entry.is_dir() else None
    return (matched["artifact"], int(matched["attempt"])) if matched else None


def downloaded_entries(source: Path) -> list[Path]:
    """Keep each downloaded artifact's newest attempt of this workflow run.

    A failed-only rerun executes only the failed jobs, so the uploads of the jobs
    that succeeded stay in an earlier attempt. Older attempts of the same
    artifact never contribute bytes to the newest one. A single artifact is
    extracted directly into the download root instead of its own directory.
    """
    chosen: dict[str, tuple[int, Path]] = {}
    direct: list[Path] = []
    for entry in sorted(source.iterdir(), key=lambda path: path.name):
        if entry.is_symlink():
            raise ValueError(f"Symlink asset: {entry}")
        attempt = download_attempt(entry)
        if attempt is None:
            direct.append(entry)
            continue
        artifact, number = attempt
        if artifact not in chosen or number > chosen[artifact][0]:
            chosen[artifact] = (number, entry)
    return [*direct, *(path for _, path in chosen.values())]


def require_asset_directories(source: Path, destination: Path) -> None:
    """Refuse symlinked roots and a run whose downloads never happened."""
    if source.is_symlink() or destination.is_symlink():
        raise ValueError(
            "Artifact directories must be real directories inside the checkout"
        )
    if not source.is_dir():
        raise ValueError(
            "No build artifacts were downloaded for this run; the uploads expired "
            "or never happened, so re-run all jobs"
        )


def entry_asset_files(entry: Path) -> list[Path]:
    """List the regular files of one downloaded artifact entry."""
    files = []
    for file in entry.rglob("*") if entry.is_dir() else (entry,):
        if file.is_symlink():
            raise ValueError(f"Symlink asset: {file}")
        if file.is_file():
            files.append(file)
    return files


def collect_asset_files(source: Path) -> list[Path]:
    """List regular downloaded assets, refusing symlinks and duplicate names."""
    files = []
    seen = set()
    for entry in downloaded_entries(source):
        for file in entry_asset_files(entry):
            if file.name.casefold() in seen:
                raise ValueError(
                    f"Duplicate asset basename across platforms: {file.name}"
                )
            seen.add(file.name.casefold())
            files.append(file)
    if not files:
        raise ValueError("No build assets were downloaded")
    return files


def collect_assets() -> None:
    """Flatten downloaded CI artifacts using only fixed repository directories."""
    source = ROOT / ".release-download"
    destination = ROOT / ".release-assets"
    require_asset_directories(source, destination)
    files = collect_asset_files(source)
    destination.mkdir(exist_ok=False)
    for file in files:
        shutil.copyfile(file, destination / file.name)


def doctor(config: dict) -> None:
    """Report the release environment and whether it asks for a manual approval."""
    repo = repository(config)
    if config.get("mode") == "validation-only":
        print(
            json.dumps(
                {
                    "repository": repo,
                    "mode": "validation-only",
                    "release_environment_required": False,
                },
                indent=2,
            )
        )
        return
    environment = gh_json("api", f"repos/{repo}/environments/release")
    if environment.get("name") != "release":
        raise ValueError("The release environment is missing before stable publication")
    reviewers = [
        rule
        for rule in environment.get("protection_rules", [])
        if rule.get("type") == "required_reviewers" and rule.get("reviewers")
    ]
    print(
        json.dumps(
            {
                "repository": repo,
                "release_environment": environment["html_url"],
                "reviewers_configured": bool(reviewers),
                "manual_approval_required": bool(reviewers),
            },
            indent=2,
        )
    )


def local_checks(config: dict) -> None:
    """Run every reviewed repository command, including integration and security.

    Policy commands are repository code, just like scripts/ci.sh. They are never
    assembled from release arguments or remote event input. Bash supports the
    checked-in quoting/substitutions used by existing project adapters.
    """
    commands = config.get("local_checks", ["bash scripts/ci.sh"])
    if (
        not isinstance(commands, list)
        or not commands
        or any(
            not isinstance(command, str) or not command.strip() for command in commands
        )
    ):
        raise ValueError("local_checks must be a nonempty list of reviewed commands")
    for command in commands:
        run("bash", "-e", "-o", "pipefail", "-c", command)


def execute(args: argparse.Namespace, config: dict) -> None:
    """Route parsed commands while keeping publication in guarded dispatch."""
    if args.command == "check":
        local_checks(config)
    elif args.command == "package":
        package(args, config)
    elif args.command == "resolve":
        print(resolve_version(config, args.version))
    elif args.command == "prepare-version":
        if not config.get("versioning"):
            raise ValueError(
                "Version preparation requires the versioning policy extension"
            )
        # Legacy validation-only clients do not include versioning modules.
        # pylint: disable-next=import-outside-toplevel
        if __package__:
            from .prepare_version import prepare
        else:
            from prepare_version import prepare

        print(
            json.dumps(
                prepare(ROOT, args.version, args.bump, args.pr, args.dry_run), indent=2
            )
        )
    elif args.command == "collect":
        collect_assets()
    elif args.command == "status":
        workflow = (
            "quality-gate.yml"
            if config.get("mode") == "validation-only"
            else "release-pipeline.yml"
        )
        run(
            "gh",
            "run",
            "list",
            "--repo",
            repository(config),
            "--workflow",
            workflow,
            "--limit",
            "10",
        )
    elif args.command == "doctor":
        doctor(config)
    else:
        dispatch(args, config)


def main() -> int:
    """Execute one local command and report operational failures consistently."""
    args = arguments()
    try:
        execute(args, policy())
        return 0
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        print(f"release: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
