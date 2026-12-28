#!/usr/bin/env python3
# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Prepare exact versions before building and publish only matching build receipts."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import cast
from urllib.parse import quote

if __package__:
    from . import release as client
    from . import release_control as rc
    from . import release_validation
    from . import unevaluated_legs
    from . import version_plan
    from . import version_state
    from .release_state import (
        StateGitHub,
        begin_publication,
        read_state,
        reserve_plan,
        verify_reservation,
    )
    from .version_receipt import producer_identity, verify_declared_artifacts, verify_receipts, verify_required_build_receipts
else:
    import release as client
    import release_control as rc
    import release_validation
    import unevaluated_legs
    import version_plan
    import version_state
    from release_state import (
        StateGitHub,
        begin_publication,
        read_state,
        reserve_plan,
        verify_reservation,
    )
    from version_receipt import producer_identity, verify_declared_artifacts, verify_receipts, verify_required_build_receipts

PLAN = Path(".release-plan.json")
MAX_TOOLCHAIN_DIAGNOSTICS = 100


def diagnostic_label(value: str) -> str:
    """Keep receipt names/field paths bounded and free of log control syntax."""
    if re.fullmatch(r"[A-Za-z0-9_./~-]{1,200}", value, re.ASCII):
        return value
    return "redacted-sha256-" + rc.digest(value.encode("utf-8", "surrogatepass"))


def _queue_toolchain_mapping(
    pending: list[tuple[str, object, object]],
    path: str,
    before: dict[str, object],
    after: dict[str, object],
    missing: object,
) -> None:
    """Push mapping fields in reverse order for stable depth-first diagnostics."""
    for key in sorted(before.keys() | after.keys(), reverse=True):
        pending.append(
            (
                diagnostic_label(
                    path + "/" + key.replace("~", "~0").replace("/", "~1")
                ),
                before.get(key, missing),
                after.get(key, missing),
            )
        )


def _queue_toolchain_list(
    pending: list[tuple[str, object, object]],
    path: str,
    before: list[object],
    after: list[object],
    missing: object,
) -> None:
    """Push list positions without exposing the compared toolchain values."""
    for index in reversed(range(max(len(before), len(after)))):
        pending.append(
            (
                diagnostic_label(f"{path}/{index}"),
                before[index] if index < len(before) else missing,
                after[index] if index < len(after) else missing,
            )
        )


def toolchain_changes(original: object, current: object) -> Iterator[tuple[str, str]]:
    """Describe unequal JSON fields deterministically without logging values."""
    missing = object()
    pending = [("toolchain", original, current)]
    while pending:
        path, before, after = pending.pop()
        if before is missing:
            yield path, "missing in accepted RC"
        elif after is missing:
            yield path, "missing in final build"
        elif before == after:
            continue
        elif type(before) is not type(after):
            yield (
                path,
                f"type changed ({type(before).__name__} -> {type(after).__name__})",
            )
        elif isinstance(before, dict):
            _queue_toolchain_mapping(
                pending, path, before, cast(dict[str, object], after), missing
            )
        elif isinstance(before, list):
            _queue_toolchain_list(
                pending, path, before, cast(list[object], after), missing
            )
        else:
            yield path, "value changed"


def context(
    gh: rc.GitHub, channel: str, gate: bool = False,
    execution_proof: list[rc.ExecutionJobProof] | None = None,
    *, direct: bool = False,
) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    """Reuse the original publisher's execution and source-policy checks."""
    run_id = rc.positive(os.environ.get("GITHUB_RUN_ID"), "run ID")
    attempt = rc.positive(os.environ.get("GITHUB_RUN_ATTEMPT"), "run attempt")
    info = rc.repository_info(gh)
    run = rc.wait_for_executing_run(
        gh, run_id, channel, info, rc.checked_out_sha(), attempt, gate=gate,
        execution_proof=execution_proof,
    )
    snapshot = rc.source_policy_snapshot(gh, cast(str, run["head_sha"]))
    rc.require_release_policy(
        snapshot["data"], gh.repo, qualified=channel in {"rc", "stable"}
    )
    rc.require(
        cast(dict[str, object], snapshot["data"]).get("versioning"),
        "Repository has not enabled version plans",
    )
    local_policy = json.loads(Path(rc.POLICY).read_text(encoding="utf-8"))
    rc.require(
        local_policy == snapshot["data"], "Working policy differs from source commit"
    )
    rc.check_ancestry(gh, cast(str, run["head_sha"]), cast(str, info["default_branch"]))
    if gate:
        rc.validate_validation_run(
            gh, run, cast(dict[str, object], snapshot["data"]), channel, direct=direct
        )
    return info, run, snapshot


def create_marker(repository: str, run: dict[str, object], plan_digest: str, nonce: str) -> str:
    """Reserve the same UTF-8 body space at preparation and actual publication."""
    identity = {"repository": repository, "source": run["head_sha"],
                "run": run["id"], "attempt": run["run_attempt"],
                "plan": plan_digest, "nonce": nonce}
    marker = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return "\n\n<!-- release-create " + marker + " -->"


def create_confirmation(
    run: dict[str, object], source_ref: tuple[str, object], consumed: bytes,
    execution_proof: rc.ExecutionJobProof | None = None,
) -> Callable[[rc.CreateReadback], None]:
    """Bind one release-create call, without adding any cross-run recovery state."""

    def confirm(readback: rc.CreateReadback) -> None:
        current = readback.json(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}")
        rc.require(isinstance(current, dict)
                   and current.get("conclusion") is None
                   and all(type(current.get(key)) is type(run[key]) and current[key] == run[key] for key in
                           ("id", "run_attempt", "head_sha", "path", "event")),
                   "Create readback run identity changed")
        current = rc.require_active_attempt(current, run)
        if type(execution_proof) is rc.ExecutionJobProof:
            proof = cast(rc.ExecutionJobProof, execution_proof)
            rc.require(type(proof.job_id) is int and proof.job_id > 0
                       and type(proof.check_run_id) is int and proof.check_run_id > 0,
                       "Invalid local executing-job proof")
            rc.validate_run_provenance(
                readback, current, {"default_branch": run["head_branch"]},
                cast(str, run["head_sha"]), cast(int, run["run_attempt"]),
            )
            rc.require(current.get("run_started_at") == run.get("run_started_at"),
                       "Create readback attempt start changed")
            job = readback.json(f"actions/jobs/{proof.job_id}")
            observed = rc.require_executing_job(job, current, readback.repo, proof.check_run_id)
            rc.require(observed == proof, "Create readback executing-job identity changed")
        else:
            rc.require(current.get("status") == "in_progress",
                       "Create readback lacks a local executing-job proof")
        info = readback.json("")
        rc.require(isinstance(info, dict) and isinstance(info.get("default_branch"), str)
                   and f"git/ref/heads/{quote(info['default_branch'], safe='')}" == source_ref[0],
                   "Create readback default branch changed")
        rc.require(readback.json(source_ref[0]) == source_ref[1],
                   "Create readback default source changed")
        content = readback.json("contents/release-version-state.json?ref=release-version-state")
        rc.require(isinstance(content, dict) and content.get("type") == "file"
                   and content.get("encoding") == "base64" and isinstance(content.get("content"), str),
                   "Invalid create readback ledger")
        encoded = cast(str, cast(dict[str, object], content)["content"])
        raw = base64.b64decode("".join(encoded.split()), validate=True)
        rc.require(raw == consumed, "Create readback publication ledger changed")

    return confirm


def _read_rc_manifest(gh: rc.GitHub, tag: object):
    """Read the retained RC snapshot, manifest bytes and its single asset record."""
    rc.require(
        isinstance(tag, str)
        and re.fullmatch("v" + rc.VERSION_PATTERN + r"-rc\.[1-9]\d*", tag, re.ASCII),
        "Stable requires an explicit vX.Y.Z-rc.N",
    )
    tag = cast(str, tag)
    initial = rc.release_snapshot(gh, tag)
    ref, _, assets = initial
    manifests = [asset for asset in assets if asset["name"] == rc.MANIFEST]
    rc.require(len(manifests) == 1 and 0 < cast(int, manifests[0].get("size", 2_000_001)) <= 2_000_000,
               "RC manifest is missing or oversized")
    raw = gh.binary(
        f"releases/assets/{rc.positive(manifests[0]['id'], 'manifest asset ID')}"
    )
    manifest = rc.validate_manifest(raw, gh.repo, tag)
    return tag, initial, ref, assets, manifests, raw, manifest


def _require_rc_policy(gh: rc.GitHub, manifest: dict[str, object],
                       current_run: dict[str, object] | None) -> dict[str, object]:
    """Bind the manifest to its retained source policy and the current dispatch."""
    source_policy = rc.source_policy_snapshot(gh, cast(str, manifest["source_sha"]))
    rc.require(source_policy == manifest["source_policy"], "RC source policy changed")
    rc.require_release_policy(cast(dict[str, object], source_policy["data"]), gh.repo, qualified=True)
    if current_run is not None:
        rc.require_current_fuzzing(gh, cast(dict[str, object], source_policy["data"]),
                                   cast(str, current_run["head_sha"]))
    return source_policy


def _require_rc_source_run(gh: rc.GitHub, manifest: dict[str, object], ref: dict[str, object],
                           info: dict[str, object], source_policy: dict[str, object],
                           current_run: dict[str, object] | None) -> None:
    """Require an immutable tag, an independent successful dispatch and ancestry."""
    rc.require(
        cast(dict[str, object], ref["object"]).get("sha")
        == cast(str, manifest["source_sha"]),
        "RC source tag mismatch",
    )
    if current_run is not None:
        rc.require(manifest["run_id"] != current_run["id"], "RC must come from a separate run")
    source_run = cast(dict[str, object], gh.api(f"actions/runs/{manifest['run_id']}"))
    rc.validate_validation_run(gh, source_run, cast(dict[str, object], source_policy["data"]), "rc")
    rc.require(
        source_run.get("id") == manifest["run_id"], "RC source run identity mismatch"
    )
    record_source_absences(
        manifest["run_id"],
        rc.validate_run(
            gh,
            run=source_run,
            info=info,
            sha=cast(str, manifest["source_sha"]),
            attempt=cast(int, manifest["run_attempt"]),
            completed=True,
        ),
    )
    rc.require(
        source_run.get("event") == "workflow_dispatch",
        "RC must be explicitly requested",
    )
    rc.check_ancestry(
        gh, cast(str, manifest["source_sha"]), cast(str, info["default_branch"])
    )


def _require_rc_inventory(gh: rc.GitHub, manifest: dict[str, object], raw: bytes,
                          assets: list[dict[str, object]],
                          manifests: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    """Require the published asset set to match the immutable evidence exactly."""
    rc.verify_evidence(gh, manifest, raw)
    expected = {
        entry["name"]: entry
        for entry in cast(list[dict[str, object]], manifest["assets"])
    }
    rc.require(
        {item["name"] for item in assets} == set(expected) | {rc.MANIFEST},
        "RC asset inventory differs from immutable evidence",
    )
    rc.require(manifests[0]["size"] == len(raw), "RC asset size mismatch")
    return expected


def _download_rc_payloads(gh: rc.GitHub, assets: list[dict[str, object]],
                          expected: dict[str, dict[str, object]], retained: bool,
                          directory: Path) -> None:
    """Download every non-manifest RC payload into the bounded staging directory."""
    budget = rc.DownloadBudget(sum(cast(int, item["size"]) for item in expected.values()))
    for item in assets:
        if item["name"] == rc.MANIFEST:
            continue
        payload = directory / (cast(str, item["name"]) if retained else "payload")
        # The shared supervisor resolves gh and bounds post-status cleanup.
        # Its ProcessCleanupError stays fatal; retrying could mask live work.
        identity = rc.download_asset(
            gh, item["id"], payload,
            expected=cast(rc.AssetIdentity, {
                key: expected[item["name"]][key] for key in ("size", "sha256")
            }), budget=budget,
        )
        if not retained:
            payload.unlink()
        rc.require(item["size"] == identity["size"], "RC asset size mismatch")
        declaration = expected[item["name"]]
        rc.require(
            identity["size"] == declaration["size"]
            and identity["sha256"] == declaration["sha256"],
            f"RC payload checksum mismatch: {item['name']}",
        )


def _verify_rc_receipts(gh: rc.GitHub, directory: Path, manifest: dict[str, object],
                        policy: dict[str, object]) -> None:
    """Verify package receipts, declared artifacts and the retained signature policy."""
    plan = cast(dict[str, object], manifest["version_plan"])
    receipts = verify_receipts(
        directory, plan, cast(list[dict[str, object]], manifest["assets"]), policy,
        producer_identity(gh.repo, cast(int, manifest["run_id"]),
                          cast(int, manifest["run_attempt"]), cast(str, manifest["source_sha"])))
    build, validation = candidate_fuzz_receipts(policy, "rc", receipts)
    verify_required_build_receipts(build, policy)
    rc.require(manifest.get("build_receipts") == [
        {"name": value["name"], "sha256": value["sha256"]} for value in build
    ], "RC build receipt evidence differs")
    if "fuzzing" in policy:
        rc.require(manifest.get("validation_receipts") == [
            {"name": value["name"], "sha256": value["sha256"]} for value in validation
        ], "RC validation receipt evidence differs")
    rc.require(verify_declared_artifacts(directory, policy, plan) == manifest.get("package_versions"),
               "RC package metadata differs")
    if policy.get("sign_releases"):
        # Authenticate with the retained source policy, not a newer driver.
        if __package__:
            from .release_signing import verify
        else:
            from release_signing import verify
        verify(directory, policy, cast(str, manifest["source_sha"]))
    else:
        rc.verify_required_signatures(directory, gh.repo, cast(str, manifest["source_sha"]))


def _recheck_rc_after_read(gh: rc.GitHub, manifest: dict[str, object], info: dict[str, object],
                           source_policy: dict[str, object], tag: str,
                           initial: tuple) -> None:
    """Revalidate mutable run evidence and the snapshot before returning bytes."""
    latest = cast(dict[str, object], gh.api(f"actions/runs/{manifest['run_id']}"))
    rc.require(latest.get("id") == manifest["run_id"], "RC source run identity changed")
    rc.validate_validation_run(gh, latest, cast(dict[str, object], source_policy["data"]), "rc")
    record_source_absences(
        manifest["run_id"],
        rc.validate_run(gh, latest, info, cast(str, manifest["source_sha"]),
                        cast(int, manifest["run_attempt"]), completed=True),
    )
    rc.require(
        rc.snapshot_identity(rc.release_snapshot(gh, tag))
        == rc.snapshot_identity(initial),
        "RC changed during verification",
    )


# Keep source, workflow and byte verification together at the trust boundary.
# pylint: disable-next=too-many-locals
def _read_verified_rc(
    gh: rc.GitHub, tag: object, info: dict[str, object],
    current_run: dict[str, object] | None, stage: Path | None,
) -> tuple[dict[str, object], bytes, dict[str, object]]:
    """Verify the exact accepted RC source, immutable evidence and payload bytes."""
    tag, initial, ref, assets, manifests, raw, manifest = _read_rc_manifest(gh, tag)
    source_policy = _require_rc_policy(gh, manifest, current_run)
    _require_rc_source_run(gh, manifest, ref, info, source_policy, current_run)
    expected = _require_rc_inventory(gh, manifest, raw, assets, manifests)
    if stage is not None:
        rc.require(stage.is_dir() and not stage.is_symlink() and not any(stage.iterdir()),
                   "RC staging must be an empty owned directory")
    # The dispatch wrapper must keep accepting RC receipts from before producer
    # identities were introduced. Only the new read-only resolver revalidates
    # their complete semantic contract; the wrapper streams authenticated bytes.
    retained = stage is not None or (current_run is None and bool(manifest.get("version_plan")))
    with (nullcontext(str(stage)) if stage is not None else
          tempfile.TemporaryDirectory(prefix="verified-rc-")) as temp:
        directory = Path(temp)
        _download_rc_payloads(gh, assets, expected, retained, directory)
        if current_run is None and manifest.get("version_plan"):
            _verify_rc_receipts(gh, directory, manifest, cast(dict[str, object], source_policy["data"]))
    _recheck_rc_after_read(gh, manifest, info, source_policy, tag, initial)
    return manifest, raw, {
        "tag": tag,
        "manifest_sha256": rc.digest(raw),
        "source_sha": cast(str, manifest["source_sha"]),
        "run_id": manifest["run_id"],
        "run_attempt": manifest["run_attempt"],
    }

def read_verified_rc(
    gh: rc.GitHub, tag: object, info: dict[str, object] | None = None,
    *, stage: Path | None = None,
) -> tuple[dict[str, object], bytes, dict[str, object]]:
    """Authenticate a full retained RC without inventing a dispatch/current run.

    An optional empty caller-owned stage retains every RC payload, including
    receipts omitted by compact distributions. Without it temporary bytes expire.
    """
    return _read_verified_rc(gh, tag, info or rc.repository_info(gh), None, stage)


def verified_rc(
    gh: rc.GitHub, tag: object, info: dict[str, object], current_run: dict[str, object]
) -> tuple[dict[str, object], dict[str, object]]:
    """Keep dispatch-only separation/fuzz checks and the legacy parent schema."""
    manifest, _, proof = _read_verified_rc(gh, tag, info, current_run, None)
    return manifest, {key: value for key, value in proof.items() if key != "run_attempt"}


# Keep the outer stable release and authenticated retained RC in one read scope.
# pylint: disable-next=too-many-locals
def read_verified_distribution(
    gh: rc.GitHub, tag: str, raw: bytes, info: dict[str, object] | None = None,
    *, stage: Path | None = None,
) -> tuple[dict[str, object], bytes, dict[str, object]]:
    """Resolve a compact stable envelope and verify its exact shipped bytes."""
    # Legacy generated consumers need not import this optional module.
    # pylint: disable-next=import-outside-toplevel
    if __package__:
        from .release_distribution import parse_distribution, verify_distribution
    else:
        from release_distribution import parse_distribution, verify_distribution

    compact = parse_distribution(raw, gh.repo, tag)
    rc.require(not rc.RELEASE_SIGNATURES_REQUIRED,
               "Compact stable cannot omit full-inventory signature evidence")
    info = info or rc.repository_info(gh)
    pointer = compact["rc_evidence"]
    original = rc.release_snapshot(gh, pointer["tag"])
    manifest, candidate_raw, proof = read_verified_rc(gh, pointer["tag"], info)
    rc.require(not cast(dict[str, object], cast(dict[str, object], manifest["source_policy"])["data"]).get("sign_releases"),
               "Compact stable cannot omit full-inventory signature evidence")
    verify_distribution(compact, manifest, candidate_raw)
    plan = cast(dict[str, object], manifest["version_plan"])
    policy = cast(dict[str, object], manifest["source_policy"])
    source, run_id = cast(str, manifest["source_sha"]), cast(int, manifest["run_id"])
    candidate_tag = cast(str, manifest["tag"])
    verify_scheduled_reuse(gh, info, policy, plan, run_id, candidate_tag)
    initial = published_plan_snapshot(gh, tag, source, False)
    expected = {item["name"]: item for item in compact["assets"]}
    declarations = {**expected, rc.MANIFEST: {"size": len(raw), "sha256": rc.digest(raw)}}
    inventory = {asset["name"]: asset for asset in initial[2]}
    rc.require(set(inventory) == set(declarations), "Compact stable asset inventory mismatch")
    rc.require(all(asset.get("size") == declarations[name]["size"]
                   and _asset_digest_metadata_matches(asset, declarations[name]["sha256"])
                   for name, asset in inventory.items()), "Compact stable asset metadata mismatch")
    if stage is not None:
        rc.require(stage.is_dir() and not stage.is_symlink() and not any(stage.iterdir()),
                   "Stable staging must be an empty owned directory")
    with (nullcontext(str(stage)) if stage is not None else
          tempfile.TemporaryDirectory(prefix="verified-distribution-")) as temporary:
        directory = Path(temporary)
        budget = rc.DownloadBudget(
            sum(item["size"] for item in expected.values()) + len(raw)
        )
        manifest_identity = {"size": len(raw), "sha256": rc.digest(raw)}
        with tempfile.TemporaryDirectory(prefix="verified-distribution-manifest-") as manifest_temp:
            manifest_path = Path(manifest_temp) / rc.MANIFEST
            observed_manifest = rc.download_asset(
                gh, inventory[rc.MANIFEST]["id"], manifest_path,
                expected=cast(rc.AssetIdentity, manifest_identity), budget=budget,
            )
            rc.require(observed_manifest == manifest_identity
                       and manifest_path.read_bytes() == raw,
                       "Compact stable manifest changed from its caller-supplied bytes")
        for name, item in expected.items():
            identity = rc.download_asset(
                gh, inventory[name]["id"], directory / name,
                expected=cast(rc.AssetIdentity, {key: item[key] for key in ("size", "sha256")}), budget=budget,
            )
            rc.require(identity == {key: item[key] for key in ("size", "sha256")},
                       "Compact stable payload changed")
        verify_scheduled_reuse(gh, info, policy, plan, run_id, candidate_tag)
        rc.require(rc.snapshot_identity(original) == rc.snapshot_identity(
            rc.release_snapshot(gh, pointer["tag"])), "Retained RC changed during stable transfer")
        rc.require(rc.snapshot_identity(initial) == rc.snapshot_identity(
            published_plan_snapshot(gh, tag, source, False)),
            "Compact stable release changed during transfer")
    return manifest, candidate_raw, proof


def event_inputs() -> dict[str, object]:
    """Read dispatch inputs from the runner-provided event payload."""
    event = rc.parse_json(
        Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes(), "workflow event"
    )
    rc.require(isinstance(event, dict), "Workflow event must be a JSON object")
    inputs = cast(dict[str, object], event).get("inputs")
    if inputs is None:
        return {}
    rc.require(isinstance(inputs, dict), "Workflow inputs must be a JSON object")
    return cast(dict[str, object], inputs)


# Keep integrity checks and mismatch accumulation together at the trust boundary.
# pylint: disable-next=too-many-locals
def verify_final_toolchains(
    gh: rc.GitHub, candidate: dict[str, object], receipts: list[dict[str, object]]
) -> None:
    """Reject exact toolchain drift after checking every platform receipt's bytes."""
    _, _, assets = rc.release_snapshot(gh, cast(str, candidate["tag"]))
    inventory = {item["name"]: item for item in assets}
    expected = {
        cast(str, item["name"]): item
        for item in cast(list[dict[str, object]], candidate.get("build_receipts", []))
    }
    rc.require(
        set(expected) == {item["name"] for item in receipts},
        "Final platform receipt inventory differs from RC",
    )
    differences: list[str] = []
    fields = platforms = 0
    for current in sorted(receipts, key=lambda item: cast(str, item["name"])):
        name = cast(str, current["name"])
        rc.require(name in inventory, "RC platform receipt is missing")
        raw = gh.binary(
            f"releases/assets/{rc.positive(inventory[name]['id'], 'receipt asset ID')}"
        )
        rc.require(
            rc.digest(raw) == expected[name]["sha256"], "RC toolchain receipt changed"
        )
        try:
            original = rc.parse_json(raw, "RC toolchain receipt")
        except rc.ReleaseError:
            # Duplicate JSON keys can contain arbitrary text; do not echo them.
            raise rc.ReleaseError("Invalid JSON in RC toolchain receipt") from None
        rc.require(
            isinstance(original, dict) and isinstance(current.get("inputs"), dict),
            "Invalid toolchain receipt object",
        )
        before = cast(dict[str, object], original).get("toolchain")
        after = cast(dict[str, object], current["inputs"]).get("toolchain")
        # This exact equality remains the acceptance predicate. Diagnostics must
        # never normalize, drop or otherwise reinterpret receipt fields.
        if before == after:
            continue
        platforms += 1
        for path, change in toolchain_changes(before, after):
            fields += 1
            if len(differences) < MAX_TOOLCHAIN_DIAGNOSTICS:
                differences.append(f"  {diagnostic_label(name)}: {path}: {change}")
    if platforms:
        omitted = fields - len(differences)
        if omitted:
            differences.append(
                f"  {omitted} further field differences omitted (log limit)"
            )
        raise rc.ReleaseError(
            f"Build toolchain differs from accepted RC: {platforms} platform receipt(s), "
            f"{fields} field difference(s).\n"
            + "\n".join(differences)
            + "\nValues are withheld; inspect the verified RC/final receipts. "
            "Floating runner image rollouts can give successive jobs different "
            "ImageVersion values. Investigate runner/toolchain availability before "
            "another RC/final cycle; a new RC alone does not guarantee matching inputs. "
            "Exact equality is still required for publication."
        )


def _asset_digest_metadata_matches(asset: dict[str, object], expected: str) -> bool:
    """Accept omitted API digests only when the caller verifies downloaded bytes."""
    actual = asset.get("digest")
    return actual is None or actual == "sha256:" + expected


def published_plan_snapshot(
    gh: rc.GitHub, tag: str, source: str, prerelease: bool
) -> tuple[dict[str, object], dict[str, object], list[dict[str, object]]]:
    """Read a published versioned package without downloading its payloads."""
    ref = cast(dict[str, object], gh.api(f"git/ref/tags/{tag}"))
    release = cast(dict[str, object], gh.api(f"releases/tags/{tag}"))
    rc.require(
        ref.get("ref") == f"refs/tags/{tag}"
        and cast(dict[str, object], ref.get("object", {})).get("type") == "commit"
        and cast(dict[str, object], ref.get("object", {})).get("sha") == source,
        "Qualified release tag/source mismatch",
    )
    rc.require(
        release.get("tag_name") == tag
        and release.get("draft") is False
        and release.get("prerelease") is prerelease,
        "Qualified release is not published",
    )
    assets = gh.pages(f"releases/{rc.positive(release.get('id'), 'release ID')}/assets")
    names = [asset.get("name") for asset in assets]
    rc.require(
        all(isinstance(name, str) and rc.NAME_RE.fullmatch(name) for name in names)
        and len(names) == len({cast(str, name).casefold() for name in names})
        and all(asset.get("state") == "uploaded" for asset in assets),
        "Qualified release has invalid or incomplete assets",
    )
    return ref, release, assets


def _read_scheduled_manifest_before_snapshot(
    gh: rc.GitHub, tag: str,
) -> tuple[bytes, int, int]:
    """Read the digestless manifest by its inventoried immutable asset ID."""
    # A digestless manifest has to be read on both sides of the checked asset
    # inventory. Discover its immutable asset ID first, then capture the
    # authoritative tag/source/asset snapshot after the first body read.
    release_before = cast(dict[str, object], gh.api(f"releases/tags/{tag}"))
    release_id_before = rc.positive(release_before.get("id"), "release ID")
    assets_before = gh.pages(f"releases/{release_id_before}/assets")
    manifests_before = [asset for asset in assets_before if asset.get("name") == rc.MANIFEST]
    rc.require(
        len(manifests_before) == 1
        and manifests_before[0].get("state") == "uploaded"
        and type(manifests_before[0].get("size")) is int
        and 0 < cast(int, manifests_before[0]["size"]) <= 2_000_000,
        "Qualified manifest inventory is invalid",
    )
    manifest_asset_id = rc.positive(manifests_before[0].get("id"), "manifest ID")
    manifest_size = cast(int, manifests_before[0]["size"])
    raw = gh.binary(f"releases/assets/{manifest_asset_id}")
    rc.require(len(raw) == manifest_size, "Qualified manifest size changed during read")
    return raw, manifest_asset_id, manifest_size


def _validate_scheduled_reuse_run(
    gh: rc.GitHub,
    info: dict[str, object],
    snapshot: dict[str, object],
    plan: dict[str, object],
    source_run_id: int,
    attempt: int,
) -> None:
    """Bind retained bytes to the exact completed source run and successful gates."""
    direct = plan.get("direct") is True
    source_run = cast(dict[str, object], gh.api(f"actions/runs/{source_run_id}"))
    rc.validate_validation_run(
        gh, source_run, cast(dict[str, object], snapshot["data"]),
        cast(str, plan["channel"]), direct=direct,
    )
    rc.require(source_run.get("id") == source_run_id, "Qualified run ID mismatch")
    rc.validate_run(
        gh, source_run, info, cast(str, plan["source_sha"]), attempt,
        completed=True, gate=False,
    )
    jobs = gh.pages(f"actions/runs/{source_run_id}/attempts/{attempt}/jobs", "jobs")
    required = (("Release gate",),) if direct else (
        ("Release gate",), ("CI gate", "checks / CI gate")
    )
    for names in required:
        gates = [job for job in jobs if job.get("name") in names]
        rc.require(
            len(gates) == 1
            and gates[0].get("status") == "completed"
            and gates[0].get("conclusion") == "success"
            and gates[0].get("head_sha") == cast(str, plan["source_sha"]),
            "Qualified run has no successful CI and Release gates",
        )


# Keep all evidence comparisons together at this read-only reuse boundary.
# pylint: disable-next=too-many-locals,too-many-arguments,too-many-positional-arguments
def verify_scheduled_reuse(
    gh: rc.GitHub,
    info: dict[str, object],
    snapshot: dict[str, object],
    plan: dict[str, object],
    source_run_id: int,
    tag: str,
) -> None:
    """Require retained immutable evidence and matching published asset metadata."""
    raw, manifest_asset_id, manifest_size = _read_scheduled_manifest_before_snapshot(gh, tag)

    initial = published_plan_snapshot(
        gh, tag, cast(str, plan["source_sha"]), tag != f"v{plan['base_version']}"
    )
    snapshot_identity = rc.snapshot_identity(initial)
    inventory = {asset["name"]: asset for asset in initial[2]}
    asset = inventory[rc.MANIFEST]
    rc.require(cast(int, asset["size"]) <= 2_000_000, "Qualified manifest is too large")
    rc.require(
        rc.positive(asset["id"], "manifest ID") == manifest_asset_id
        and asset["size"] == manifest_size,
        "Qualified manifest asset changed during inventory read",
    )
    manifest_identity: rc.AssetIdentity = {"size": len(raw), "sha256": rc.digest(raw)}
    with tempfile.TemporaryDirectory(prefix="scheduled-manifest-readback-") as temporary:
        manifest_path = Path(temporary) / rc.MANIFEST
        observed_manifest = rc.download_asset(
            gh, manifest_asset_id, manifest_path,
            expected=manifest_identity,
            budget=rc.DownloadBudget(manifest_identity["size"]),
        )
        rc.require(
            observed_manifest == manifest_identity and manifest_path.read_bytes() == raw,
            "Qualified manifest changed from its pre-snapshot bytes",
        )
    manifest = rc.parse_json(raw, "qualified manifest")
    if isinstance(manifest, dict) and type(manifest.get("schema")) is int and manifest["schema"] == 2:
        candidate, _, _ = read_verified_distribution(gh, tag, raw, info)
        rc.require(candidate["version_plan"] == plan and candidate["source_policy"] == snapshot
                   and candidate["run_id"] == source_run_id,
                   "Compact stable differs from its qualified RC plan")
        _validate_scheduled_reuse_run(
            gh, info, snapshot, plan, source_run_id,
            rc.positive(candidate.get("run_attempt"), "qualified run attempt"),
        )
        return
    rc.require(
        isinstance(manifest, dict)
        and isinstance(manifest.get("schema"), int)
        and not isinstance(manifest["schema"], bool)
        and manifest["schema"] == 1
        and manifest.get("repository") == gh.repo
        and manifest.get("source_sha") == cast(str, plan["source_sha"])
        and manifest.get("version") == cast(str, plan["base_version"])
        and manifest.get("channel") == plan["channel"]
        and manifest.get("tag") == cast(str, plan["tag"])
        and manifest.get("version_plan") == plan
        and manifest.get("plan_sha256") == version_plan.plan_digest(plan)
        and manifest.get("source_policy") == snapshot
        and manifest.get("workflow_path") == rc.WORKFLOW
        and manifest.get("run_id") == source_run_id,
        "Qualified manifest differs from its source and durable plan",
    )
    manifest = cast(dict[str, object], manifest)
    rc.validate_validation_manifest(manifest)
    expected = manifest.get("assets")
    rc.require(isinstance(expected, list) and expected, "Qualified payloads missing")
    expected = cast(list[dict[str, object]], expected)
    declarations = {cast(str, entry["name"]): entry for entry in expected}
    rc.require(
        len(declarations) == len(expected)
        and set(inventory) == set(declarations) | {rc.MANIFEST},
        "Qualified asset inventory mismatch",
    )
    declarations[rc.MANIFEST] = {"size": len(raw), "sha256": rc.digest(raw)}
    rc.require(
        all(
            inventory[name].get("size") == entry["size"]
            and _asset_digest_metadata_matches(inventory[name], cast(str, entry["sha256"]))
            for name, entry in declarations.items()
        ),
        "Qualified asset metadata mismatch",
    )
    attempt = rc.positive(manifest.get("run_attempt"), "qualified run attempt")
    _validate_scheduled_reuse_run(gh, info, snapshot, plan, source_run_id, attempt)
    rc.verify_evidence(gh, manifest, raw)
    undigested_payloads = [
        (name, entry) for name, entry in declarations.items()
        if name != rc.MANIFEST and inventory[name].get("digest") is None
    ]
    if undigested_payloads:
        with tempfile.TemporaryDirectory(prefix="scheduled-release-verify-") as temporary:
            directory = Path(temporary)
            budget = rc.DownloadBudget(sum(cast(int, entry["size"]) for _, entry in undigested_payloads))
            for name, entry in undigested_payloads:
                downloaded_identity = rc.download_asset(
                    gh, inventory[name]["id"], directory / name,
                    expected=cast(rc.AssetIdentity, {key: entry[key] for key in ("size", "sha256")}),
                    budget=budget,
                )
                rc.require(downloaded_identity == {key: entry[key] for key in ("size", "sha256")},
                           "Undigested qualified payload differs from its manifest")
    # Evidence and payload reads can take long enough for a new workflow attempt
    # to start. Recheck regardless of asset digest metadata before accepting reuse.
    _validate_scheduled_reuse_run(gh, info, snapshot, plan, source_run_id, attempt)
    current = published_plan_snapshot(
        gh, tag, cast(str, plan["source_sha"]), tag != f"v{plan['base_version']}"
    )
    rc.require(
        rc.snapshot_identity(current) == snapshot_identity,
        "Qualified release changed during verification",
    )


def scheduled_reuse(
    gh: rc.GitHub,
    info: dict[str, object],
    run: dict[str, object],
    snapshot: dict[str, object],
    base: str,
    *, source_sha: str | None = None,
) -> str:
    """Prove a publication while guarding the current run against main movement."""
    source_sha = source_sha or cast(str, run["head_sha"])
    head_path = "git/ref/heads/" + quote(cast(str, info["default_branch"]), safe="")
    if cast(
        dict[str, object], cast(dict[str, object], gh.api(head_path)).get("object", {})
    ).get("sha") != cast(str, run["head_sha"]):
        return ""
    ledger, _ = read_state(gh)
    records = [
        (rc.positive(key, "reserved run"), record["plan"])
        for key, record in ledger["plans"].items()
        if record["plan"]["source_sha"] == source_sha
        and record["plan"]["base_version"] == base
        and record["plan"]["policy_sha256"]
        == version_plan.policy_digest(snapshot["data"])
        and record["plan"]["channel"] in {"beta", "rc", "stable"}
    ]
    # Bound remote probes even when a source has many abandoned reservations.
    for source_run_id, plan in sorted(
        records, key=lambda item: cast(int, item[1]["build_number"]), reverse=True
    )[:10]:
        tags = [cast(str, plan["tag"])]
        if plan["channel"] == "rc" and plan["promotion"] == "promote-bytes":
            tags.append(f"v{base}")
        for tag in tags:
            try:
                verify_scheduled_reuse(gh, info, snapshot, plan, source_run_id, tag)
            except (rc.ReleaseError, ValueError, KeyError, TypeError):
                # Missing, expired or unprovable releases never authorize a skip.
                continue
            if cast(
                dict[str, object],
                cast(dict[str, object], gh.api(head_path)).get("object", {}),
            ).get("sha") == cast(str, run["head_sha"]):
                return tag
            return ""
    return ""


MAX_DIFF_COMMITS = 50
MAX_DIFF_FILES = 100
DIFF_TEXT_LIMIT = 200


def _diff_text(value: object, limit: int = DIFF_TEXT_LIMIT) -> str:
    """Keep one diff field on one bounded Markdown-safe line."""
    text = " ".join(str(value or "").split()).replace("`", "'")
    return text[:limit] + ("..." if len(text) > limit else "")


def previous_stable_release(
    gh: rc.GitHub, current_tag: str,
) -> str | None:
    """Return the most recent published stable release tag before this one."""
    candidates: list[tuple[str, tuple[int, ...], str]] = []
    for release in gh.pages("releases"):
        if not isinstance(release, dict):
            continue
        tag = release.get("tag_name")
        if not isinstance(tag, str) or tag == current_tag:
            continue
        if release.get("draft") is not False or release.get("prerelease") is not False:
            continue
        if not re.fullmatch("v" + rc.VERSION_PATTERN, tag, re.ASCII):
            continue
        version = tuple(int(part) for part in tag[1:].split("."))
        stamp = (
            release.get("published_at")
            or release.get("created_at")
            or release.get("updated_at")
            or ""
        )
        candidates.append((str(stamp), version, tag))
    if not candidates:
        return None
    return max(candidates)[2]


def direct_diff(gh: rc.GitHub, source_sha: str, current_tag: str) -> str:
    """Render the bounded commit and file diff since the previous stable release."""
    previous = previous_stable_release(gh, current_tag)
    if previous is None:
        return "No previous stable release; this is the first stable release."
    comparison = cast(
        dict[str, object],
        gh.api(f"compare/{quote(previous, safe='')}...{quote(source_sha, safe='')}"),
    )
    rc.require(isinstance(comparison, dict), "Compare response must be an object")
    status = comparison.get("status")
    rc.require(
        status in {"ahead", "identical"},
        f"Direct stable requires previous stable {previous} to be an ancestor of {source_sha}",
    )
    commits = comparison.get("commits")
    files = comparison.get("files")
    if status == "identical":
        commits = [] if commits is None else commits
        files = [] if files is None else files
    rc.require(isinstance(commits, list), "Compare response is missing commits")
    rc.require(isinstance(files, list), "Compare response is missing files")
    lines = [f"Diff since previous stable `{previous}`:"]
    lines.append(f"Commits ({len(commits)}):")
    if not commits:
        lines.append("- none")
    for item in commits[:MAX_DIFF_COMMITS]:
        if not isinstance(item, dict):
            continue
        sha = str(item.get("sha") or "")
        commit = item.get("commit") if isinstance(item.get("commit"), dict) else {}
        message = str(commit.get("message") or "").splitlines()
        lines.append(
            f"- `{sha[:12]}` {_diff_text(message[0] if message else '')}"
        )
    if len(commits) > MAX_DIFF_COMMITS:
        lines.append(f"- ... and {len(commits) - MAX_DIFF_COMMITS} more commits")
    lines.append(f"Changed files ({len(files)}):")
    if not files:
        lines.append("- none")
    for item in files[:MAX_DIFF_FILES]:
        if not isinstance(item, dict):
            continue
        filename = _diff_text(item.get("filename") or "")
        previous_name = item.get("previous_filename")
        if isinstance(previous_name, str) and previous_name:
            filename = _diff_text(previous_name) + " -> " + filename
        status_text = _diff_text(item.get("status") or "changed", 20)
        additions = item.get("additions")
        deletions = item.get("deletions")
        counts = (
            f" (+{additions}/-{deletions})"
            if isinstance(additions, int) and isinstance(deletions, int)
            else ""
        )
        lines.append(f"- {status_text} `{filename}`{counts}")
    if len(files) > MAX_DIFF_FILES:
        lines.append(f"- ... and {len(files) - MAX_DIFF_FILES} more files")
    return "\n".join(lines)


def direct_summary(version: str, bypassed: str, diff: str) -> str:
    """The run summary section for a direct stable preparation."""
    return f"### Direct stable v{version}\n\n{bypassed}\n\n{diff}\n"


def write_direct_summary(text: str) -> None:
    """Append the direct stable summary and print it for the run log."""
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with Path(summary).open("a", encoding="utf-8") as handle:
                handle.write("\n" + text)
        except OSError:
            pass
    print(text)


def candidate_provenance(
    repository: str, channel: str, source_sha: str, run_id: int,
    parent_tag: str | None, *, direct: bool = False, bypassed: str = "",
    diff: str = "",
) -> str:
    """Render the exact known publication text before any version reservation."""
    if direct:
        description = (
            "Direct stable build; no release candidate, fuzz campaign or validation "
            "checks were run."
        )
    elif parent_tag:
        description = f"Final build from accepted {parent_tag}; new verified package bytes."
    else:
        description = f"{channel} candidate with a version fixed before compilation."
    text = (
        description + f"\n\nSource: `{source_sha}`\n\n"
        f"Validation: https://github.com/{repository}/actions/runs/{run_id}\n\n"
        f"See `{rc.MANIFEST}` for package hashes and version input evidence."
    )
    if direct:
        if bypassed:
            text += (
                "\n\n" + bypassed + "\n\nDirect stable bypassed the release "
                "candidate, fuzz campaign and validation checks; the release gate "
                "recorded the skipped validation legs above."
            )
        if diff:
            text += "\n\n" + diff
    unevaluated = recorded_unevaluated()
    if unevaluated:
        # A release that publishes with a leg no runner was placed on names it in the
        # record it publishes, so nobody reads this artefact as fully checked.
        text += ("\n\n" + unevaluated + "\n\nThose legs never ran - no runner was "
                 "assigned and no step started - so this release states what it did not "
                 "check rather than counting them as passed.")
    source = recorded_source_absences()
    if source:
        # The chain this release promoted had jobs nobody was placed on, which GitHub
        # reports as a failed run even though every gate in it succeeded.
        text += ("\n\n" + source + "\n\nThose jobs never ran - no runner was "
                 "assigned and no step started - so the promoted chain states which "
                 "parts of it were not evaluated.")
    return text


def recorded_unevaluated() -> str:
    """The validation legs no runner was placed on, as the gate exported them."""
    return str(os.environ.get("UNELEVALUATED_LEGS") or "").strip()


def recorded_source_absences() -> str:
    """The source-run jobs nobody was placed on, as `prepare` exported them."""
    return str(os.environ.get("SOURCE_UNEVALUATED_JOBS") or "").strip()


def recorded_bypassed() -> str:
    """The validation legs the gate recorded as bypassed for a direct stable."""
    return str(os.environ.get("BYPASSED_LEGS") or "").strip()


def record_source_absences(run_id: object, absent: tuple[str, ...]) -> str:
    """Name the source-run jobs nobody was placed on, where `prepare` and the body read it.

    `prepare` states the count in its summary and exports it as
    `source_unevaluated` (and `SOURCE_UNEVALUATED_JOBS`), and the publisher adds the
    same line beside the gate's to the body of the release it promotes.
    """
    if not absent:
        return ""
    line = (f"source run {int(cast(int, run_id))} published with {len(absent)} "
            "unevaluated job(s): " + ", ".join(absent))
    for name in absent:
        print("unevaluated source job: " + name +
              " never got a runner and ran no step")
    print(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with Path(summary).open("a", encoding="utf-8") as handle:
                handle.write("\n" + line + "\n")
        except OSError:
            pass
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        try:
            with Path(output).open("a", encoding="utf-8") as handle:
                handle.write("source_unevaluated=" + line + "\n")
        except OSError:
            pass
    environment = os.environ.get("GITHUB_ENV")
    if environment:
        try:
            with Path(environment).open("a", encoding="utf-8") as handle:
                handle.write("SOURCE_UNEVALUATED_JOBS=" + line + "\n")
        except OSError:
            pass
    return line


def automatic_test_push(
    gh: rc.GitHub, info: dict[str, object], run: dict[str, object],
    snapshot: dict[str, object], base: str,
) -> dict[str, object] | None:
    """Skip only after proving the exact predecessor was already fully delivered."""
    policy = cast(dict[str, object], snapshot["data"])
    selected = cast(dict[str, object], policy.get("change_scope", {})).get("automatic_release_test_paths")
    if os.environ.get("GITHUB_EVENT_NAME") != "push" or not selected:
        return None
    if __package__:
        from . import release_push_scope  # pylint: disable=import-outside-toplevel
    else:
        import release_push_scope  # pylint: disable=import-outside-toplevel
    admission = release_push_scope.current_push(Path.cwd(), selected, info["default_branch"])
    if not admission["test_only"] or admission["after"] != run["head_sha"]:
        return None
    try:
        tag = scheduled_reuse(gh, info, run, snapshot, base, source_sha=admission["before"])
    except (rc.ReleaseError, ValueError, KeyError, TypeError, OSError):
        # An unavailable/expired/pending proof must not suppress delivery.
        return None
    if not tag:
        return None
    admission.update(status="test-only-already-published", published_tag=tag)
    Path(".release-push-admission.json").write_bytes(rc.json_bytes(admission))
    return {"channel": "beta", "version": base, "build": "false",
            "plan_artifact": "", "status": admission["status"]}


def _release_channel(inputs: dict[str, object], kind: object) -> str:
    """Resolve the release channel, requiring explicit dispatch enablement."""
    channel: object
    if kind == "schedule":
        channel = "nightly"
    elif kind == "push":
        channel = "beta"
    else:
        channel = inputs.get("channel")
    rc.require(
        channel in {"nightly", "beta", "rc", "stable"}, "Invalid release channel"
    )
    channel = cast(str, channel)
    if kind == "workflow_dispatch" and channel != "nightly":
        rc.require(
            os.environ.get("PUBLICATION_ENABLED") == "true",
            "Release channels are not enabled",
        )
    return channel


def _superseded_beta(gh: rc.GitHub, info: dict[str, object], run: dict[str, object],
                     channel: str, kind: object) -> dict[str, object] | None:
    """Return a proven queued replacement, or None for a normal release attempt."""
    if not (kind == "push" and channel == "beta"):
        return None
    # Only a proven queued replacement may avoid a full cycle. Treat any
    # unproven or unavailable detector result as a normal release attempt.
    try:
        superseded = rc.superseded_candidate(gh, info, run, channel)
    except (rc.ReleaseError, ValueError, KeyError, TypeError, OSError):
        return None
    if not superseded:
        return None
    return {
        **superseded,
        "channel": channel,
        "version": "",
        "build": "false",
        "plan_artifact": "",
    }


def _policy_promotion(policy: dict[str, object]) -> object:
    """Return the checkout policy's review-promotion mode."""
    return cast(dict[str, object], policy["versioning"])["promotion"]


def _candidate_promotion(candidate: dict[str, object]) -> object:
    """Return the retained candidate source policy's promotion mode."""
    return cast(
        dict[str, object],
        cast(
            dict[str, object],
            cast(dict[str, object], candidate["source_policy"])["data"],
        ).get("versioning", {}),
    ).get("promotion")


def _stable_base(gh: rc.GitHub, policy: dict[str, object], inputs: dict[str, object],
                 info: dict[str, object], run: dict[str, object]):
    """Validate a promoted or rebuilt stable candidate.

    Returns the base version, the accepted parent and an early promotion result.
    """
    rc.require_reviewers(gh)
    candidate, parent = verified_rc(gh, inputs.get("rc_tag"), info, run)
    base = cast(str, candidate["version"])
    if _policy_promotion(policy) == "promote-bytes":
        rc.require(
            _candidate_promotion(candidate) != "final-build",
            "A final-build RC cannot be promoted unchanged",
        )
        return base, parent, {
            "channel": "stable",
            "version": base,
            "build": "false",
            "plan_artifact": "",
        }
    rc.require(
        candidate["source_sha"] == cast(str, run["head_sha"]),
        "Final build requires the accepted RC at current HEAD; "
        "create a new RC after source/recipe changes",
    )
    candidate_plan = candidate.get("version_plan")
    rc.require(
        candidate_plan
        and cast(dict[str, object], candidate_plan).get("promotion")
        == "final-build",
        "Final build requires an RC created under the same versioned policy",
    )
    version_plan.validate_plan(candidate_plan, policy, cast(str, run["head_sha"]))
    return base, parent, None


def _base_and_parent(gh: rc.GitHub, policy: dict[str, object], inputs: dict[str, object],
                     info: dict[str, object], run: dict[str, object], channel: str,
                     direct: bool = False):
    """Resolve the base version and optional accepted parent for one channel."""
    if channel == "stable":
        if direct:
            rc.require_reviewers(gh)
            return client.resolve_version(
                policy, cast(str, inputs.get("version", ""))
            ), None, None
        return _stable_base(gh, policy, inputs, info, run)
    return client.resolve_version(policy, cast(str, inputs.get("version", ""))), None, None


def check_plan_base(root: Path, policy: dict[str, object], base: str) -> None:
    """Prove the plan's base version is the one this checkout is allowed to build.

    A single-source tree carries placeholders in every declared input, so the
    committed fields cannot equal the plan; the authored file is the one place
    that can, and it is what the stamp writes from.
    """
    if version_state.state_file(policy) is None:
        version_plan.check_base_versions(root, policy, base)
        return
    rc.require(
        version_state.read_authored(root, policy) == base,
        "The authored version and the plan base disagree",
    )


def prepare(args: argparse.Namespace) -> dict[str, object]:
    """Freeze one durable plan before any platform build consumes version files."""
    inputs = event_inputs()
    kind = os.environ.get("GITHUB_EVENT_NAME")
    channel = _release_channel(inputs, kind)
    value = inputs.get("direct", False)
    if isinstance(value, bool):
        direct = value
    else:
        rc.require(value in {"true", "false"}, "direct must be a boolean")
        direct = value == "true"
    rc.require(not direct or channel == "stable", "Direct stable requires the stable channel")
    rc.require(not direct or not inputs.get("rc_tag"), "Direct stable does not accept an RC tag")
    gh = StateGitHub(args.repo)
    info, run, snapshot = context(gh, channel)
    policy = cast(dict[str, object], snapshot["data"])
    rc.require(
        not policy.get("release_blockers"), "Release policy has unresolved blockers"
    )
    rc.require(
        not inputs.get("expected_sha")
        or inputs["expected_sha"] == cast(str, run["head_sha"]),
        "Default branch changed since dispatch; refresh and retry",
    )
    superseded = _superseded_beta(gh, info, run, channel, kind)
    if superseded is not None:
        return superseded
    if direct:
        base, parent, early = _base_and_parent(
            gh, policy, inputs, info, run, channel, direct
        )
    else:
        base, parent, early = _base_and_parent(gh, policy, inputs, info, run, channel)
    if early is not None:
        return early
    check_plan_base(Path.cwd(), policy, base)
    if admitted := automatic_test_push(gh, info, run, snapshot, base):
        return admitted
    closed = rc.closed_push_cycle(gh, base, cast(str, kind))
    if closed:
        return closed
    if channel in {"beta", "rc", "stable"}:
        rc.ensure_absent(gh, f"v{base}")
    bypassed = ""
    diff = ""
    if direct:
        bypassed = unevaluated_legs.bypassed_line(
            gh.repo, release_validation.bypassed_legs(policy)
        )
        diff = direct_diff(gh, cast(str, run["head_sha"]), f"v{base}")
    if policy.get("release_notes") is not None:
        # Every channel selects the base-version section; do not allocate a
        # sequence or build number merely to discover unpublishable notes.
        # The publisher independently validates the same source again.
        provenance = candidate_provenance(
            gh.repo, channel, cast(str, run["head_sha"]), cast(int, run["id"]),
            cast(str, parent["tag"]) if parent else None,
            **({"direct": True, "bypassed": bypassed, "diff": diff} if direct else {}),
        )
        rc.release_notes(
            gh, f"v{base}", cast(str, run["head_sha"]),
            provenance + create_marker(gh.repo, run, "0" * 64, "0" * 64),
        )
    plan = reserve_plan(
        gh,
        policy,
        base,
        channel,
        cast(str, run["head_sha"]),
        cast(int, run["id"]),
        cast(int, run["run_attempt"]),
        datetime.now(timezone.utc),
        parent,
        **({"direct": True} if direct else {}),
    )
    PLAN.write_bytes(rc.json_bytes(plan))
    if direct:
        write_direct_summary(direct_summary(base, bypassed, diff))
    return {
        "channel": channel,
        "version": base,
        "build": "true",
        "plan_artifact": f"release-plan-{run['id']}-{run['run_attempt']}",
        "direct": "true" if direct else "false",
        "bypassed": bypassed,
    }


def verify_candidate_fuzz_report(
    stage: Path, policy: dict[str, object], plan: dict[str, object],
    run: dict[str, object], repository: str,
) -> None:
    """Require source-bound mutation evidence before checking an RC's receipts."""
    if "fuzzing" not in policy or plan["channel"] != "rc":
        return
    if __package__:
        from .release_fuzz import verify_report
    else:
        from release_fuzz import verify_report

    verify_report(stage, Path.cwd(), repository, cast(str, plan["source_sha"]),
                  cast(int, run["id"]), cast(int, run["run_attempt"]))


def candidate_fuzz_receipts(
    policy: dict[str, object], channel: str, receipts: list[dict[str, object]],
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Separate validation evidence only for an opted-in RC."""
    if "fuzzing" not in policy or channel != "rc":
        return receipts, []
    if __package__:
        from .release_fuzz import split_receipts
    else:
        from release_fuzz import split_receipts

    return split_receipts(receipts)


def fuzz_manifest_fields(
    policy: dict[str, object], channel: str,
    validation_receipts: list[dict[str, object]],
) -> dict[str, object]:
    """Record the selected fuzz policy and authenticated validation receipts."""
    if "fuzzing" not in policy:
        return {}
    if __package__:
        from .release_fuzz import profile
    else:
        from release_fuzz import profile

    return {
        "fuzzing_profile": profile(policy, channel),
        "validation_receipts": [
            {"name": value["name"], "sha256": value["sha256"]}
            for value in validation_receipts
        ],
    }


# Keep the immutable evidence and final public mutation in the same operation.
# pylint: disable-next=too-many-locals
def _stable_publish_parent(gh: rc.GitHub, plan: dict[str, object], channel: str,
                          info: dict[str, object], run: dict[str, object]):
    """Require an accepted final-build RC for a stable publication."""
    if channel != "stable":
        return None, None
    if plan.get("direct") is True:
        rc.require_reviewers(gh)
        return None, None
    rc.require(
        plan["promotion"] == "final-build",
        "Stable build must explicitly select final-build",
    )
    rc.require_reviewers(gh)
    candidate, parent = verified_rc(gh, event_inputs().get("rc_tag"), info, run)
    rc.require(
        candidate["source_sha"] == cast(str, plan["source_sha"])
        and candidate["version"] == cast(str, plan["base_version"]),
        "Final build differs from the accepted RC source/base",
    )
    rc.require(
        cast(dict[str, object], candidate.get("version_plan", {})).get("promotion")
        == "final-build",
        "Accepted RC does not permit a final rebuild",
    )
    return parent, candidate


def _verify_publish_inputs(gh: rc.GitHub, policy: dict[str, object],
                           plan: dict[str, object], run: dict[str, object], channel: str,
                           assets_dir: Path, stage: Path, parent: dict[str, object] | None,
                           candidate: dict[str, object] | None):
    """Stage and verify every artifact, receipt and required signature exactly once."""
    assets = rc.stage_assets(assets_dir, stage)
    verify_candidate_fuzz_report(stage, policy, plan, run, gh.repo)
    receipts = verify_receipts(stage, plan, assets, policy, producer_identity(
        gh.repo, cast(int, run["id"]), cast(int, run["run_attempt"]),
        cast(str, run["head_sha"]),
    ))
    receipts, validation_receipts = candidate_fuzz_receipts(policy, channel, receipts)
    verify_required_build_receipts(receipts, policy)
    rc.verify_required_signatures(stage, gh.repo, cast(str, plan["source_sha"]))
    if parent:
        verify_final_toolchains(gh, candidate, receipts)
    package_versions = verify_declared_artifacts(stage, policy, plan)
    return assets, receipts, validation_receipts, package_versions


def _release_manifest(info: dict[str, object], plan: dict[str, object], channel: str,
                      snapshot: dict[str, object], run: dict[str, object],
                      assets: object, receipts: list[dict[str, object]],
                      validation_receipts: list[dict[str, object]],
                      package_versions: object, parent: dict[str, object] | None
                      ) -> dict[str, object]:
    """Compose the published manifest from verified evidence only."""
    manifest: dict[str, object] = {
        "schema": 1,
        "repository": info["full_name"],
        "version": cast(str, plan["base_version"]),
        "channel": channel,
        "tag": cast(str, plan["tag"]),
        "source_sha": cast(str, plan["source_sha"]),
        "source_policy": snapshot,
        "workflow_path": rc.WORKFLOW,
        "run_id": cast(int, run["id"]),
        "run_attempt": cast(int, run["run_attempt"]),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "assets": assets,
        "version_plan": plan,
        "plan_sha256": version_plan.plan_digest(plan),
        "build_receipts": [
            {"name": value["name"], "sha256": value["sha256"]} for value in receipts
        ],
        "package_versions": package_versions,
    }
    if parent:
        manifest["derived_from_rc"] = parent
    selected_profile = rc.validation_profile(cast(dict[str, object], snapshot["data"]), channel)
    if selected_profile is not None:
        manifest["validation_profile"] = selected_profile
    manifest.update(fuzz_manifest_fields(cast(dict[str, object], snapshot["data"]),
                                         channel, validation_receipts))
    return manifest


def _scheduled_reuse_result(gh: rc.GitHub, info: dict[str, object],
                            run: dict[str, object], snapshot: dict[str, object],
                            plan: dict[str, object], channel: str):
    """Return a proven same-input nightly reuse result, or None."""
    if not (channel == "nightly" and run["event"] == "schedule"):
        return None
    reused = scheduled_reuse(
        gh, info, run, snapshot, cast(str, plan["base_version"])
    )
    if not reused:
        return None
    return {
        "status": "reused",
        "tag": reused,
        "reason": (
            "Qualified same-input release; fresh nightly checks and builds passed"
        ),
    }


def _reserve_publish(gh: rc.GitHub, plan: dict[str, object], channel: str,
                     info: dict[str, object], run: dict[str, object]):
    """Verify the accepted parent and reserve the exact version before staging."""
    parent, candidate = _stable_publish_parent(gh, plan, channel, info, run)
    verify_reservation(gh, plan, cast(int, run["id"]), parent)
    rc.ensure_absent(gh, cast(str, plan["tag"]))
    if channel in {"beta", "rc"}:
        rc.ensure_absent(gh, f"v{plan['base_version']}")
    return parent, candidate, rc.superseded_candidate(gh, info, run, channel)


def _require_source_snapshot(automatic: bool, source_ref: tuple[str, object],
                             info: dict[str, object], run: dict[str, object]) -> None:
    """Require the captured default-branch ref to still name this release commit."""
    if not automatic:
        return
    captured = source_ref[1]
    rc.require(
        isinstance(captured, dict)
        and captured.get("ref") == f"refs/heads/{info['default_branch']}"
        and isinstance(captured.get("object"), dict)
        and cast(dict[str, object], captured["object"]).get("type") == "commit"
        and cast(dict[str, object], captured["object"]).get("sha") == run["head_sha"],
        "Default branch moved before source snapshot",
    )


def publish_versioned(args: argparse.Namespace) -> dict[str, object]:
    """Publish a fixed tag only after source, receipts and optional final acceptance pass."""
    plan = version_plan.validate_plan(json.loads(PLAN.read_text(encoding="utf-8")))
    channel = cast(str, plan["channel"])
    direct = plan.get("direct") is True
    gh = StateGitHub(args.repo)
    execution_proof: list[rc.ExecutionJobProof] = []
    info, run, snapshot = context(
        gh, channel, gate=True, execution_proof=execution_proof, direct=direct
    )
    policy = cast(dict[str, object], snapshot["data"])
    version_plan.validate_plan(plan, policy, cast(str, run["head_sha"]))
    bypassed = ""
    diff = ""
    if direct:
        bypassed = recorded_bypassed()
        expected_bypassed = unevaluated_legs.bypassed_line(
            gh.repo, release_validation.bypassed_legs(policy)
        )
        rc.require(
            bypassed == expected_bypassed,
            "Direct stable bypassed-leg record differs from policy",
        )
        diff = direct_diff(gh, cast(str, plan["source_sha"]), cast(str, plan["tag"]))
    parent, candidate, superseded = _reserve_publish(gh, plan, channel, info, run)
    if superseded:
        return superseded
    with tempfile.TemporaryDirectory(prefix="release-versioned-") as temp:
        stage = Path(temp)
        assets, receipts, validation_receipts, package_versions = _verify_publish_inputs(
            gh, policy, plan, run, channel, Path(args.assets), stage, parent, candidate,
        )
        manifest = _release_manifest(info, plan, channel, snapshot, run, assets, receipts,
                                     validation_receipts, package_versions, parent)
        content = rc.json_bytes(manifest)
        (stage / rc.MANIFEST).write_bytes(content)
        # Recheck immediately before the first public release mutation.
        verify_reservation(gh, plan, cast(int, run["id"]), parent)
        if channel == "stable":
            rc.require_reviewers(gh)
        superseded = rc.superseded_candidate(gh, info, run, channel)
        if superseded:
            return superseded
        rc.check_workflow_publication(gh, cast(str, plan["source_sha"]))
        reused = _scheduled_reuse_result(gh, info, run, snapshot, plan, channel)
        if reused is not None:
            return reused
        provenance = candidate_provenance(
            gh.repo, channel, cast(str, plan["source_sha"]), cast(int, run["id"]),
            cast(str, parent["tag"]) if parent else None,
            **({"direct": True, "bypassed": bypassed, "diff": diff} if direct else {}),
        )
        body = rc.release_notes(
            gh,
            cast(str, plan["tag"]),
            cast(str, plan["source_sha"]),
            provenance + create_marker(
                gh.repo, run, version_plan.plan_digest(plan), secrets.token_hex(32)
            ),
        )
        rc.EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
        rc.EVIDENCE.write_bytes(content)
        source_path = f"git/ref/heads/{quote(cast(str, info['default_branch']), safe='')}"
        source_ref = (source_path, gh.api(source_path))
        automatic = (run["event"], channel) in {("push", "beta"), ("schedule", "nightly")}
        _require_source_snapshot(automatic, source_ref, info, run)

        def confirm_automatic_source() -> None:
            rc.require(rc.repository_info(gh)["default_branch"] == info["default_branch"],
                       "Automatic publication default branch changed; draft left unpublished")
            rc.require(gh.api(source_path) == source_ref[1],
                       "Automatic publication default source changed; draft left unpublished")

        def confirm_publisher_execution() -> None:
            # Preserve the original local proof; never trust a proof inferred
            # from a newer or different publisher job.
            current = gh.api(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}")
            current_run = rc.require_active_attempt(current, run)
            if not execution_proof:
                rc.require(current_run.get("status") == "in_progress",
                           "Publisher run has not reached in_progress")
            rc.require(rc.release_gate_ready(
                gh, cast(int, run["id"]), cast(str, run["head_sha"]),
                cast(int, run["run_attempt"]),
                publisher_proof=execution_proof[0] if execution_proof else None,
                publisher_run=current_run,
            ), "Release gate is no longer ready before publication")

        def confirm_before_publish() -> None:
            # This full validation runs before _publish_prepared's final tag
            # read; it may inspect publisher jobs and automatic source state.
            confirm_publisher_execution()
            if automatic:
                confirm_automatic_source()

        def confirm_final_publisher_attempt() -> None:
            # The final boundary shares a short deadline with the tag GET.
            # Recheck the exact attempt, default branch identity and captured
            # source ref after the final tag read and before public PATCH. Do
            # not add aggregate/jobs reads at this boundary.
            current = gh.api(
                f"actions/runs/{run['id']}/attempts/{run['run_attempt']}"
            )
            rc.require_active_attempt(current, run)
            if automatic:
                rc.require(
                    rc.repository_info(gh)["default_branch"] == info["default_branch"],
                    "Automatic publication default branch changed; draft left unpublished",
                )
                rc.require(
                    gh.api(source_path) == source_ref[1],
                    "Automatic publication default source changed; draft left unpublished",
                )

        # Execution admission may be minutes old after downloads and signatures.
        # Recheck immediately before the first persistent ledger mutation.
        confirm_publisher_execution()
        consumed = begin_publication(gh, plan, cast(int, run["id"]), parent)
        confirm_create = create_confirmation(
            run, source_ref, consumed, execution_proof[0] if execution_proof else None
        )
        result = rc._publish_prepared(  # pylint: disable=protected-access
            gh,
            cast(str, plan["tag"]),
            cast(str, plan["source_sha"]),
            stage,
            channel != "stable",
            body,
            confirm_create=confirm_create,
            confirm_publish=confirm_before_publish,
            confirm_final_publish=confirm_final_publisher_attempt,
        )
    return {
        "status": "published",
        "tag": cast(str, plan["tag"]),
        "release_url": result["html_url"],
        "manifest_path": str(rc.EVIDENCE),
    }


def main() -> None:
    """Prepare a frozen plan or publish its verified build artifacts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "publish"])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--assets", default=".release-assets")
    args = parser.parse_args()
    try:
        rc.emit_result(
            prepare(args) if args.command == "prepare" else publish_versioned(args)
        )
    except (rc.ReleaseError, ValueError, OSError, KeyError, TypeError) as error:
        print(f"release-versioned: {error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
