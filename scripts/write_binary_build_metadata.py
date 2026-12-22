#!/usr/bin/env python3
# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Record the exact version input and digest of a completed native binary."""

import hashlib
import json
import sys
from pathlib import Path

import tomllib
if __package__:
    from . import version_plan
    from .version_receipt import confined_cli_path
else:
    import version_plan
    from version_receipt import confined_cli_path


def _planned_version(root: Path) -> str | None:
    """Return the package version the build was told to produce.

    The frozen plan in `.release-plan.json` holds the release identity, but the
    version a build embeds is its projection, and the two differ for a
    promote-bytes rc: that candidate must carry the base version so the stable
    release can promote its exact bytes, leaving the rc sequence in the tag.
    Reading the raw plan version here recorded an identity no binary carries,
    and the staged-asset check then refused every candidate.
    """
    plan_path = root / ".release-plan.json"
    if not plan_path.is_file():
        return None
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        planned = version_plan.projections(plan)["package"]
    except (ValueError, KeyError, TypeError):
        return None
    return planned if isinstance(planned, str) and planned else None


def main() -> None:
    """Write metadata for the final output paths selected by the packager."""
    root = Path(__file__).resolve().parents[1]
    binary = confined_cli_path(root, Path(sys.argv[1]), "file")
    output = confined_cli_path(root, Path(sys.argv[2]), "new")
    version = _planned_version(root)
    if version is None and (root / "VERSION").is_file():
        version = (root / "VERSION").read_text(encoding="utf-8").strip()
    if version is None:
        version = tomllib.loads((root / "Cargo.toml").read_text(encoding="utf-8"))[
            "package"
        ]["version"]
    metadata = {
        "version": version,
        "binary": binary.name,
        "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
    }
    with output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(metadata, indent=2) + "\n")


if __name__ == "__main__":
    main()
