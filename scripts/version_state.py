#!/usr/bin/env python3
# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""One authored release number, placeholders everywhere else.

A repository that declares top-level `version_state` keeps its release number in
one file. Every declared version input carries a placeholder its own ecosystem
cannot publish: a PEP 440 local version for Python inputs, a semver prerelease for
npm and Cargo manifests, and a zero base for Apple metadata. `stamp` writes the
frozen plan identity over those placeholders immediately before compilation, and
the release build therefore packages the planned version, never the placeholder.

A validation or local build has no frozen plan and may still run a compiler that
refuses a placeholder — a Rust `build.rs` is the case that exposed this. Such a
build carries the authored number instead, which is what `materialize` writes: the
same rewrite as `stamp`, over the same proven placeholders, with counters left
alone. It is a command so every consumer of the pattern runs one implementation.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tarfile
import zipfile
from pathlib import Path

try:  # scripts on sys.path, the way the workflows run them
    import version_plan
except ModuleNotFoundError:  # imported as a package member, scripts not on the path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import version_plan

STATE = "version_state"
VERSION = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\Z", re.ASCII)
PLACEHOLDER = re.compile(r"(?:\+state\Z|\.dev\d*\Z|-state(?:\.\d+)?\Z|\+local\Z)", re.ASCII)
RELEASE = re.compile(
    r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview)[-_.]?(?:0|[1-9]\d*)?)?"
    r"(?:[-_.]?(?:post|rev|r)[-_.]?(?:0|[1-9]\d*)?)?"
    r"(?:[-_.]?dev[-_.]?(?:0|[1-9]\d*)?)?\Z",
    re.ASCII | re.IGNORECASE,
)
OCI_LABEL = "org.opencontainers.image.version"
EVIDENCE = ".release-inputs.json"
MAX_MEMBER_BYTES = 8_000_000
COUNTERS = {"build", "apple-build"}


class VersionStateError(ValueError):
    """Raised for every refused state, with an operator-readable reason."""


def require(condition, message):
    if not condition:
        raise VersionStateError(message)


def state_file(policy):
    """Return the authored version file when the policy declares single-source state."""
    require(isinstance(policy, dict), "Policy must be an object")
    state = policy.get(STATE)
    if state is None:
        return None
    require(isinstance(state, dict) and set(state) == {"file"},
            "version_state accepts only a file")
    name = state["file"]
    require(isinstance(name, str) and 0 < len(name) <= 200,
            "version_state file must be a bounded relative path")
    try:
        version_plan._relative(name)
    except version_plan.VersionError as error:
        raise VersionStateError(str(error)) from error
    return name


def placeholder(declaration):
    """Return the value an untouched checkout carries instead of a release number."""
    if declaration.get("value") in {"build", "apple-build"}:
        # A build counter is an allocation the ledger owns and every build rewrites;
        # the committed number only has to stay inside the platform's numeric limits.
        return "1"
    if declaration.get("format") in {"plist", "pbxproj", "yaml"}:
        return "0.0.0"
    if declaration.get("format") in {"json", "npm-lock", "cargo-lock"}:
        return "0.0.0-state"
    if str(declaration.get("path", "")).rsplit("/", 1)[-1] in {"Cargo.toml"}:
        return "0.0.0-state"
    return "0.0.0+state"


def read_authored(root, policy):
    """Read and validate the one authored release number."""
    name = state_file(policy)
    require(name is not None, "No version_state file is declared")
    raw = version_plan._path(Path(root), name).read_bytes()
    match = re.fullmatch(r"(\s*)(\S+)(\s*)", raw.decode())
    require(match is not None, "Authored version file must hold one value")
    require(VERSION.fullmatch(match.group(2)) is not None,
            "Authored version file must hold strict X.Y.Z")
    return match.group(2)


def base_version(root, policy):
    """Return the base version, from the authored file when one is declared."""
    if state_file(policy) is not None:
        return read_authored(root, policy)
    return version_plan.read_base_version(Path(root), policy)


def check(root, policy):
    """Prove the tree carries one authored number and only placeholders."""
    root = Path(root).resolve(strict=True)
    base = read_authored(root, policy)
    evidence = []
    authored = state_file(policy)
    for declaration in version_plan.validate_policy(policy)["files"]:
        if declaration.get("value", "package") in {"build", "apple-build"}:
            continue
        name = declaration["path"]
        if name == authored:
            # A repository whose one version file is also a declared input keeps
            # the authored number there; only the other inputs carry the placeholder.
            evidence.append({"path": name, "authored": True})
            continue
        expected = placeholder(declaration)
        _, old = version_plan._edit(version_plan._path(root, name).read_bytes(), declaration, expected)
        require(len(old) >= 1 and all(value == expected for value in old),
                f"Committed version input must carry the placeholder {expected}: {name}")
        evidence.append({"path": name, "placeholder": expected})
    return [{"authored": state_file(policy), "base_version": base, "placeholders": evidence}]


def _replace(path, raw, updated):
    """Write `updated` atomically, refusing a file that changed underneath."""
    if updated == raw:
        return
    temporary = path.with_name(".version-state-" + path.name)
    try:
        temporary.write_bytes(updated)
        require(path.read_bytes() == raw, "Version input changed during write")
        version_plan.os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def materialized_inputs(root, policy, base):
    """Return the declared inputs carrying `base` where the commit holds a placeholder.

    A counter keeps its placeholder: only a frozen plan allocates a build number.
    Only inputs that change are returned, and nothing is written.
    """
    version_plan.validate_policy(policy)
    require(version_plan.BASE.fullmatch(str(base)) is not None,
            "Build base must be strict X.Y.Z")
    result = {}
    for declaration in policy["versioning"]["files"]:
        if declaration.get("value") in COUNTERS:
            # A counter is skipped before its placeholder is read: a numeric
            # counter (an integer build number) cannot carry the string stand-in
            # its placeholder function returns, and this command never allocates
            # a number, so the committed value is left exactly as it is.
            continue
        name = declaration["path"]
        raw = version_plan._path(Path(root), name).read_bytes()
        expected = placeholder(declaration)
        checked, old = version_plan._edit(raw, declaration, expected)
        require(checked == raw and len(old) >= 1 and all(value == expected for value in old),
                f"Committed version input must carry the placeholder {expected}: {name}")
        edited, _ = version_plan._edit(raw, declaration, str(base))
        if edited != raw:
            result[name] = edited
    return result


def materialize(root, policy):
    """Write the authored base over the committed placeholders, with no plan.

    A validation or local build carries the number the tree would release rather
    than a placeholder its compiler or build script refuses. The committed shape
    is proved first, so this refuses a tree that already carries a release — the
    committed tree is the only input it accepts, and a second run in the same
    checkout is a mistake worth reporting rather than a no-op that could leave a
    planned identity looking materialised. No input evidence is written, because a
    local stamp is not a release receipt.
    """
    root = Path(root).resolve(strict=True)
    require(state_file(policy) is not None, "A build-time base requires version_state")
    check(root, policy)
    base = read_authored(root, policy)
    inputs = materialized_inputs(root, policy, base)
    for name, updated in inputs.items():
        path = version_plan._path(root, name)
        _replace(path, path.read_bytes(), updated)
    return {"version": base, "inputs": sorted(inputs)}


def bump(root, policy, version):
    """Change the single authored number, leaving every placeholder in place."""
    require(VERSION.fullmatch(version) is not None, "Bumped version must be strict X.Y.Z")
    name = state_file(policy)
    require(name is not None, "A single-file bump requires version_state")
    path = version_plan._path(Path(root), name)
    raw = path.read_bytes()
    match = re.fullmatch(r"(\s*)(\S+)(\s*)", raw.decode())
    require(match is not None, "Authored version file must hold one value")
    updated = (match.group(1) + version + match.group(3)).encode()
    _replace(path, raw, updated)
    return [
        {
            "path": name,
            "previous": match.group(2),
            "value": version,
            "changed": updated != raw,
        }
    ]


def stamp(root, policy, plan_path):
    """Write the frozen plan identity over every placeholder and its evidence."""
    root = Path(root).resolve(strict=True)
    plan = json.loads(version_plan._path(root, Path(plan_path).as_posix()).read_bytes())
    version_plan.validate_plan(plan, policy)
    require(read_authored(root, policy) == plan["base_version"],
            "The authored version and the plan base disagree")
    evidence = version_plan.sync_versions(root, policy, plan)
    version_plan._write_input_evidence(root, Path(EVIDENCE), policy, plan, evidence)
    return {"version": plan["version"], "inputs": [item["path"] for item in evidence]}


def _metadata_version(path):
    with zipfile.ZipFile(path) as archive:
        names = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        require(len(names) == 1, f"{path.name} must contain exactly one METADATA")
        text = archive.read(names[0]).decode()
    match = re.search(r"^Version: (.+)$", text, re.M)
    require(match is not None, f"{path.name} has no Version field")
    return match.group(1).strip()


def _read_member(archive, member, limit=MAX_MEMBER_BYTES):
    """Read one member's bytes without trusting its declared name or size."""
    name = member.name
    pure = Path(name)
    require(not name.startswith(("/", "\\")) and not pure.is_absolute()
            and ".." not in pure.parts,
            f"Refusing an archive member with an unsafe path: {name}")
    require(member.isfile(), f"Refusing a non-regular archive member: {name}")
    require(member.size <= limit,
            f"Refusing an archive member larger than {limit} bytes: {name}")
    handle = archive.extractfile(member)
    require(handle is not None, f"Cannot read the archive member {name}")
    payload = handle.read(limit + 1)
    require(len(payload) <= limit,
            f"Refusing an archive member larger than {limit} bytes: {name}")
    return payload


def _single_member(archive, suffix, label):
    """Return the one member whose name ends with `suffix`, inspected by name only."""
    candidates = [m for m in archive.getmembers() if m.isfile() and m.name.endswith(suffix)]
    require(len(candidates) == 1,
            f"Expected exactly one {label} entry, found {len(candidates)}")
    return candidates[0]


def _sdist_version(path):
    with tarfile.open(path, "r:*") as archive:
        member = _single_member(archive, "PKG-INFO", "PKG-INFO")
        text = _read_member(archive, member).decode()
    match = re.search(r"^Version: (.+)$", text, re.M)
    require(match is not None, f"{path.name} has no Version field")
    return match.group(1).strip()


def _npm_version(path):
    with tarfile.open(path, "r:*") as archive:
        member = _single_member(archive, "package/package.json", "package/package.json")
        return str(json.loads(_read_member(archive, member)).get("version"))


def _oci_label(path):
    with tarfile.open(path, "r:*") as archive:
        for member in archive.getmembers():
            if not member.isfile() or member.size > MAX_MEMBER_BYTES:
                continue
            if not member.name.endswith((".json", ".jsonl")) and "blobs/" not in member.name:
                continue
            try:
                document = json.loads(_read_member(archive, member))
            except (VersionStateError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            labels = (document.get("config") or {}).get("Labels") if isinstance(document, dict) else None
            if isinstance(labels, dict) and OCI_LABEL in labels:
                return str(labels[OCI_LABEL])
    raise VersionStateError(f"{path.name}: no {OCI_LABEL} label found")


def artifact_version(path):
    """Read the version an artifact carries, by format."""
    if path.suffix == ".whl":
        return _metadata_version(path)
    if path.name.endswith((".tar.gz", ".tgz")):
        try:
            return _npm_version(path)
        except (StopIteration, KeyError, json.JSONDecodeError):
            return _sdist_version(path)
    if path.name.endswith((".tar", ".oci.tar")):
        return _oci_label(path)
    raise VersionStateError(f"Unsupported artifact: {path.name}")


def confined_artifact(artifact, root=None):
    """Return the artifact path only when it resolves inside the working tree.

    The guard is fed paths from a command line, so a path is untrusted input:
    the shared reviewed confinement refuses a traversal component and a target
    outside the tree before any archive is opened.
    """
    base = Path(root or Path.cwd()).resolve()
    if __package__:
        from .release_control import ReleaseError, reviewed_path
    else:
        from release_control import ReleaseError, reviewed_path
    try:
        return reviewed_path(
            Path(artifact),
            "Artifact",
            must_exist=True,
            roots=(base,),
            scope=str(base),
        )
    except (ReleaseError, OSError) as error:
        raise VersionStateError(str(error)) from error


def guard(artifacts, expected):
    """Fail closed on any artifact that carries a placeholder instead of a release."""
    checked = []
    for path in artifacts:
        path = confined_artifact(path)
        version = artifact_version(path)
        require(PLACEHOLDER.search(version) is None and "+" not in version,
                f"{path.name} carries the tree placeholder {version!r}; stamp from the "
                "authored version before publishing")
        require(RELEASE.fullmatch(version) is not None,
                f"{path.name}: not a release version: {version}")
        if expected is not None:
            require(version == expected, f"{path.name}: {version} != expected {expected}")
        checked.append({"artifact": path.name, "version": version})
    require(checked, "No artifacts named")
    return checked


def main(argv=None):
    """Run one single-source version command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "bump", "stamp", "guard", "materialize"):
        command = commands.add_parser(name)
        command.add_argument("--root", type=Path, default=Path.cwd())
        command.add_argument("--policy", type=Path, default=Path(".release-policy.json"))
    commands.choices["bump"].add_argument("version")
    commands.choices["stamp"].add_argument("--plan", type=Path, default=Path(".release-plan.json"))
    commands.choices["guard"].add_argument("artifacts", nargs="+", type=Path)
    commands.choices["guard"].add_argument("--expect")
    options = parser.parse_args(argv)
    try:
        root = options.root.resolve(strict=True)
        policy = json.loads(
            version_plan._path(root, Path(options.policy).as_posix()).read_bytes()
        )
        if options.command == "check":
            result = check(root, policy)
        elif options.command == "bump":
            result = bump(root, policy, options.version)
        elif options.command == "stamp":
            result = stamp(root, policy, options.plan)
        elif options.command == "materialize":
            result = materialize(root, policy)
        else:
            result = guard(options.artifacts, options.expect)
        print(json.dumps(result, indent=2))
        return 0
    except (VersionStateError, version_plan.VersionError, OSError, json.JSONDecodeError, KeyError) as error:
        print(f"version-state: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
