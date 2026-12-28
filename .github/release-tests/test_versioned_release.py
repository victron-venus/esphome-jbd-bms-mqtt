# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Offline integration contracts for allocation, real file overlays and publication."""

# Fixture byte layouts and descriptive test names are intentional; cleanup uses unittest.
# pylint: disable=missing-function-docstring,missing-class-docstring,line-too-long,consider-using-with
# Keep candidate byte verification beside the final-build lifecycle regressions.
# pylint: disable=too-many-lines
# Imports follow the vendored script path setup.
# pylint: disable=wrong-import-position

import argparse
import base64
import copy
import io
import json
import os

# Subprocess calls below use argument vectors with shell=False.
import subprocess  # nosec B404
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import prepare_version
import release_state as state
import release_push_scope
import release_versioned as lifecycle
import test_release_control as legacy_tests
import version_plan as versions
import version_receipt as receipt

# The legacy contract suite loads the script through importlib, while lifecycle
# modules import it normally. Bind the fake to the same exception/module identity.
REPO = legacy_tests.REPO
SHA = legacy_tests.SHA
rc = legacy_tests.rc
state.rc = rc
lifecycle.rc = rc


def policy(profile="final-build"):
    return {
        "repository": REPO,
        "mode": "release",
        "default_branch": "main",
        "version_file": "version",
        "validation_workflows": ["ci.yml"],
        "versioning": {
            "schema": 1,
            "promotion": profile,
            "build_number_floor": 50,
            "files": [{"path": "version", "format": "text", "value": "package"}],
        },
    }


class LedgerGitHub(legacy_tests.FakeGitHub):  # pylint: disable=too-many-instance-attributes
    """Model GitHub's atomic file update, independently from release mutations."""

    def __init__(self):
        super().__init__()
        self.ledger = None
        self.ledger_sha = None
        self.branch = False
        self.conflict = False
        self.ledger_writes = []
        self.evidence_by_run = {}
        self.evidence_archives = {}
        self.jobs_by_run = {}
        self.compare = None
        self.compare_paths = []

    def create_release_once(self, body):
        """The in-memory API models the normal successful create response."""
        return self.api("releases", "POST", body)

    def api(self, path, method="GET", body=None):
        rc.GitHub._check_request(path, method, body, "json")
        if path.startswith("compare/"):
            self.compare_paths.append(path)
            source = path.removeprefix("compare/").split("...", 1)[0]
            if self.compare is not None and source.startswith("v"):
                return copy.deepcopy(self.compare)
            return {"status": "ahead", "merge_base_commit": {"sha": source}}
        if path == state.REF_PATH:
            if not self.branch:
                raise rc.GitHubError("HTTP 404", True)
            return {"ref": "refs/heads/" + state.BRANCH, "object": {"sha": SHA}}
        if path == state.READ_PATH:
            if self.ledger is None:
                raise rc.GitHubError("HTTP 404", True)
            return {
                "type": "file",
                "encoding": "base64",
                "sha": self.ledger_sha,
                "content": base64.b64encode(rc.json_bytes(self.ledger)).decode(),
            }
        if (
            path == "git/refs"
            and method == "POST"
            and body["ref"] == "refs/heads/" + state.BRANCH
        ):
            if self.branch:
                raise rc.GitHubError("HTTP 422")
            self.branch = True
            return {"ref": body["ref"]}
        if path == state.WRITE_PATH and method == "PUT":
            if self.conflict or body.get("sha") != self.ledger_sha:
                raise rc.GitHubError("HTTP 409 conflicting ledger write")
            self.ledger = json.loads(base64.b64decode(body["content"]))
            self.ledger_sha = rc.digest(rc.json_bytes(self.ledger))[:40]
            self.ledger_writes.append(copy.deepcopy(self.ledger))
            return {"content": {"sha": self.ledger_sha}}
        return super().api(path, method, body)

    def save_completed_evidence(self, raw):
        """Freeze real manifest bytes under the actual completed source run."""
        manifest = json.loads(raw)
        run_id = manifest["run_id"]
        archive_id = 1000 + run_id
        zipped = io.BytesIO()
        with zipfile.ZipFile(zipped, "w") as archive:
            archive.writestr(rc.MANIFEST, raw)
        content = zipped.getvalue()
        self.evidence_archives[archive_id] = content
        self.evidence_by_run[run_id] = [
            {
                "id": archive_id,
                "name": "release-evidence",
                "expired": False,
                "digest": "sha256:" + rc.digest(content),
                "workflow_run": {"id": run_id, "head_sha": manifest["source_sha"]},
            }
        ]
        self.runs[run_id].update(status="completed", conclusion="success")

    def pages(self, path, field=None):
        if path.startswith("actions/runs/") and path.endswith("/jobs"):
            run_id = int(path.split("/")[2])
            if run_id in self.jobs_by_run:
                return copy.deepcopy(self.jobs_by_run[run_id])
        if path.startswith("actions/runs/") and path.endswith("/artifacts"):
            run_id = int(path.split("/")[2])
            if run_id in self.evidence_by_run:
                return copy.deepcopy(self.evidence_by_run[run_id])
        return super().pages(path, field)

    def binary(self, path):
        if path.startswith("actions/artifacts/") and path.endswith("/zip"):
            archive_id = int(path.split("/")[2])
            if archive_id in self.evidence_archives:
                return self.evidence_archives[archive_id]
        return super().binary(path)


class DownloadingGitHub(legacy_tests.FakeGitHub):
    """Model downloads updating telemetry before the final candidate snapshot."""

    def __init__(self, mutation=None):
        super().__init__()
        self.mutation = mutation
        self.downloads = []
        for asset in self.assets[10]:
            asset.update(
                download_count=0,
                digest="sha256:" + rc.digest(self.files[asset["id"]]),
                url=f"https://api.github.com/repos/{REPO}/releases/assets/{asset['id']}",
                browser_download_url=(
                    f"https://github.com/{REPO}/releases/download/"
                    f"{legacy_tests.RC_TAG}/{asset['name']}"
                ),
                updated_at="2026-09-12T01:00:00Z",
                extra_metadata={"download_count": 0},
            )

    def binary(self, path):
        data = super().binary(path)
        if path.startswith("releases/assets/"):
            asset = next(
                item
                for item in self.assets[10]
                if item["id"] == int(path.split("/")[-1])
            )
            asset["download_count"] += 1
            self.downloads.append(asset["name"])
        return data

    def api(self, path, method="GET", body=None):
        if (
            path.startswith("git/ref/tags/")
            and self.snapshot_reads == 1
            and self.mutation
        ):
            self.mutation(self)
            self.mutation = None
        return super().api(path, method, body)


class CandidateDownloadTests(unittest.TestCase):
    """Exercise the real RC gate while the asset GETs change remote metadata."""

    def verify(self, gh):
        return lifecycle.verified_rc(gh, legacy_tests.RC_TAG, gh.info, gh.runs[99])

    def test_own_downloads_do_not_invalidate_unchanged_candidate(self):
        gh = DownloadingGitHub()
        manifest, parent = self.verify(gh)
        self.assertEqual(manifest, legacy_tests.manifest())
        self.assertEqual(parent["source_sha"], SHA)
        self.assertEqual(gh.downloads, [rc.MANIFEST, "package.tar.gz"])
        self.assertEqual([asset["download_count"] for asset in gh.assets[10]], [1, 1])
        self.assertEqual(gh.writes, [])

    def test_candidate_payload_uses_the_shared_bounded_asset_supervisor(self):
        gh = DownloadingGitHub()
        download = rc.download_asset
        asset_ids = []

        def observe_download(client, asset_id, *args, **kwargs):
            asset_ids.append(asset_id)
            return download(client, asset_id, *args, **kwargs)

        with patch.object(rc, "download_asset", side_effect=observe_download):
            manifest, _parent = self.verify(gh)

        self.assertEqual(manifest, legacy_tests.manifest())
        self.assertEqual(asset_ids, [20])
        self.assertEqual(gh.downloads, [rc.MANIFEST, "package.tar.gz"])

    def test_candidate_supervisor_failure_aborts_verification_before_writes(self):
        gh = DownloadingGitHub()
        denied = rc.ProcessCleanupError(
            "Asset supervisor inherited pipes did not reach EOF before cleanup deadline",
        )

        with (
            patch.object(rc, "download_asset", side_effect=denied),
            self.assertRaises(rc.ProcessCleanupError) as raised,
        ):
            self.verify(gh)

        self.assertIs(raised.exception, denied)
        self.assertEqual(gh.writes, [])
        self.assertEqual(gh.downloads, [rc.MANIFEST])

    def test_payloads_use_streaming_and_only_one_private_staged_file(self):
        gh = legacy_tests.FakeGitHub()
        candidate = legacy_tests.manifest()
        gh.files[22] = b"another verified payload"
        candidate["assets"].append(
            {
                "name": "second.zip",
                "size": len(gh.files[22]),
                "sha256": rc.digest(gh.files[22]),
            }
        )
        gh.files[21] = rc.json_bytes(candidate)
        gh.assets[10][1]["size"] = len(gh.files[21])
        gh.assets[10].append(
            {
                "id": 22,
                "name": "second.zip",
                "size": len(gh.files[22]),
                "state": "uploaded",
            }
        )
        gh.set_evidence(gh.files[21])
        binary = gh.binary
        staged = []

        def metadata_only(path):
            self.assertNotIn(path, {"releases/assets/20", "releases/assets/22"})
            return binary(path)

        def stream(path, output):
            destination = Path(output.name)
            self.assertEqual(list(destination.parent.iterdir()), [destination])
            output.write(gh.files[int(path.split("/")[-1])])
            staged.append(destination)

        with (
            patch.object(gh, "binary", side_effect=metadata_only),
            patch.object(gh, "download_asset", side_effect=stream) as download,
        ):
            manifest, _ = self.verify(gh)
        self.assertEqual(manifest, candidate)
        self.assertEqual(download.call_count, 2)
        self.assertEqual(len(staged), 2)
        self.assertTrue(all(not path.exists() for path in staged))
        self.assertTrue(all(not path.parent.exists() for path in staged))
        self.assertEqual(gh.writes, [])

    def test_streamed_corruption_and_truncation_reject_before_acceptance(self):
        def corrupt(mutate, source, paths, path, output):
            paths.append(Path(output.name))
            output.write(mutate(source.binary(path)))

        for change in (
            lambda data: b"x" * len(data),
            lambda data: data[:-1],
            lambda data: data + b"extra",
        ):
            gh = legacy_tests.FakeGitHub()
            staged = []

            with (
                patch.object(
                    gh,
                    "download_asset",
                    side_effect=partial(corrupt, change, gh, staged),
                ),
                self.assertRaises(rc.ReleaseError),
            ):
                self.verify(gh)
            self.assertEqual(len(staged), 1)
            self.assertFalse(staged[0].parent.exists())
            self.assertEqual(gh.snapshot_reads, 1)
            self.assertEqual(gh.writes, [])

    def test_interrupted_stream_never_accepts_or_leaves_private_payload(self):
        def fail(download_error, paths, _path, output):
            paths.append(Path(output.name))
            output.write(b"incomplete")
            raise download_error

        for error in (
            rc.GitHubError("HTTP 500"),
            rc.GitHubError("asset download exceeded 900 seconds"),
            KeyboardInterrupt(),
        ):
            with self.subTest(error=str(error)):
                gh = legacy_tests.FakeGitHub()
                staged = []

                with (
                    patch.object(
                        gh, "download_asset", side_effect=partial(fail, error, staged)
                    ),
                    self.assertRaises(type(error)),
                ):
                    self.verify(gh)
                self.assertEqual(len(staged), 1)
                self.assertFalse(staged[0].parent.exists())
                self.assertEqual(gh.snapshot_reads, 1)
                self.assertEqual(gh.writes, [])

    def test_asset_mutation_during_downloads_still_rejects_candidate(self):
        for field, value in {
            "id": 999,
            "digest": "sha256:" + "0" * 64,
            "size": 999,
            "state": "new",
            "name": "changed.tar.gz",
            "url": "https://api.github.com/changed",
            "browser_download_url": "https://github.com/changed",
            "updated_at": "2026-09-12T02:00:00Z",
            # Unknown fields, including nested counters, remain part of identity.
            "extra_metadata": {"download_count": 1},
        }.items():
            with self.subTest(field=field):

                def change(candidate, key=field, new=value):
                    candidate.assets[10][0][key] = new

                gh = DownloadingGitHub(change)
                with self.assertRaises(rc.ReleaseError):
                    self.verify(gh)
                self.assertEqual(gh.downloads, [rc.MANIFEST, "package.tar.gz"])
                self.assertEqual(gh.writes, [])

    def test_release_and_tag_changes_during_downloads_still_reject_candidate(self):
        def replace_release(gh):
            gh.releases[10]["id"] = 11
            gh.assets[11] = gh.assets[10]

        changes = {
            "release.updated_at": lambda gh: gh.releases[10].update(
                updated_at="2026-09-12T02:00:00Z"
            ),
            "release.target_commitish": lambda gh: gh.releases[10].update(
                target_commitish="b" * 40
            ),
            "release.id": replace_release,
            "release.tag_name": lambda gh: gh.releases[10].update(
                tag_name="v1.2.3-rc.3"
            ),
            "release.draft": lambda gh: gh.releases[10].update(draft=True),
            "release.prerelease": lambda gh: gh.releases[10].update(prerelease=False),
            "tag.commit": lambda gh: gh.refs[legacy_tests.RC_TAG]["object"].update(
                sha="b" * 40
            ),
            "tag.type": lambda gh: gh.refs[legacy_tests.RC_TAG]["object"].update(
                type="tag"
            ),
            "asset.removal": lambda gh: gh.assets[10].pop(),
            "asset.addition": lambda gh: gh.assets[10].append(
                dict(gh.assets[10][0], id=100, name="unexpected.zip")
            ),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                gh = DownloadingGitHub(change)
                with self.assertRaises(rc.ReleaseError):
                    self.verify(gh)
                self.assertEqual(gh.downloads, [rc.MANIFEST, "package.tar.gz"])
                self.assertEqual(gh.writes, [])


class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.gh = LedgerGitHub()
        self.policy = policy()
        self.now = datetime(2026, 9, 13, tzinfo=timezone.utc)

    def reserve(self, run_id=99, channel="beta", attempt=1):
        return state.reserve_plan(
            self.gh, self.policy, "1.2.3", channel, SHA, run_id, attempt, self.now
        )

    def test_retry_uses_same_plan_without_another_write(self):
        first = self.reserve()
        self.assertEqual(first["build_number"], 51)
        self.assertEqual(first["tag"], "v1.2.3-beta.1")
        self.assertEqual(self.reserve(attempt=2), first)
        self.assertEqual(len(self.gh.ledger_writes), 1)
        self.assertEqual(self.reserve(100)["tag"], "v1.2.3-beta.2")

    def test_retry_cannot_change_policy_or_channel(self):
        self.reserve()
        with self.assertRaises(rc.ReleaseError):
            self.reserve(channel="rc")
        self.policy["versioning"]["build_number_floor"] = 100
        with self.assertRaises(ValueError):
            self.reserve()

    def test_cas_conflict_does_not_silently_reassign_or_publish(self):
        self.gh.conflict = True
        with self.assertRaisesRegex(rc.GitHubError, "409"):
            self.reserve()
        self.assertEqual(self.gh.ledger_writes, [])
        self.assertEqual(self.gh.writes, [])

    def test_abandoned_build_reservations_are_not_reused(self):
        first = self.reserve()
        second = self.reserve(100)
        self.assertGreater(second["build_number"], first["build_number"])
        self.assertNotEqual(second["tag"], first["tag"])

    def test_delayed_build_cannot_publish_after_newer_number(self):
        first = self.reserve()
        second = self.reserve(100)
        self.gh.releases[50] = {"tag_name": second["tag"], "draft": False}
        with self.assertRaisesRegex(rc.ReleaseError, "newer build number"):
            state.verify_reservation(self.gh, first, 99)

    def test_plan_tampering_fails_reservation(self):
        plan = self.reserve()
        plan["build_number"] += 1
        with self.assertRaisesRegex(rc.ReleaseError, "reservation differs"):
            state.verify_reservation(self.gh, plan, 99)

    def test_byte_promotion_ignores_selected_rc_but_rejects_newer_published_build(self):
        self.policy = policy("promote-bytes")
        candidate = self.reserve(channel="rc")
        self.gh.releases[50] = {"tag_name": candidate["tag"], "draft": False}
        state.verify_promotion_order(self.gh, candidate)
        later = self.reserve(run_id=100)
        self.gh.releases[51] = {"tag_name": later["tag"], "draft": True}
        state.verify_promotion_order(self.gh, candidate)
        self.gh.releases[51]["draft"] = False
        with self.assertRaisesRegex(rc.ReleaseError, "newer native build"):
            state.verify_promotion_order(self.gh, candidate)
        self.assertEqual(self.gh.writes, [])

    def test_byte_promotion_requires_unique_exact_reservation(self):
        self.policy = policy("promote-bytes")
        candidate = self.reserve(channel="rc")
        self.gh.releases[50] = {"tag_name": candidate["tag"], "draft": False}
        self.gh.ledger["plans"].clear()
        with self.assertRaisesRegex(rc.ReleaseError, "unique durable"):
            state.verify_promotion_order(self.gh, candidate)

    def test_branch_creation_and_cas_requests_use_real_narrow_client(self):
        client = state.StateGitHub(REPO)
        responses = [legacy_tests.http_response(stdout=b'{"ref":"refs/heads/release-version-state"}')]
        ledger_response = legacy_tests.http_response(
            stdout=b'{"content":{"sha":"' + SHA.encode() + b'"}}'
        )
        with (
            patch.object(sys.modules["release_control"], "run_process", side_effect=responses) as run,
            patch.object(state.subprocess, "run", return_value=ledger_response) as ledger_run,
        ):
            client.api(
                "git/refs", "POST", {"ref": "refs/heads/" + state.BRANCH, "sha": SHA}
            )
            state.write_state(client, {"schema": 1, "counter": 0, "plans": {}}, None)
        self.assertEqual(run.call_args_list[0].args[0][-1], f"repos/{REPO}/git/refs")
        self.assertEqual(ledger_run.call_count, 1)
        expected_ledger = {"schema": 1, "counter": 0, "plans": {}}
        expected_body = {
            "branch": state.BRANCH,
            "message": "Reserve release version plan",
            "content": base64.b64encode(rc.json_bytes(expected_ledger)).decode(),
        }
        self.assertEqual(ledger_run.call_args.kwargs["input"], rc.json_bytes(expected_body))
        with (
            patch.object(state.subprocess, "run") as run,
            self.assertRaisesRegex(rc.ReleaseError, "branch mismatch"),
        ):
            client.api(state.WRITE_PATH, "PUT", {"branch": "main", "content": "bad"})
        run.assert_not_called()


class ToolchainTests(unittest.TestCase):
    def test_receipt_records_actual_available_tool_version_output(self):
        def available(name):
            return "/installed/rustc" if name == "rustc" else None

        response = subprocess.CompletedProcess(
            [], 0, "rustc 1.90.0 (recorded compiler)\n"
        )
        with (
            patch.object(receipt.shutil, "which", side_effect=available),
            patch.object(receipt.subprocess, "run", return_value=response) as execute,
        ):
            result = receipt.capture_toolchain()
        self.assertEqual(result["rustc"], "rustc 1.90.0 (recorded compiler)")
        self.assertEqual(result["python"], sys.version.split()[0])
        execute.assert_called_once_with(
            ["/installed/rustc", "--version"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )

    def test_installed_tool_with_empty_version_output_cannot_be_attested(self):
        with (
            patch.object(receipt.shutil, "which", return_value="/installed/compiler"),
            patch.object(
                receipt.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, ""),
            ),
            self.assertRaisesRegex(ValueError, "Invalid toolchain version output"),
        ):
            receipt.capture_toolchain()


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        # This synthetic fixture intentionally has no detached OCI contract.
        import release_provenance
        self.enterContext(patch.object(release_provenance, "REQUIRED_PAIRS", ()))
        self.enterContext(
            patch.object(
                receipt,
                "capture_toolchain",
                return_value={
                    "python": "3.12.8",
                    "platform": "linux",
                    "rustc": "rustc 1.90.0",
                },
            )
        )
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "version").write_text("1.2.3\n")
        self.policy = policy()
        self.plan = versions.create_plan("1.2.3", "beta", 1, SHA, self.policy, 51)
        self.plan_path = self.root / ".release-plan.json"
        self.plan_path.write_bytes(rc.json_bytes(self.plan))
        evidence = versions.sync_versions(self.root, self.policy, self.plan)
        self.inputs_path = self.root / ".release-inputs.json"
        self.inputs_path.write_bytes(
            rc.json_bytes(
                {
                    "schema": 1,
                    "source_sha": SHA,
                    "plan_sha256": versions.plan_digest(self.plan),
                    "files": evidence,
                    "effective_inputs_sha256": versions.effective_inputs_digest(
                        evidence
                    ),
                }
            )
        )
        self.assets = self.root / "assets"
        self.assets.mkdir()
        (self.assets / "app.bin").write_bytes(
            b"real package " + (self.root / "version").read_bytes()
        )

    def create(self):
        return receipt.create_receipt(
            self.plan_path,
            self.inputs_path,
            self.assets,
            self.assets / "release-inputs-linux.json",
        )

    def staged(self):
        return [
            {
                "name": path.name,
                "size": path.stat().st_size,
                "sha256": rc.digest(path.read_bytes()),
            }
            for path in self.assets.iterdir()
        ]

    def test_overlay_receipt_binds_exact_payload_and_inputs(self):
        self.create()
        verified = receipt.verify_receipts(
            self.assets, self.plan, self.staged(), self.policy
        )
        self.assertEqual(len(verified), 1)
        self.assertEqual((self.root / "version").read_text(), "1.2.3-beta.1\n")

    def test_changed_or_extra_payload_is_rejected(self):
        self.create()
        original = (self.assets / "app.bin").read_bytes()
        (self.assets / "app.bin").write_bytes(b"different binary")
        staged = self.staged()
        with self.assertRaisesRegex(ValueError, "does not match"):
            receipt.verify_receipts(self.assets, self.plan, staged)
        (self.assets / "app.bin").write_bytes(original)
        (self.assets / "uncovered.bin").write_bytes(b"missing evidence")
        staged = self.staged()
        with self.assertRaisesRegex(ValueError, "payloads lack version input evidence"):
            receipt.verify_receipts(self.assets, self.plan, staged)

    def test_other_plan_or_partial_input_inventory_is_rejected(self):
        self.create()
        other = versions.create_plan("1.2.3", "beta", 2, SHA, self.policy, 52)
        staged = self.staged()
        with self.assertRaisesRegex(ValueError, "different release plan"):
            receipt.verify_receipts(self.assets, other, staged)
        altered = copy.deepcopy(self.policy)
        altered["versioning"]["files"].append({"path": "missing", "format": "text"})
        staged = self.staged()
        with self.assertRaisesRegex(ValueError, "every declared"):
            receipt.verify_receipts(self.assets, self.plan, staged, altered)

    def test_symlink_or_empty_assets_never_get_receipt(self):
        (self.assets / "app.bin").unlink()
        with self.assertRaisesRegex(ValueError, "empty"):
            self.create()
        (self.assets / "link").symlink_to(self.root / "version")
        with self.assertRaisesRegex(ValueError, "regular file"):
            self.create()


class LifecycleTests(unittest.TestCase):  # pylint: disable=too-many-public-methods
    def setUp(self):
        # This synthetic fixture intentionally has no detached OCI contract.
        import release_provenance
        self.enterContext(patch.object(release_provenance, "REQUIRED_PAIRS", ()))
        self.enterContext(
            patch.object(
                receipt,
                "capture_toolchain",
                return_value={
                    "python": "3.12.8",
                    "platform": "linux",
                    "rustc": "rustc 1.90.0",
                },
            )
        )
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        old = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old)
        self.policy = policy()
        (self.root / ".release-policy.json").write_bytes(rc.json_bytes(self.policy))
        (self.root / "version").write_text("1.2.3\n")
        event = self.root / "event.json"
        event.write_text(
            json.dumps({"inputs": {"channel": "beta", "expected_sha": SHA}})
        )
        self.gh = LedgerGitHub()
        self.gh.source_policies[SHA] = self.policy
        self.args = argparse.Namespace(repo=REPO, assets=".release-assets")
        patches = [
            patch.object(lifecycle, "StateGitHub", return_value=self.gh),
            patch.object(lifecycle.client, "ROOT", self.root),
            patch.object(lifecycle.rc, "checked_out_sha", return_value=SHA),
            patch.dict(
                os.environ,
                {
                    "GITHUB_ACTIONS": "true",
                    "GITHUB_REPOSITORY": REPO,
                    "GITHUB_RUN_ID": "99",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_REF": "refs/heads/main",
                    "GITHUB_WORKFLOW_REF": f"{REPO}/{rc.WORKFLOW}@refs/heads/main",
                    "GITHUB_EVENT_NAME": "workflow_dispatch",
                    "GITHUB_EVENT_PATH": str(event),
                    "PUBLICATION_ENABLED": "true",
                },
            ),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def start_run(self, channel, run_id, rc_tag=None, direct=False):
        """Model an isolated fresh checkout and one manual workflow request."""
        self.gh.runs[run_id] = legacy_tests.run(run_id, completed=False)
        os.environ["GITHUB_RUN_ID"] = str(run_id)
        inputs = {"channel": channel, "expected_sha": SHA}
        if rc_tag:
            inputs["rc_tag"] = rc_tag
        if direct:
            inputs["direct"] = True
        Path(os.environ["GITHUB_EVENT_PATH"]).write_text(
            json.dumps({"inputs": inputs}), encoding="utf-8"
        )
        (self.root / "version").write_text("1.2.3\n")
        self.args.assets = str(self.root / f"assets-{run_id}")

    def test_create_readback_rechecks_local_job_even_when_run_is_in_progress(self):
        publisher_run = legacy_tests.run(99, completed=False)
        publisher_run["run_started_at"] = "2026-11-01T00:00:00Z"
        proof = rc.ExecutionJobProof(700, 800, 900, "runner-example")
        terminal_job = {
            "id": 700, "run_id": 99, "run_attempt": 1, "head_sha": SHA,
            "check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/800",
            "runner_id": 900, "runner_name": "runner-example",
            "status": "completed", "conclusion": "cancelled",
            "completed_at": "2026-11-01T00:05:00Z",
        }
        consumed = b"ledger"
        source_path = "git/ref/heads/main"
        source_ref = (source_path, {"ref": "refs/heads/main", "object": {"sha": SHA}})
        encoded = base64.b64encode(consumed).decode()

        class Readback:
            repo = REPO

            def json(self, path):
                if path == "actions/runs/99/attempts/1":
                    return publisher_run
                if path == "actions/jobs/700":
                    return terminal_job
                if path == "":
                    return {"default_branch": "main"}
                if path == source_path:
                    return source_ref[1]
                if path == "contents/release-version-state.json?ref=release-version-state":
                    return {"type": "file", "encoding": "base64", "content": encoded}
                raise AssertionError(f"Unexpected create readback path: {path}")

        confirm = lifecycle.create_confirmation(
            publisher_run, source_ref, consumed, execution_proof=proof,
        )
        readback = Readback()
        with self.assertRaisesRegex(rc.ReleaseError, "not executing"):
            confirm(readback)

    def build_current(self):
        plan = json.loads(lifecycle.PLAN.read_text(encoding="utf-8"))
        evidence = versions.sync_versions(self.root, self.policy, plan)
        inputs = self.root / ".release-inputs.json"
        inputs.write_bytes(
            rc.json_bytes(
                {
                    "schema": 1,
                    "source_sha": plan["source_sha"],
                    "plan_sha256": versions.plan_digest(plan),
                    "files": evidence,
                    "effective_inputs_sha256": versions.effective_inputs_digest(
                        evidence
                    ),
                }
            )
        )
        assets = Path(self.args.assets)
        assets.mkdir()
        package = {
            "version": (self.root / "version").read_text().strip(),
            "build_number": plan["build_number"],
        }
        (assets / "app.json").write_bytes(rc.json_bytes(package))
        receipt.create_receipt(
            lifecycle.PLAN, inputs, assets, assets / "release-inputs-linux.json"
        )
        return plan

    def release_run(self, channel, run_id, rc_tag=None, direct=False, bypassed=None):
        self.start_run(channel, run_id, rc_tag, direct=direct)
        prepared = lifecycle.prepare(self.args)
        plan = self.build_current()
        if direct and bypassed is None:
            bypassed = prepared["bypassed"]
        if bypassed is not None:
            with patch.dict(os.environ, {"BYPASSED_LEGS": bypassed}):
                result = lifecycle.publish_versioned(self.args)
        else:
            result = lifecycle.publish_versioned(self.args)
        raw = rc.EVIDENCE.read_bytes()
        self.gh.save_completed_evidence(raw)
        return result, plan, json.loads(raw)

    def fresh_attempt(self, attempt=2):
        """Supply real-shaped current execution clocks for receipt-focused tests."""
        self.gh.runs[99].update(run_attempt=attempt, run_started_at="2026-09-12T02:00:00Z")
        os.environ["GITHUB_RUN_ATTEMPT"] = str(attempt)
        for job in self.gh.jobs:
            job.update(run_attempt=attempt, started_at="2026-09-12T02:01:00Z",
                       completed_at="2026-09-12T02:03:00Z", steps=[{
                           "name": "Validate fixture", "status": "completed", "conclusion": "success",
                           "started_at": "2026-09-12T02:01:30Z", "completed_at": "2026-09-12T02:02:30Z",
                       }])

    def test_partial_rerun_publishes_the_prior_attempt_package(self):
        lifecycle.prepare(self.args)
        self.build_current()
        self.fresh_attempt()
        result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "published")
        self.assertEqual(json.loads(rc.EVIDENCE.read_bytes())["run_attempt"], 2)

    def test_complete_current_attempt_packages_publish_normally(self):
        """A full retry rebuilds packages without allocating another version."""
        lifecycle.prepare(self.args)
        original_plan = self.build_current()
        ledger_writes = copy.deepcopy(self.gh.ledger_writes)

        self.fresh_attempt()
        # Model a fresh checkout and an empty output directory for attempt 2.
        (self.root / "version").write_text("1.2.3\n")
        self.args.assets = str(self.root / "attempt-2-assets")
        lifecycle.prepare(self.args)
        self.assertEqual(json.loads(lifecycle.PLAN.read_bytes()), original_plan)
        self.assertEqual(self.gh.ledger_writes, ledger_writes)
        self.build_current()
        result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "published")
        self.assertEqual(json.loads(rc.EVIDENCE.read_bytes())["run_attempt"], 2)

    def test_fresh_packages_reject_cloned_validation_success(self):
        """New IDs and attempt numbers cannot refresh old validation executions."""
        lifecycle.prepare(self.args)
        self.fresh_attempt()
        old = copy.deepcopy(self.gh.jobs[0])
        old.update(id=201, name="checks / CI gate", started_at="2026-09-12T01:00:00Z",
                   completed_at="2026-09-12T01:05:00Z")
        old["steps"][0].update(started_at="2026-09-12T01:01:00Z", completed_at="2026-09-12T01:04:00Z")
        self.gh.jobs.append(old)
        self.build_current()
        with self.assertRaisesRegex(rc.ReleaseError, "predates"):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.writes, [])

    def require_build_receipts(self, names):
        self.policy["versioning"]["required_build_receipts"] = names
        self.gh.source_policies[SHA] = copy.deepcopy(self.policy)
        (self.root / ".release-policy.json").write_bytes(rc.json_bytes(self.policy))

    def add_windows_package(self):
        assets = Path(self.args.assets)
        package_bytes = b"synthetic Windows package"
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            package = Path(directory)
            (package / "windows.bin").write_bytes(package_bytes)
            receipt_value = receipt.create_receipt(
                lifecycle.PLAN,
                self.root / ".release-inputs.json",
                package,
                package / "release-inputs-windows.json",
            )
            receipt_bytes = receipt.canonical(receipt_value)
        (assets / "windows.bin").write_bytes(package_bytes)
        (assets / "release-inputs-windows.json").write_bytes(receipt_bytes)
        return {
            "windows.bin": package_bytes,
            "release-inputs-windows.json": receipt_bytes,
        }

    def test_partial_current_attempt_missing_platform_fails_before_publication(self):
        self.require_build_receipts(["release-inputs-linux.json", "release-inputs-windows.json"])
        lifecycle.prepare(self.args)
        self.build_current()
        self.add_windows_package()
        self.fresh_attempt()
        (self.root / "version").write_text("1.2.3\n")
        self.args.assets = str(self.root / "attempt-2")
        lifecycle.prepare(self.args)
        self.build_current()
        ledger = copy.deepcopy(self.gh.ledger)
        with (
            patch.object(rc, "verify_required_signatures") as signatures,
            self.assertRaisesRegex(ValueError, "missing=.*release-inputs-windows"),
        ):
            lifecycle.publish_versioned(self.args)
        signatures.assert_not_called()
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.ledger, ledger)
        self.assertFalse(rc.EVIDENCE.exists())

    def test_mixed_attempts_of_the_same_run_publish(self):
        self.require_build_receipts(["release-inputs-linux.json", "release-inputs-windows.json"])
        lifecycle.prepare(self.args)
        self.build_current()
        previous_assets = self.add_windows_package()
        self.fresh_attempt()
        (self.root / "version").write_text("1.2.3\n")
        self.args.assets = str(self.root / "attempt-2")
        lifecycle.prepare(self.args)
        self.build_current()
        attempt_two = Path(self.args.assets)
        (attempt_two / "windows.bin").write_bytes(previous_assets["windows.bin"])
        (attempt_two / "release-inputs-windows.json").write_bytes(
            previous_assets["release-inputs-windows.json"]
        )
        # Both packages still belong to this run and source revision, so a
        # failed-only rerun publishes the rebuilt and the retained one together.
        result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "published")
        self.assertEqual(json.loads(rc.EVIDENCE.read_bytes())["run_attempt"], 2)


    def test_complete_declared_attempt_two_rebuild_publishes(self):
        self.require_build_receipts(["release-inputs-linux.json", "release-inputs-windows.json"])
        lifecycle.prepare(self.args)
        first_plan = self.build_current()
        self.add_windows_package()
        writes = copy.deepcopy(self.gh.ledger_writes)
        self.fresh_attempt()
        (self.root / "version").write_text("1.2.3\n")
        self.args.assets = str(self.root / "attempt-2")
        lifecycle.prepare(self.args)
        self.assertEqual(self.gh.ledger_writes, writes)
        self.assertEqual(self.build_current(), first_plan)
        self.add_windows_package()
        result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "published")
        manifest = json.loads(rc.EVIDENCE.read_bytes())
        self.assertEqual(manifest["run_attempt"], 2)
        self.assertEqual({r["name"] for r in manifest["build_receipts"]},
                         {"release-inputs-linux.json", "release-inputs-windows.json"})

    def test_unexpected_authenticated_package_receipt_blocks_publication(self):
        self.require_build_receipts(["release-inputs-linux.json"])
        lifecycle.prepare(self.args)
        self.build_current()
        self.add_windows_package()
        ledger = copy.deepcopy(self.gh.ledger)
        with self.assertRaisesRegex(ValueError, "unexpected=.*release-inputs-windows"):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.ledger, ledger)
        self.assertFalse(rc.EVIDENCE.exists())

    def test_complete_receipt_names_publish_the_previous_attempt_package(self):
        self.require_build_receipts(["release-inputs-linux.json"])
        self.test_partial_rerun_publishes_the_prior_attempt_package()

    def test_validation_receipt_cannot_satisfy_required_build_inventory(self):
        policy = {"versioning": {"required_build_receipts": ["release-inputs-linux.json"]}}
        packages = [{"name": "release-inputs-linux.json"}]
        validation = [{"name": "release-inputs-fuzz.json"}]
        receipt.verify_required_build_receipts(packages, policy)
        with self.assertRaisesRegex(ValueError, "unexpected=.*release-inputs-fuzz"):
            receipt.verify_required_build_receipts(packages + validation, policy)
        with self.assertRaisesRegex(ValueError, "missing=.*release-inputs-linux"):
            receipt.verify_required_build_receipts(validation, policy)

    def test_historical_promotion_keeps_the_accepted_source_policy(self):
        self.policy["versioning"]["promotion"] = "promote-bytes"
        self.require_build_receipts(["release-inputs-linux.json"])
        candidate, _, manifest = self.release_run("rc", 100)
        raw = rc.EVIDENCE.read_bytes()
        self.gh.jobs_by_run[100] = copy.deepcopy(self.gh.jobs)
        self.start_run("stable", 101, candidate["tag"])
        self.assertEqual(lifecycle.prepare(self.args)["build"], "false")
        args = argparse.Namespace(repo=REPO, rc=candidate["tag"], run_id="101")
        with patch.object(rc, "GitHub", return_value=self.gh), patch.object(
            lifecycle, "verify_required_build_receipts",
            side_effect=AssertionError("Historical promotion must not run the fresh publisher"),
        ):
            result = rc.promote(args)
        release_id = next(k for k, v in self.gh.releases.items() if v["tag_name"] == result["tag"])
        published = {x["name"]: self.gh.files[x["id"]] for x in self.gh.assets[release_id]}
        self.assertEqual(published[rc.MANIFEST], raw)
        self.assertEqual(manifest["source_policy"]["data"]["versioning"]["required_build_receipts"],
                         ["release-inputs-linux.json"])

    def declare_json_artifact(self):
        self.policy["versioning"]["artifacts"] = [
            {
                "path": "app.json",
                "format": "json",
                "field": "version",
                "value": "package",
            }
        ]
        self.gh.source_policies[SHA] = copy.deepcopy(self.policy)
        (self.root / ".release-policy.json").write_bytes(rc.json_bytes(self.policy))

    def qualify_schedule_fixture(self, channel="rc"):
        """Publish real receipts/evidence, then model GitHub's asset digests."""
        result, plan, _ = self.release_run(channel, 100)
        self.gh.jobs_by_run[100] = [
            copy.deepcopy(self.gh.jobs[0]),
            {**self.gh.jobs[0], "name": "checks / CI gate"},
        ]
        for assets in self.gh.assets.values():
            for asset in assets:
                asset["digest"] = "sha256:" + rc.digest(self.gh.files[asset["id"]])
        return result, plan

    def start_schedule(self):
        """A schedule starts in a fresh checkout and never receives a manual opt-in."""
        self.start_run("nightly", 200)
        self.gh.runs[200]["event"] = "schedule"
        os.environ["GITHUB_EVENT_NAME"] = "schedule"
        lifecycle.PLAN.unlink(missing_ok=True)
        rc.EVIDENCE.unlink(missing_ok=True)

    def build_schedule(self):
        self.start_schedule()
        prepared = lifecycle.prepare(self.args)
        self.assertEqual(prepared["build"], "true")
        self.assertTrue(prepared["plan_artifact"])
        self.assertNotIn("reused_release", prepared)
        return self.build_current()

    def test_scheduled_rc_reuse_preserves_floor_and_promotion_after_full_build(self):
        self.policy["versioning"]["promotion"] = "promote-bytes"
        self.gh.source_policies[SHA] = self.policy
        (self.root / ".release-policy.json").write_bytes(rc.json_bytes(self.policy))
        published, accepted = self.qualify_schedule_fixture()
        floor = self.gh.ledger["publication_floor"]
        plan = self.build_schedule()
        self.assertGreater(plan["build_number"], accepted["build_number"])
        writes = copy.deepcopy(self.gh.ledger_writes)
        release_writes = copy.deepcopy(self.gh.writes)
        with patch.object(
            self.gh, "download_asset", wraps=self.gh.download_asset
        ) as download:
            result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "reused")
        self.assertEqual(result["tag"], published["tag"])
        self.assertEqual(self.gh.ledger["publication_floor"], floor)
        self.assertEqual(self.gh.ledger_writes, writes)
        self.assertEqual(self.gh.writes, release_writes)
        state.verify_promotion_order(self.gh, accepted)
        self.assertFalse(rc.EVIDENCE.exists())
        release_id = next(
            key for key, value in self.gh.releases.items()
            if value["tag_name"] == published["tag"]
        )
        manifest_id = next(
            item["id"] for item in self.gh.assets[release_id]
            if item["name"] == rc.MANIFEST
        )
        download.assert_called_once()
        self.assertEqual(download.call_args.args[0], f"releases/assets/{manifest_id}")

    def test_scheduled_beta_reuses_retained_qualified_package(self):
        published, _ = self.qualify_schedule_fixture("beta")
        self.build_schedule()
        result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "reused")
        self.assertEqual(result["tag"], published["tag"])

    def test_promoted_stable_can_reuse_original_rc_evidence(self):
        self.policy["versioning"]["promotion"] = "promote-bytes"
        self.gh.source_policies[SHA] = self.policy
        (self.root / ".release-policy.json").write_bytes(rc.json_bytes(self.policy))
        published, _ = self.qualify_schedule_fixture()
        release = next(
            value
            for value in self.gh.releases.values()
            if value["tag_name"] == published["tag"]
        )
        release.update(tag_name="v1.2.3", prerelease=False)
        self.gh.refs["v1.2.3"] = {
            "ref": "refs/tags/v1.2.3",
            "object": {"type": "commit", "sha": SHA},
        }
        del self.gh.refs[published["tag"]]
        self.build_schedule()
        result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "reused")
        self.assertEqual(result["tag"], "v1.2.3")

    def test_final_build_stable_is_a_qualified_publication(self):
        candidate, _ = self.qualify_schedule_fixture()
        published, _, _ = self.release_run("stable", 101, candidate["tag"])
        self.gh.jobs_by_run[101] = [
            copy.deepcopy(self.gh.jobs[0]),
            {**self.gh.jobs[0], "name": "checks / CI gate"},
        ]
        for assets in self.gh.assets.values():
            for asset in assets:
                asset["digest"] = "sha256:" + rc.digest(self.gh.files[asset["id"]])
        self.build_schedule()
        result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "reused")
        self.assertEqual(result["tag"], published["tag"])

    def test_release_mutation_during_verification_does_not_skip_publication(self):
        published, _ = self.qualify_schedule_fixture()
        self.build_schedule()
        release = next(
            value
            for value in self.gh.releases.values()
            if value["tag_name"] == published["tag"]
        )
        original = self.gh.download_asset

        def changed(path, *args, **kwargs):
            result = original(path, *args, **kwargs)
            release["updated_at"] = "2026-10-02T11:59:00Z"
            return result

        with patch.object(self.gh, "download_asset", side_effect=changed):
            result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "published")

    def test_unqualified_or_changed_release_never_skips_publication(self):
        published, _ = self.qualify_schedule_fixture()
        plan = self.build_schedule()
        baseline = copy.deepcopy(self.gh)
        release_id = next(
            key
            for key, value in baseline.releases.items()
            if value["tag_name"] == published["tag"]
        )
        cases = {
            "draft": lambda gh: gh.releases[release_id].update(draft=True),
            "upload": lambda gh: gh.assets[release_id][0].update(state="new"),
            "asset_digest": lambda gh: gh.assets[release_id][0].update(
                digest="sha256:" + "0" * 64
            ),
            "expired": lambda gh: gh.evidence_by_run[100][0].update(expired=True),
            "evidence_digest": lambda gh: gh.evidence_by_run[100][0].update(
                digest="sha256:" + "0" * 64
            ),
            "failed_run": lambda gh: gh.runs[100].update(conclusion="failure"),
            "rerun": lambda gh: gh.runs[100].update(run_attempt=2),
            "wrong_workflow": lambda gh: gh.runs[100].update(
                path=".github/workflows/other.yml"
            ),
            "ci_failure": lambda gh: gh.jobs_by_run[100][1].update(
                conclusion="failure"
            ),
            "release_failure": lambda gh: gh.jobs_by_run[100][0].update(
                conclusion="failure"
            ),
            "changed_source": lambda gh: gh.ledger["plans"]["100"]["plan"].update(
                source_sha="b" * 40
            ),
            "changed_policy": lambda gh: gh.ledger["plans"]["100"]["plan"].update(
                policy_sha256="0" * 64
            ),
            "changed_base": lambda gh: gh.ledger["plans"]["100"]["plan"].update(
                base_version="1.2.4",
                version="1.2.4-rc.3",
                tag="v1.2.4-rc.3",
                sequence=3,
            ),
        }
        for reason, mutate in cases.items():
            gh = copy.deepcopy(baseline)
            mutate(gh)
            with (
                self.subTest(reason=reason),
                patch.object(lifecycle, "StateGitHub", return_value=gh),
            ):
                result = lifecycle.publish_versioned(self.args)
                self.assertEqual(result["status"], "published")
                self.assertEqual(result["tag"], plan["tag"])
                self.assertEqual(gh.ledger["publication_floor"], plan["build_number"])

    def test_unqualified_nightly_is_not_a_reuse_baseline(self):
        self.qualify_schedule_fixture("nightly")
        self.build_schedule()
        self.assertEqual(lifecycle.publish_versioned(self.args)["status"], "published")

    def test_manual_nightly_always_publishes_despite_qualified_rc(self):
        self.qualify_schedule_fixture()
        self.start_run("nightly", 200)
        lifecycle.prepare(self.args)
        self.build_current()
        with patch.object(lifecycle, "scheduled_reuse") as reuse:
            result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "published")
        reuse.assert_not_called()

    def test_new_source_always_publishes_despite_previous_rc(self):
        self.qualify_schedule_fixture()
        self.start_schedule()
        sha = "b" * 40
        self.gh.default_head = sha
        self.gh.runs[200]["head_sha"] = sha
        self.gh.jobs[0]["head_sha"] = sha
        self.gh.source_policies[sha] = self.policy
        Path(os.environ["GITHUB_EVENT_PATH"]).write_text("{}", encoding="utf-8")
        with patch.object(rc, "checked_out_sha", return_value=sha):
            lifecycle.prepare(self.args)
            self.build_current()
            result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "published")

    def test_default_branch_movement_during_reuse_prevents_skip(self):
        self.qualify_schedule_fixture()
        self.build_schedule()
        info = rc.repository_info(self.gh)
        snapshot = rc.source_policy_snapshot(self.gh, SHA)
        binary = self.gh.binary

        def moved(path):
            self.gh.default_head = "b" * 40
            return binary(path)

        with patch.object(self.gh, "binary", side_effect=moved):
            result = lifecycle.scheduled_reuse(
                self.gh, info, self.gh.runs[200], snapshot, "1.2.3"
            )
        self.assertEqual(result, "")

    def test_automatic_beta_rechecks_source_after_final_tag_read(self):
        """A branch advance after the tag read must leave the uploaded release a draft."""
        plan = self.automatic_build()
        api = self.gh.api
        events = []
        source_path = "git/ref/heads/main"
        tag_path = f"git/ref/tags/{plan['tag']}"
        source_reads = 0

        def advance_after_final_tag(path, method="GET", body=None):
            nonlocal source_reads
            result = api(path, method, body)
            if path == source_path:
                source_reads += 1
                events.append("source")
            elif path == tag_path:
                events.append("tag")
                if source_reads >= 2:
                    # Move after the final tag response but before the last
                    # source-ref read that gates the public PATCH.
                    self.gh.default_head = "b" * 40
            elif path == "":
                events.append("repository")
            elif path == "actions/runs/99/attempts/1":
                events.append("attempt")
            return result

        with (
            patch.object(self.gh, "api", side_effect=advance_after_final_tag),
            self.assertRaisesRegex(
                rc.ReleaseError, "Automatic publication default source changed"
            ),
        ):
            lifecycle.publish_versioned(self.args)

        # The last read is the withdrawal proving the tag it removes still names
        # this attempt's source; the boundary reads before it are unchanged.
        self.assertEqual(events[-5:], ["tag", "attempt", "repository", "source", "tag"])
        self.assertEqual(self.gh.default_head, "b" * 40)
        draft = next(
            release for release in self.gh.releases.values()
            if release["tag_name"] == plan["tag"]
        )
        self.assertTrue(draft["draft"])
        self.assertTrue(self.gh.assets[draft["id"]])
        self.assertFalse(any(method == "PATCH" for _, method, _ in self.gh.writes))

    def test_automatic_beta_rechecks_default_branch_after_final_tag_read(self):
        """A default-branch rename at the final boundary must block publication."""
        plan = self.automatic_build()
        api = self.gh.api
        events = []
        source_reads = 0
        tag_path = f"git/ref/tags/{plan['tag']}"

        def rename_after_final_tag(path, method="GET", body=None):
            nonlocal source_reads
            result = api(path, method, body)
            if path == "git/ref/heads/main":
                source_reads += 1
                events.append("source")
            elif path == tag_path:
                events.append("tag")
                if source_reads >= 2:
                    self.gh.info["default_branch"] = "replacement"
            elif path == "actions/runs/99/attempts/1":
                events.append("attempt")
            elif path == "":
                events.append("repository")
            return result

        with (
            patch.object(self.gh, "api", side_effect=rename_after_final_tag),
            self.assertRaisesRegex(
                rc.ReleaseError, "Automatic publication default branch changed"
            ),
        ):
            lifecycle.publish_versioned(self.args)

        self.assertEqual(events[-4:], ["tag", "attempt", "repository", "tag"])
        draft = next(
            release for release in self.gh.releases.values()
            if release["tag_name"] == plan["tag"]
        )
        self.assertEqual(self.gh.info["default_branch"], "replacement")
        self.assertTrue(draft["draft"])
        self.assertTrue(self.gh.assets[draft["id"]])
        self.assertFalse(any(method == "PATCH" for _, method, _ in self.gh.writes))

    def test_scheduled_reuse_propagates_unconfirmed_process_cleanup(self):
        """An unconfirmed child process must abort reuse rather than look unavailable."""
        self.qualify_schedule_fixture()
        self.build_schedule()
        info = rc.repository_info(self.gh)
        snapshot = rc.source_policy_snapshot(self.gh, SHA)
        cleanup_error = rc.ProcessCleanupError("child cleanup was not confirmed")

        with (
            patch.object(
                lifecycle, "verify_scheduled_reuse", side_effect=cleanup_error,
            ),
            self.assertRaises(rc.ProcessCleanupError) as raised,
        ):
            lifecycle.scheduled_reuse(
                self.gh, info, self.gh.runs[200], snapshot, "1.2.3"
            )

        self.assertIs(raised.exception, cleanup_error)

    def test_automatic_test_push_propagates_unconfirmed_process_cleanup(self):
        """Cleanup uncertainty is fatal even though ordinary proof gaps allow delivery."""
        selected_policy = copy.deepcopy(self.policy)
        selected_policy["change_scope"] = {
            "automatic_release_test_paths": ["tests/release_fixture.py"]
        }
        snapshot = {"data": selected_policy}
        info = {"default_branch": "main"}
        run = {"head_sha": SHA}
        cleanup_error = rc.ProcessCleanupError("child cleanup was not confirmed")
        admission = {"test_only": True, "after": SHA, "before": "b" * 40}

        with (
            patch.dict(os.environ, {"GITHUB_EVENT_NAME": "push"}),
            patch.object(release_push_scope, "current_push", return_value=admission),
            patch.object(lifecycle, "scheduled_reuse", side_effect=cleanup_error),
            self.assertRaises(rc.ProcessCleanupError) as raised,
        ):
            lifecycle.automatic_test_push(self.gh, info, run, snapshot, "1.2.3")

        self.assertIs(raised.exception, cleanup_error)
        self.assertFalse((self.root / ".release-push-admission.json").exists())

    def test_failed_current_gate_cannot_reuse_previous_rc(self):
        self.qualify_schedule_fixture()
        self.build_schedule()
        self.gh.jobs[0]["conclusion"] = "failure"
        with (
            patch.object(lifecycle, "scheduled_reuse") as reuse,
            self.assertRaisesRegex(rc.ReleaseError, "gate"),
        ):
            lifecycle.publish_versioned(self.args)
        reuse.assert_not_called()

    def test_invalid_current_build_receipt_cannot_reuse_previous_rc(self):
        self.qualify_schedule_fixture()
        self.build_schedule()
        (Path(self.args.assets) / "app.json").write_bytes(b"changed build")
        with patch.object(lifecycle, "scheduled_reuse") as reuse, self.assertRaises(ValueError):
            lifecycle.publish_versioned(self.args)
        reuse.assert_not_called()

    def test_prepare_uses_refreshed_run_after_transient_status(self):
        """The frozen-plan prepare boundary waits without bypassing execution guards."""
        original_api = self.gh.api
        statuses = iter(("queued", "pending", "in_progress"))

        def delayed(path, method="GET", body=None):
            value = original_api(path, method, body)
            if path == "actions/runs/99":
                value["status"] = next(statuses)
            return value

        with (
            patch.object(self.gh, "api", side_effect=delayed),
            patch.object(rc.time, "sleep") as sleep,
            patch.object(rc.time, "monotonic", return_value=0),
        ):
            result = lifecycle.prepare(self.args)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(result["channel"], "beta")
        self.assertEqual(len(self.gh.ledger_writes), 1)
        self.assertEqual(self.gh.writes, [])

    def publish_stable(self, version="1.2.3"):
        """Publish the base the way a previous release left it: tag and release."""
        tag = f"v{version}"
        self.gh.refs[tag] = {
            "ref": f"refs/tags/{tag}",
            "object": {"type": "commit", "sha": SHA},
        }
        self.gh.releases[500] = {
            "id": 500, "tag_name": tag, "target_commitish": SHA,
            "draft": False, "prerelease": False,
        }

    def test_closed_push_cycle_stops_before_plan_allocation(self):
        self.publish_stable()
        self.gh.runs[99]["event"] = "push"
        os.environ["GITHUB_EVENT_NAME"] = "push"
        original = (self.root / "version").read_bytes()
        result = lifecycle.prepare(self.args)
        self.assertEqual(result["status"], "version-required")
        self.assertEqual(result["build"], "false")
        self.assertEqual(self.gh.ledger_writes, [])
        self.assertEqual(self.gh.writes, [])
        self.assertFalse(lifecycle.PLAN.exists())
        self.assertEqual((self.root / "version").read_bytes(), original)

    def test_closed_push_cycle_does_not_bypass_source_or_version_checks(self):
        self.gh.refs["v1.2.3"] = {
            "ref": "refs/tags/v1.2.3",
            "object": {"type": "commit", "sha": SHA},
        }
        self.gh.runs[99]["event"] = "push"
        os.environ["GITHUB_EVENT_NAME"] = "push"
        with (
            patch.object(lifecycle.rc, "checked_out_sha", return_value="b" * 40),
            self.assertRaises(rc.ReleaseError),
        ):
            lifecycle.prepare(self.args)
        with (
            patch.object(lifecycle.client, "resolve_version", return_value="1.2.4"),
            self.assertRaises(ValueError),
        ):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.ledger_writes, [])

    def test_explicit_beta_keeps_existing_stable_release_error(self):
        self.publish_stable()
        with self.assertRaisesRegex(rc.ReleaseError, "Release already exists"):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.ledger_writes, [])

    def configure_promotion(self, profile):
        self.policy = policy(profile)
        self.gh.source_policies[SHA] = self.policy
        Path(rc.POLICY).write_bytes(rc.json_bytes(self.policy))

    def add_previous_stable(self, tag="v1.2.2", stamp="2026-09-01T00:00:00Z"):
        self.gh.releases[500] = {
            "id": 500,
            "tag_name": tag,
            "target_commitish": "b" * 40,
            "draft": False,
            "prerelease": False,
            "published_at": stamp,
        }

    def set_direct_compare(self, status="ahead"):
        self.gh.compare = {
            "status": status,
            "merge_base_commit": {"sha": "b" * 40},
            "commits": [{
                "sha": "c" * 40,
                "commit": {"message": "fix: trivial change\n\nbody"},
            }],
            "files": [{
                "filename": "README.md",
                "status": "modified",
                "additions": 2,
                "deletions": 1,
            }],
        }

    def test_direct_stable_prepare_requires_stable_channel_and_no_rc_tag(self):
        self.start_run("rc", 100, direct=True)
        with self.assertRaisesRegex(rc.ReleaseError, "Direct stable requires the stable channel"):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.ledger_writes, [])
        self.start_run("stable", 100, rc_tag=legacy_tests.RC_TAG, direct=True)
        with self.assertRaisesRegex(rc.ReleaseError, "does not accept an RC tag"):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.ledger_writes, [])
        self.start_run("stable", 100)
        Path(os.environ["GITHUB_EVENT_PATH"]).write_text(
            json.dumps({"inputs": {"channel": "stable", "expected_sha": SHA, "direct": "maybe"}})
        )
        with self.assertRaisesRegex(rc.ReleaseError, "direct must be a boolean"):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.ledger_writes, [])

    def test_direct_stable_prepare_records_plan_bypass_and_summary(self):
        summary = self.root / "summary.md"
        self.start_run("stable", 100, direct=True)
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            prepared = lifecycle.prepare(self.args)
        expected = (
            f"bypassed: 5 ({REPO}#checks/scope, {REPO}#checks/attribution, "
            f"{REPO}#checks/agent-config, {REPO}#checks/check-0, "
            f"{REPO}#checks/release-contracts)"
        )
        self.assertEqual(prepared["build"], "true")
        self.assertEqual(prepared["direct"], "true")
        self.assertEqual(prepared["bypassed"], expected)
        plan = json.loads(lifecycle.PLAN.read_text(encoding="utf-8"))
        self.assertIs(plan["direct"], True)
        self.assertEqual(plan["channel"], "stable")
        self.assertEqual(plan["tag"], "v1.2.3")
        self.assertEqual(plan["promotion"], "final-build")
        self.assertEqual(plan["source_sha"], SHA)
        self.assertIsNone(self.gh.ledger["plans"]["100"]["parent"])
        text = summary.read_text(encoding="utf-8")
        self.assertIn("### Direct stable v1.2.3", text)
        self.assertIn(expected, text)
        self.assertIn("No previous stable release", text)

    def test_direct_stable_prepare_reports_diff_since_previous_stable(self):
        self.add_previous_stable()
        self.set_direct_compare()
        summary = self.root / "summary.md"
        self.start_run("stable", 100, direct=True)
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.compare_paths.count(f"compare/v1.2.2...{SHA}"), 1)
        text = summary.read_text(encoding="utf-8")
        self.assertIn("Diff since previous stable `v1.2.2`", text)
        self.assertIn("`cccccccccccc` fix: trivial change", text)
        self.assertIn("modified `README.md` (+2/-1)", text)

    def test_direct_stable_compare_route_passes_request_validation(self):
        path = f"compare/v1.2.2...{SHA}"
        rc.GitHub._check_request(path, "GET", None, "json")
        self.gh.api(path)
        with self.assertRaisesRegex(rc.ReleaseError, "Unsupported API endpoint"):
            rc.GitHub._check_request(f"compare/v1.2.2-rc.1...{SHA}", "GET", None, "json")

    def test_direct_stable_prepare_refuses_diverged_previous_stable(self):
        self.add_previous_stable()
        self.set_direct_compare(status="diverged")
        self.start_run("stable", 100, direct=True)
        with self.assertRaisesRegex(rc.ReleaseError, "ancestor"):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.ledger_writes, [])
        self.assertFalse(lifecycle.PLAN.exists())

    def test_direct_stable_prepare_requires_release_environment(self):
        self.gh.environment = {"name": "production"}
        self.start_run("stable", 100, direct=True)
        with self.assertRaisesRegex(rc.ReleaseError, "environment is missing"):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.ledger_writes, [])
        self.assertFalse(lifecycle.PLAN.exists())

    def test_prepare_accepts_pre_direct_runtime_signatures(self):
        self.start_run("beta", 100)
        self.policy["release_notes"] = "CHANGELOG.md"
        self.gh.source_policies[SHA] = self.policy
        Path(rc.POLICY).write_bytes(rc.json_bytes(self.policy))
        seen = {}

        def old_base(gh, policy, inputs, info, run, channel):
            seen["base"] = channel
            return "1.2.3", None, None

        def old_reserve(gh, policy, base, channel, source_sha, run_id, attempt, now, parent=None):
            seen["reserve"] = (base, channel, parent)
            return versions.create_plan(base, channel, 1, source_sha, policy, 51)

        def old_provenance(repository, channel, source_sha, run_id, parent_tag):
            seen["provenance"] = (repository, channel, parent_tag)
            return "old provenance"

        with (
            patch.object(lifecycle, "_base_and_parent", side_effect=old_base),
            patch.object(lifecycle, "reserve_plan", side_effect=old_reserve),
            patch.object(lifecycle, "candidate_provenance", side_effect=old_provenance),
            patch.object(lifecycle.rc, "release_notes", return_value="") as notes,
        ):
            result = lifecycle.prepare(self.args)
        self.assertEqual(result["channel"], "beta")
        self.assertEqual(result["direct"], "false")
        self.assertEqual(result["bypassed"], "")
        self.assertEqual(seen["base"], "beta")
        self.assertEqual(seen["reserve"], ("1.2.3", "beta", None))
        self.assertEqual(seen["provenance"], (REPO, "beta", None))
        notes.assert_called_once()

    def test_direct_stable_prepare_retry_preserves_plan(self):
        self.start_run("stable", 100, direct=True)
        first = lifecycle.prepare(self.args)
        plan = lifecycle.PLAN.read_bytes()
        ledger = copy.deepcopy(self.gh.ledger)
        second = lifecycle.prepare(self.args)
        self.assertEqual(first["direct"], "true")
        self.assertEqual(second["direct"], "true")
        self.assertEqual(lifecycle.PLAN.read_bytes(), plan)
        self.assertEqual(self.gh.ledger, ledger)
        self.assertEqual(len(self.gh.ledger_writes), 1)

    def test_direct_stable_publish_promotes_bytes_policy_with_bypass_and_diff(self):
        self.configure_promotion("promote-bytes")
        self.add_previous_stable()
        self.set_direct_compare()
        self.start_run("stable", 100, direct=True)
        prepared = lifecycle.prepare(self.args)
        plan = self.build_current()
        with patch.dict(os.environ, {"BYPASSED_LEGS": prepared["bypassed"]}):
            result = lifecycle.publish_versioned(self.args)
        raw = rc.EVIDENCE.read_bytes()
        self.gh.save_completed_evidence(raw)
        manifest = json.loads(raw)
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["tag"], "v1.2.3")
        self.assertEqual(manifest["channel"], "stable")
        self.assertIs(manifest["version_plan"]["direct"], True)
        self.assertEqual(manifest["version_plan"]["promotion"], "promote-bytes")
        self.assertNotIn("derived_from_rc", manifest)
        self.assertEqual(manifest["source_sha"], SHA)
        rc.validate_manifest(raw, REPO, "v1.2.3", allow_final=True)
        with self.assertRaisesRegex(rc.ReleaseError, "Only release candidates"):
            rc.validate_manifest(raw, REPO, "v1.2.3")
        bad = {**manifest, "derived_from_rc": {"tag": "v1.2.3-rc.1"}}
        with self.assertRaisesRegex(rc.ReleaseError, "cannot claim RC provenance"):
            rc.validate_manifest(rc.json_bytes(bad), REPO, "v1.2.3", allow_final=True)
        published = next(
            item for item in self.gh.releases.values() if item["tag_name"] == "v1.2.3"
        )
        self.assertFalse(published["prerelease"])
        self.assertFalse(published["draft"])
        self.assertEqual(published["make_latest"], "true")
        body = published["body"]
        self.assertIn(prepared["bypassed"], body)
        self.assertIn("Direct stable bypassed the release candidate", body)
        self.assertIn("Diff since previous stable `v1.2.2`", body)
        self.assertIn("`cccccccccccc` fix: trivial change", body)
        self.assertIn("modified `README.md` (+2/-1)", body)
        self.assertEqual(self.gh.ledger["publication_floor"], plan["build_number"])
        self.assertEqual(self.gh.compare_paths.count(f"compare/v1.2.2...{SHA}"), 2)

    def test_direct_stable_publish_final_build_policy_has_no_rc_parent(self):
        self.start_run("stable", 100, direct=True)
        prepared = lifecycle.prepare(self.args)
        self.build_current()
        with patch.dict(os.environ, {"BYPASSED_LEGS": prepared["bypassed"]}):
            result = lifecycle.publish_versioned(self.args)
        raw = rc.EVIDENCE.read_bytes()
        manifest = json.loads(raw)
        self.assertEqual(result["status"], "published")
        self.assertEqual(manifest["version_plan"]["promotion"], "final-build")
        self.assertIs(manifest["version_plan"]["direct"], True)
        self.assertNotIn("derived_from_rc", manifest)
        rc.validate_manifest(raw, REPO, "v1.2.3", allow_final=True)

    def test_direct_stable_publish_requires_gate_bypassed_record(self):
        self.start_run("stable", 100, direct=True)
        lifecycle.prepare(self.args)
        self.build_current()
        writes = copy.deepcopy(self.gh.writes)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BYPASSED_LEGS", None)
            with self.assertRaisesRegex(rc.ReleaseError, "bypassed-leg record"):
                lifecycle.publish_versioned(self.args)
        with patch.dict(os.environ, {"BYPASSED_LEGS": "bypassed: 1 (x#y)"}):
            with self.assertRaisesRegex(rc.ReleaseError, "differs from policy"):
                lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.writes, writes)

    def test_direct_stable_publish_rejects_checks_not_skipped(self):
        self.start_run("stable", 100, direct=True)
        prepared = lifecycle.prepare(self.args)
        self.build_current()
        writes = copy.deepcopy(self.gh.writes)
        for conclusion in ("success", "failure"):
            with self.subTest(conclusion=conclusion):
                self.gh.jobs = [
                    job for job in self.gh.jobs
                    if not str(job.get("name", "")).startswith("checks")
                ]
                self.gh.jobs.append({
                    "name": "checks / CI gate",
                    "head_sha": SHA,
                    "status": "completed",
                    "conclusion": conclusion,
                })
                with patch.dict(os.environ, {"BYPASSED_LEGS": prepared["bypassed"]}):
                    with self.assertRaisesRegex(rc.ReleaseError, "must skip validation checks"):
                        lifecycle.publish_versioned(self.args)
                self.assertEqual(self.gh.writes, writes)

    def test_direct_stable_publish_with_release_notes_includes_bypass_and_diff(self):
        self.add_previous_stable()
        self.set_direct_compare()
        self.configure_source_notes(
            "## [1.2.3]\n### Upgrade\nNo migration is required.\n"
            "### Security\nKeep TLS verification enabled.\n"
        )
        self.start_run("stable", 100, direct=True)
        prepared = lifecycle.prepare(self.args)
        self.build_current()
        with patch.dict(os.environ, {"BYPASSED_LEGS": prepared["bypassed"]}):
            lifecycle.publish_versioned(self.args)
        published = next(
            item for item in self.gh.releases.values() if item["tag_name"] == "v1.2.3"
        )
        body = published["body"]
        self.assertTrue(body.startswith("## Changes in 1.2.3"))
        self.assertIn(prepared["bypassed"], body)
        self.assertIn("Direct stable bypassed the release candidate", body)
        self.assertIn("Diff since previous stable `v1.2.2`", body)
        self.assertIn("`cccccccccccc` fix: trivial change", body)
        self.assertIn("modified `README.md` (+2/-1)", body)

    def configure_source_notes(self, text):
        """Serve real source-bound changelog bytes through the publication parser."""
        self.policy["release_notes"] = "CHANGELOG.md"
        self.gh.source_policies[SHA] = self.policy
        Path(rc.POLICY).write_bytes(rc.json_bytes(self.policy))
        raw = text.encode()
        response = {
            "type": "file", "path": "CHANGELOG.md", "encoding": "base64",
            "content": base64.b64encode(raw).decode(), "size": len(raw),
            "sha": rc.hashlib.sha1(
                b"blob " + str(len(raw)).encode() + b"\0" + raw,
                usedforsecurity=False,
            ).hexdigest(),
        }
        original = self.gh.api

        def with_notes(path, method="GET", body=None):
            if path == f"contents/CHANGELOG.md?ref={SHA}":
                self.assertEqual((method, body), ("GET", None))
                return response
            return original(path, method, body)

        self.enterContext(patch.object(self.gh, "api", side_effect=with_notes))
        return response

    def test_prepare_rejects_invalid_source_notes_before_any_reservation(self):
        for channel, event in (
            ("nightly", "schedule"), ("beta", "push"),
            ("nightly", "workflow_dispatch"), ("beta", "workflow_dispatch"),
            ("rc", "workflow_dispatch"),
        ):
            with self.subTest(channel=channel, event=event):
                self.start_run(channel, 99)
                self.gh.runs[99]["event"] = event
                os.environ["GITHUB_EVENT_NAME"] = event
                self.configure_source_notes("## [1.2.3]\n### Security\nKeep TLS enabled.\n")
                with self.assertRaisesRegex(rc.ReleaseError, "Upgrade guidance"):
                    lifecycle.prepare(self.args)
                self.assertFalse(self.gh.branch)
                self.assertIsNone(self.gh.ledger)
                self.assertEqual(self.gh.ledger_writes, [])
                self.assertEqual(self.gh.writes, [])
                self.assertFalse(lifecycle.PLAN.exists())

    def check_notes_utf8_limit(self, channel, run_id=99, parent_tag=None):
        self.start_run(channel, run_id, parent_tag)
        description = (
            f"Final build from accepted {parent_tag}; new verified package bytes."
            if parent_tag
            else f"{channel} candidate with a version fixed before compilation."
        )
        expected_provenance = (
            description + f"\n\nSource: `{SHA}`\n\n"
            f"Validation: https://github.com/{REPO}/actions/runs/{run_id}\n\n"
            f"See `{rc.MANIFEST}` for package hashes and version input evidence."
        )
        placeholder = lifecycle.create_marker(REPO, self.gh.runs[run_id], "0" * 64, "0" * 64)
        expected_provenance += placeholder
        template = (
            "## [1.2.3]\n\n### Fixed\n\nX\n\n"
            "### Upgrade\n\nNo migration is required.\n\n"
            "### Security\n\nKeep TLS verification enabled.\n"
        )
        self.configure_source_notes(template)
        initial = rc.release_notes(self.gh, "v1.2.3", SHA, expected_provenance)
        remaining = 125_000 - len(initial.encode("utf-8"))
        padding = "é" * (remaining // 2) + "x" * (remaining % 2)
        exact = template.replace("\nX\n", "\nX" + padding + "\n")
        self.configure_source_notes(exact.replace("\nX", "\nXx", 1))
        ledger = copy.deepcopy(self.gh.ledger)
        writes = copy.deepcopy(self.gh.ledger_writes)
        mutations = copy.deepcopy(self.gh.writes)
        plan = lifecycle.PLAN.read_bytes() if lifecycle.PLAN.exists() else None
        with (
            patch.object(lifecycle, "reserve_plan", side_effect=AssertionError("reserved oversized notes")) as reserve,
            patch.object(Path, "write_bytes", side_effect=AssertionError("wrote oversized plan")) as write,
            self.assertRaisesRegex(rc.ReleaseError, "Release notes are too large"),
        ):
            lifecycle.prepare(self.args)
        reserve.assert_not_called()
        write.assert_not_called()
        self.assertEqual(self.gh.ledger, ledger)
        self.assertEqual(self.gh.ledger_writes, writes)
        self.assertEqual(self.gh.writes, mutations)
        self.assertEqual(lifecycle.PLAN.read_bytes() if lifecycle.PLAN.exists() else None, plan)
        self.configure_source_notes(exact)
        expected_body = rc.release_notes(self.gh, "v1.2.3", SHA, expected_provenance)
        self.assertEqual(len(expected_body.encode("utf-8")), 125_000)
        self.assertLess(len(expected_body), 125_000)
        with (patch.object(lifecycle, "candidate_provenance", wraps=lifecycle.candidate_provenance) as provenance,
              patch.object(lifecycle.secrets, "token_hex", return_value="a" * 64)):
            lifecycle.prepare(self.args)
            built = self.build_current()
            result = lifecycle.publish_versioned(self.args)
        actual_marker = lifecycle.create_marker(REPO, self.gh.runs[run_id], versions.plan_digest(built), "a" * 64)
        expected_body = expected_body.replace(placeholder, actual_marker)
        self.assertEqual(
            [call.args for call in provenance.call_args_list],
            [(REPO, channel, SHA, run_id, parent_tag)] * 2,
        )
        published = next(item for item in self.gh.releases.values() if item["tag_name"] == result["tag"])
        self.assertEqual(published["body"], expected_body)

    def test_beta_notes_utf8_limit_before_reservation(self):
        self.check_notes_utf8_limit("beta")

    def test_rc_notes_utf8_limit_before_reservation(self):
        self.check_notes_utf8_limit("rc")

    def test_nightly_notes_utf8_limit_before_reservation(self):
        self.check_notes_utf8_limit("nightly")

    def test_final_build_notes_utf8_limit_before_reservation(self):
        self.configure_source_notes(
            "## [1.2.3]\n### Upgrade\nNo migration is required.\n"
            "### Security\nKeep TLS verification enabled.\n"
        )
        candidate, _, _ = self.release_run("rc", 100)
        self.check_notes_utf8_limit("stable", 101, candidate["tag"])

    def test_prepare_valid_notes_preserve_existing_plan_on_retry(self):
        self.configure_source_notes(
            "## [1.2.3]\n### Upgrade\nRetain the previous package for rollback.\n"
            "### Security\nKeep TLS verification enabled.\n"
        )
        first = lifecycle.prepare(self.args)
        plan = lifecycle.PLAN.read_bytes()
        ledger = copy.deepcopy(self.gh.ledger)
        self.fresh_attempt()
        second = lifecycle.prepare(self.args)
        self.assertEqual(first["build"], "true")
        self.assertEqual(second["build"], "true")
        self.assertEqual(lifecycle.PLAN.read_bytes(), plan)
        self.assertEqual(self.gh.ledger, ledger)
        self.assertEqual(len(self.gh.ledger_writes), 1)
        self.assertEqual(self.gh.writes, [])

    def test_prepare_notes_failure_preserves_existing_reservation_and_plan(self):
        lifecycle.prepare(self.args)
        previous = lifecycle.PLAN.read_bytes()
        ledger = copy.deepcopy(self.gh.ledger)
        writes = copy.deepcopy(self.gh.ledger_writes)
        self.configure_source_notes("## [1.2.3]\nNo upgrade or security guidance.\n")
        with self.assertRaisesRegex(rc.ReleaseError, "Upgrade guidance"):
            lifecycle.prepare(self.args)
        self.assertEqual(lifecycle.PLAN.read_bytes(), previous)
        self.assertEqual(self.gh.ledger, ledger)
        self.assertEqual(self.gh.ledger_writes, writes)
        self.assertEqual(self.gh.writes, [])

    def test_closed_push_still_skips_invalid_notes_without_a_new_build(self):
        self.configure_source_notes("## [1.2.3]\nNo new release is requested.\n")
        self.publish_stable()
        self.gh.runs[99]["event"] = "push"
        os.environ["GITHUB_EVENT_NAME"] = "push"
        result = lifecycle.prepare(self.args)
        self.assertEqual(result["status"], "version-required")
        self.assertEqual(result["build"], "false")
        self.assertFalse(self.gh.branch)
        self.assertFalse(lifecycle.PLAN.exists())

    def test_final_build_rejects_notes_before_its_new_reservation(self):
        self.configure_source_notes(
            "## [1.2.3]\n### Upgrade\nRetain the previous package for rollback.\n"
            "### Security\nKeep TLS verification enabled.\n"
        )
        candidate, _, _ = self.release_run("rc", 100)
        self.start_run("stable", 101, candidate["tag"])
        self.configure_source_notes("## [1.2.3]\nMissing required guidance.\n")
        ledger = copy.deepcopy(self.gh.ledger)
        writes = copy.deepcopy(self.gh.ledger_writes)
        mutations = copy.deepcopy(self.gh.writes)
        plan = lifecycle.PLAN.read_bytes()
        with self.assertRaisesRegex(rc.ReleaseError, "Upgrade guidance"):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.ledger, ledger)
        self.assertEqual(self.gh.ledger_writes, writes)
        self.assertEqual(self.gh.writes, mutations)
        self.assertEqual(lifecycle.PLAN.read_bytes(), plan)

    def test_byte_promotion_prepare_does_not_parse_current_checkout_notes(self):
        self.policy = policy("promote-bytes")
        self.gh.source_policies[SHA] = self.policy
        Path(rc.POLICY).write_bytes(rc.json_bytes(self.policy))
        candidate, _, _ = self.release_run("rc", 100)
        self.start_run("stable", 101, candidate["tag"])
        writes = copy.deepcopy(self.gh.ledger_writes)
        with patch.object(rc, "release_notes", side_effect=AssertionError("unexpected notes read")):
            result = lifecycle.prepare(self.args)
        self.assertEqual(result["build"], "false")
        self.assertEqual(self.gh.ledger_writes, writes)

    def test_prepare_without_notes_policy_does_not_add_a_notes_read(self):
        with patch.object(rc, "release_notes", side_effect=AssertionError("unexpected notes read")):
            result = lifecycle.prepare(self.args)
        self.assertEqual(result["build"], "true")
        self.assertEqual(len(self.gh.ledger_writes), 1)

    def test_prepare_validates_notes_after_manual_or_tag_derived_version_selection(self):
        self.policy.pop("version_file")
        for tag_derived in (False, True):
            with self.subTest(tag_derived=tag_derived):
                self.policy["version_from_tags"] = tag_derived
                self.configure_source_notes("## [1.2.3]\nMissing required guidance.\n")
                inputs = {"channel": "beta", "expected_sha": SHA}
                if not tag_derived:
                    inputs["version"] = "1.2.3"
                Path(os.environ["GITHUB_EVENT_PATH"]).write_text(json.dumps({"inputs": inputs}))
                with (
                    patch.object(lifecycle.client, "next_tag_version", return_value="1.2.3") as resolve,
                    self.assertRaisesRegex(rc.ReleaseError, "Upgrade guidance"),
                ):
                    lifecycle.prepare(self.args)
                self.assertEqual(resolve.call_count, int(tag_derived))
                self.assertFalse(self.gh.branch)
                self.assertEqual(self.gh.ledger_writes, [])
                self.assertFalse(lifecycle.PLAN.exists())

    def test_prepare_rejects_source_notes_with_wrong_git_identity(self):
        response = self.configure_source_notes(
            "## [1.2.3]\n### Upgrade\nRetain the previous package for rollback.\n"
            "### Security\nKeep TLS verification enabled.\n"
        )
        response["sha"] = "0" * 40
        with self.assertRaisesRegex(rc.ReleaseError, "Git blob identity mismatch"):
            lifecycle.prepare(self.args)
        self.assertFalse(self.gh.branch)
        self.assertEqual(self.gh.ledger_writes, [])
        self.assertFalse(lifecycle.PLAN.exists())

    def test_prepare_build_receipt_publish_keeps_exact_identity(self):
        result = lifecycle.prepare(self.args)
        self.assertEqual(result["build"], "true")
        self.assertEqual(self.gh.writes, [])
        plan = json.loads(lifecycle.PLAN.read_text(encoding="utf-8"))
        evidence = versions.sync_versions(self.root, self.policy, plan)
        inputs = self.root / ".release-inputs.json"
        inputs.write_bytes(
            rc.json_bytes(
                {
                    "schema": 1,
                    "source_sha": SHA,
                    "plan_sha256": versions.plan_digest(plan),
                    "files": evidence,
                    "effective_inputs_sha256": versions.effective_inputs_digest(
                        evidence
                    ),
                }
            )
        )
        assets = self.root / self.args.assets
        assets.mkdir()
        (assets / "app.bin").write_bytes((self.root / "version").read_bytes())
        receipt.create_receipt(
            lifecycle.PLAN, inputs, assets, assets / "release-inputs-linux.json"
        )
        published = lifecycle.publish_versioned(self.args)
        self.assertEqual(published["tag"], plan["tag"])
        recorded = json.loads(rc.EVIDENCE.read_text())
        self.assertEqual(recorded["version_plan"], plan)
        self.assertEqual(recorded["version"], "1.2.3")
        self.assertEqual(len(recorded["assets"]), 2)

    def enable_beta_validation(self, channel):
        self.policy.update(
            {
                "single_entry_ci": True,
                "channel_validation_workflows": {"beta": ["beta-checks.yml"]},
            }
        )
        (self.root / ".release-policy.json").write_bytes(rc.json_bytes(self.policy))
        self.gh.jobs.extend(
            [
                {**self.gh.jobs[0], "name": "checks / CI gate"},
                {**self.gh.jobs[0], "name": f"checks / Validation profile ({channel})"},
            ]
        )

    def test_beta_profile_survives_real_prepare_receipt_and_publication(self):
        self.enable_beta_validation("beta")
        _, plan, manifest = self.release_run("beta", 100)
        self.assertEqual(
            manifest["validation_profile"],
            {
                "schema": 1,
                "channel": "beta",
                "workflows": ["ci.yml", "beta-checks.yml"],
            },
        )
        self.assertEqual(manifest["version_plan"], plan)
        self.assertEqual(len(manifest["assets"]), 2)
        raw = rc.json_bytes(manifest)
        with self.assertRaisesRegex(rc.ReleaseError, "Only release candidates"):
            rc.validate_manifest(raw, REPO, plan["tag"])

    def test_rc_profile_cannot_claim_fast_beta_evidence(self):
        self.enable_beta_validation("rc")
        _, plan, manifest = self.release_run("rc", 100)
        self.assertEqual(manifest["validation_profile"]["workflows"], ["ci.yml"])
        rc.validate_manifest(rc.json_bytes(manifest), REPO, plan["tag"])
        manifest["validation_profile"]["workflows"] = ["beta-checks.yml"]
        raw = rc.json_bytes(manifest)
        with self.assertRaisesRegex(rc.ReleaseError, "validation profile"):
            rc.validate_manifest(raw, REPO, plan["tag"])

    def test_opt_in_rc_promotes_with_unchanged_full_validation_evidence(self):
        self.policy["versioning"]["promotion"] = "promote-bytes"
        self.enable_beta_validation("rc")
        candidate, _, manifest = self.release_run("rc", 100)
        raw = rc.EVIDENCE.read_bytes()
        self.gh.jobs_by_run[100] = copy.deepcopy(self.gh.jobs)
        self.start_run("stable", 101, candidate["tag"])
        prepared = lifecycle.prepare(self.args)
        self.assertEqual(prepared["build"], "false")
        arguments = argparse.Namespace(repo=REPO, rc=candidate["tag"], run_id="101")
        with patch.object(rc, "GitHub", return_value=self.gh):
            stable = rc.promote(arguments)
        release_id = next(
            key
            for key, value in self.gh.releases.items()
            if value["tag_name"] == stable["tag"]
        )
        promoted = {
            asset["name"]: self.gh.files[asset["id"]]
            for asset in self.gh.assets[release_id]
        }
        self.assertEqual(promoted[rc.MANIFEST], raw)
        self.assertEqual(
            manifest["validation_profile"],
            {"schema": 1, "channel": "rc", "workflows": ["ci.yml"]},
        )
        for asset in manifest["assets"]:
            self.assertEqual(rc.digest(promoted[asset["name"]]), asset["sha256"])

    def test_publication_rejects_missing_selected_gate_before_public_writes(self):
        self.enable_beta_validation("rc")
        self.start_run("beta", 100)
        lifecycle.prepare(self.args)
        self.build_current()
        with self.assertRaisesRegex(rc.ReleaseError, "profile and CI gate"):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.writes, [])

    def automatic_build(self):
        lifecycle.prepare(self.args)
        plan = self.build_current()
        self.gh.runs[99]["event"] = "push"
        os.environ["GITHUB_EVENT_NAME"] = "push"
        return plan

    def advance_default(self):
        self.gh.default_head = "b" * 40
        self.gh.successors = [
            {
                **legacy_tests.run(100, False),
                "event": "push",
                "head_sha": self.gh.default_head,
            }
        ]

    def start_automatic_prepare(self):
        self.gh.runs[99]["event"] = "push"
        os.environ["GITHUB_EVENT_NAME"] = "push"

    def reset_prepare_state(self):
        self.gh.default_head = SHA
        self.gh.successors = []
        self.gh.branch = False
        self.gh.ledger = None
        self.gh.ledger_sha = None
        self.gh.ledger_writes = []
        self.gh.writes = []
        lifecycle.PLAN.unlink(missing_ok=True)
        (self.root / "version").write_text("1.2.3\n")

    def test_proven_queued_replacement_skips_before_reservation(self):
        self.start_automatic_prepare()
        self.advance_default()
        self.gh.successors[0]["status"] = "queued"
        refs = copy.deepcopy(self.gh.refs)
        releases = copy.deepcopy(self.gh.releases)
        with (
            patch.object(
                lifecycle.rc, "superseded_candidate",
                wraps=lifecycle.rc.superseded_candidate,
            ) as detector,
            patch.object(
                lifecycle, "reserve_plan",
                side_effect=AssertionError("superseded run reserved a plan"),
            ) as reserve,
            patch.object(
                lifecycle.rc, "ensure_absent",
                side_effect=AssertionError("superseded run checked tags"),
            ) as absent,
        ):
            result = lifecycle.prepare(self.args)
        detector.assert_called_once()
        self.assertEqual(detector.call_args.args[-1], "beta")
        reserve.assert_not_called()
        absent.assert_not_called()
        self.assertEqual(
            result,
            {
                "status": "superseded",
                "source_sha": SHA,
                "superseded_by": "b" * 40,
                "successor_run_id": "100",
                "successor_run_url": f"https://github.com/{REPO}/actions/runs/100",
                "channel": "beta",
                "version": "",
                "build": "false",
                "plan_artifact": "",
            },
        )
        self.assertFalse(lifecycle.PLAN.exists())
        self.assertEqual(self.gh.ledger_writes, [])
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.refs, refs)
        self.assertEqual(self.gh.releases, releases)
        self.assertFalse(rc.EVIDENCE.exists())

    def test_unproven_replacement_continues_full_prepare(self):
        self.start_automatic_prepare()
        self.advance_default()
        self.gh.successors = []
        with patch.object(
            lifecycle, "reserve_plan", wraps=lifecycle.reserve_plan
        ) as reserve:
            result = lifecycle.prepare(self.args)
        reserve.assert_called_once()
        self.assertEqual(result["channel"], "beta")
        self.assertEqual(result["build"], "true")
        self.assertTrue(lifecycle.PLAN.exists())
        self.assertEqual(len(self.gh.ledger_writes), 1)
        self.assertEqual(self.gh.writes, [])
        self.assertFalse(rc.EVIDENCE.exists())

    def test_ambiguous_replacement_continues_full_prepare(self):
        self.start_automatic_prepare()
        self.advance_default()
        self.gh.successors.append(copy.deepcopy(self.gh.successors[0]))
        with patch.object(
            lifecycle, "reserve_plan", wraps=lifecycle.reserve_plan
        ) as reserve:
            result = lifecycle.prepare(self.args)
        reserve.assert_called_once()
        self.assertEqual(result["build"], "true")
        self.assertEqual(len(self.gh.ledger_writes), 1)

    def test_detector_failures_never_become_an_early_skip(self):
        self.start_automatic_prepare()
        for error in (
            rc.GitHubError("POST git/ref/heads/main: HTTP 500"),
            ValueError("malformed response"),
            KeyError("total_count"),
            TypeError("unexpected response type"),
            OSError("network unavailable"),
        ):
            with self.subTest(error=error):
                self.reset_prepare_state()
                with (
                    patch.object(
                        lifecycle.rc, "superseded_candidate", side_effect=error
                    ) as detector,
                    patch.object(
                        lifecycle, "reserve_plan", wraps=lifecycle.reserve_plan
                    ) as reserve,
                ):
                    result = lifecycle.prepare(self.args)
                detector.assert_called_once()
                reserve.assert_called_once()
                self.assertEqual(result["build"], "true")
                self.assertEqual(len(self.gh.ledger_writes), 1)
                self.assertFalse(rc.EVIDENCE.exists())

    def test_manual_and_non_push_channels_have_no_early_recheck(self):
        for channel, event in (("beta", "workflow_dispatch"), ("rc", "workflow_dispatch"),
                               ("nightly", "schedule")):
            with self.subTest(channel=channel, event=event):
                self.start_run(channel, 99)
                self.gh.runs[99]["event"] = event
                os.environ["GITHUB_EVENT_NAME"] = event
                self.advance_default()
                self.reset_prepare_state()
                self.advance_default()
                with (
                    patch.object(
                        lifecycle.rc, "superseded_candidate",
                        side_effect=AssertionError("early detector call"),
                    ) as detector,
                    patch.object(
                        lifecycle, "reserve_plan", wraps=lifecycle.reserve_plan
                    ) as reserve,
                ):
                    result = lifecycle.prepare(self.args)
                detector.assert_not_called()
                reserve.assert_called_once()
                self.assertEqual(result["channel"], channel)
                self.assertEqual(result["build"], "true")

    def test_publisher_keeps_both_superseded_rechecks(self):
        self.automatic_build()
        with patch.object(
            lifecycle.rc, "superseded_candidate",
            wraps=lifecycle.rc.superseded_candidate,
        ) as detector:
            result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "published")
        self.assertEqual(detector.call_count, 2)

    def test_automatic_current_head_publishes_exact_built_bytes(self):
        plan = self.automatic_build()
        result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["tag"], plan["tag"])
        self.assertEqual(json.loads(rc.EVIDENCE.read_bytes())["source_sha"], SHA)

    def _reject_newer_automatic_source_snapshot(self, scheduled):
        if scheduled:
            self.build_schedule()
        else:
            self.automatic_build()
        ledger = copy.deepcopy(self.gh.ledger)
        writes = copy.deepcopy(self.gh.ledger_writes)
        notes = rc.release_notes

        def advance_after_last_supersession_check(*args, **kwargs):
            result = notes(*args, **kwargs)
            self.advance_default()
            return result

        with (patch.object(rc, 'release_notes', side_effect=advance_after_last_supersession_check),
              self.assertRaisesRegex(rc.ReleaseError, 'Default branch moved before source snapshot')):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.ledger, ledger)
        self.assertEqual(self.gh.ledger_writes, writes)
        self.assertEqual(self.gh.writes, [])

    def test_automatic_beta_rejects_newer_source_snapshot(self):
        self._reject_newer_automatic_source_snapshot(False)

    def test_scheduled_nightly_rejects_newer_source_snapshot(self):
        self._reject_newer_automatic_source_snapshot(True)

    def test_automatic_source_snapshot_rejects_missing_or_nonobject_ref(self):
        self.automatic_build()
        ledger = copy.deepcopy(self.gh.ledger)
        writes = copy.deepcopy(self.gh.ledger_writes)
        notes, api = rc.release_notes, self.gh.api
        captured = [False]
        for response in (None, [], {}, {"object": None}, {"object": []}, {"object": "invalid"}):
            captured[0] = False

            def finish_notes(*args, **kwargs):
                result = notes(*args, **kwargs)
                captured[0] = True
                return result

            def malformed_capture(path, *args, response=response, **kwargs):
                if captured[0] and path == "git/ref/heads/main":
                    return response
                return api(path, *args, **kwargs)

            with (self.subTest(response=response),
                  patch.object(rc, "release_notes", side_effect=finish_notes),
                  patch.object(self.gh, "api", side_effect=malformed_capture),
                  self.assertRaisesRegex(rc.ReleaseError, "Default branch moved before source snapshot")):
                lifecycle.publish_versioned(self.args)
            self.assertEqual(self.gh.ledger, ledger)
            self.assertEqual(self.gh.ledger_writes, writes)
            self.assertEqual(self.gh.writes, [])

    def _release_creation_fixture(self, recover, api_repo=REPO):
        reader = Mock()
        reader.json.side_effect = lambda path: (
            copy.deepcopy(self.gh.releases[int(path.split('/')[1])])
            if path.startswith('releases/') else self.gh.api(path))
        reader.pages.side_effect = self.gh.pages

        def create(body):
            result = self.gh.api('releases', 'POST', body)
            if recover:
                self.gh.releases[result['id']].update(
                    published_at=None, author={'id': 41898282}, assets=[],
                    url=f"https://api.github.com/repos/{api_repo}/releases/{result['id']}",
                )
                raise rc.AmbiguousCreate('response lost')
            return result

        return reader, create

    def _reject_automatic_source_move_after_upload(self, scheduled, recover, rename=False, api_repo=REPO):
        plan = self.build_schedule() if scheduled else self.automatic_build()
        upload = self.gh.upload
        reader, create = self._release_creation_fixture(recover, api_repo)

        def move_source(*args, **kwargs):
            result = upload(*args, **kwargs)
            if rename:
                self.gh.info['default_branch'] = 'replacement'
            else:
                self.advance_default()
            return result

        with (patch.object(self.gh, 'create_release_once', side_effect=create) as called,
              patch.object(self.gh, 'upload', side_effect=move_source),
              patch.object(rc, 'CreateReadback', return_value=reader),
              self.assertRaisesRegex(rc.ReleaseError, 'Automatic publication default (branch|source) changed')):
            lifecycle.publish_versioned(self.args)
        called.assert_called_once()
        draft = next(r for r in self.gh.releases.values() if r['tag_name'] == plan['tag'])
        self.assertTrue(draft['draft'])
        self.assertTrue(self.gh.assets[draft['id']])
        self.assertEqual(self.gh.ledger['publication_floor'], plan['build_number'])
        self.assertEqual(len(self.gh.ledger_writes), 2)
        self.assertFalse(any(method == 'PATCH' for _, method, _ in self.gh.writes))

    def test_automatic_beta_rechecks_source_after_upload(self):
        self._reject_automatic_source_move_after_upload(False, False)

    def test_reconciled_automatic_beta_rechecks_source_after_upload(self):
        self._reject_automatic_source_move_after_upload(False, True)

    def test_scheduled_nightly_rechecks_source_after_upload(self):
        self._reject_automatic_source_move_after_upload(True, False)

    def test_automatic_beta_rechecks_default_name_after_upload(self):
        self._reject_automatic_source_move_after_upload(False, False, rename=True)

    def test_manual_rc_preserves_permitted_historical_source(self):
        self.start_run('rc', 100)
        lifecycle.prepare(self.args)
        plan = self.build_current()
        self.advance_default()
        result = lifecycle.publish_versioned(self.args)
        self.assertEqual(result['status'], 'published')
        self.assertEqual(result['tag'], plan['tag'])
        self.assertEqual(self.gh.refs[plan['tag']]['object']['sha'], SHA)

    def test_early_and_late_supersession_preserve_reservation_without_publication(self):
        plan = self.automatic_build()
        ledger = copy.deepcopy(self.gh.ledger)
        original = lifecycle.verify_receipts
        for late in (True, False):
            self.gh.default_head = SHA
            self.gh.successors = []

            def advance_after_receipts(*args):
                result = original(*args)
                self.advance_default()
                return result

            if not late:
                self.advance_default()
            with patch.object(
                lifecycle, "verify_receipts", side_effect=advance_after_receipts
            ):
                result = lifecycle.publish_versioned(self.args)
            self.assertEqual(result["status"], "superseded")
            self.assertEqual(self.gh.ledger, ledger)
            self.assertEqual(json.loads(lifecycle.PLAN.read_bytes()), plan)
            self.assertEqual(len(self.gh.ledger_writes), 1)
            self.assertEqual(self.gh.writes, [])
            self.assertFalse(rc.EVIDENCE.exists())

    def test_unproven_replacement_fails_before_floor_and_tag(self):
        self.automatic_build()
        ledger = copy.deepcopy(self.gh.ledger)
        self.advance_default()
        self.gh.successors = []
        with self.assertRaisesRegex(rc.ReleaseError, "one proven replacement"):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.ledger, ledger)
        self.assertEqual(self.gh.writes, [])
        self.assertFalse(rc.EVIDENCE.exists())

    def test_supersession_does_not_hide_a_previously_consumed_plan(self):
        plan = self.automatic_build()
        state.begin_publication(self.gh, plan, 99)
        self.advance_default()
        with self.assertRaisesRegex(rc.ReleaseError, "publication floor"):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.ledger["publication_floor"], plan["build_number"])
        self.assertEqual(self.gh.writes, [])
        self.assertFalse(rc.EVIDENCE.exists())

    def test_post_guard_tag_failure_consumes_floor_without_retry_or_false_skip(self):
        plan = self.automatic_build()
        original = self.gh.api
        attempts = []

        def denied_tag(path, method="GET", body=None):
            if path == "git/refs" and method == "POST":
                attempts.append(body)
                self.advance_default()
                raise rc.GitHubError("POST git/refs: HTTP 403")
            return original(path, method, body)

        with (
            patch.object(self.gh, "api", side_effect=denied_tag),
            self.assertRaisesRegex(rc.GitHubError, "403"),
        ):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.gh.ledger["publication_floor"], plan["build_number"])
        self.assertEqual(len(self.gh.ledger_writes), 2)
        self.assertNotIn(plan["tag"], self.gh.refs)

    def test_publisher_termination_during_upload_stops_before_public_release(self):
        plan = self.automatic_build()
        verify = rc.verify_uploaded_asset
        changed = []

        def terminate_during_readback(*args, **kwargs):
            result = verify(*args, **kwargs)
            if not changed:
                changed.append(True)
                self.gh.runs[99].update(status="completed", conclusion="cancelled")
            return result

        with (
            patch.object(rc, "verify_uploaded_asset", side_effect=terminate_during_readback),
            self.assertRaisesRegex(rc.ReleaseError, "not active"),
        ):
            lifecycle.publish_versioned(self.args)
        draft = next(release for release in self.gh.releases.values()
                     if release["tag_name"] == plan["tag"])
        self.assertTrue(draft["draft"])
        self.assertTrue(self.gh.assets[draft["id"]])
        self.assertFalse(any(method == "PATCH" for _, method, _ in self.gh.writes))

    def test_publisher_termination_during_final_tag_read_stops_before_public_release(self):
        """The exact-attempt callback catches termination after the final tag read."""
        plan = self.automatic_build()
        state = {"reads": 0, "events": [], "plan": plan, "tag_path": f"git/ref/tags/{plan['tag']}"}
        with (
            patch.object(self.gh, "api",
                         side_effect=terminate_after_final_tag_read(self.gh, state, self.gh.api)),
            patch.object(self.gh, "pages",
                         side_effect=record_full_publisher_validation(self.gh, state, self.gh.pages)),
            self.assertRaisesRegex(rc.ReleaseError, "not active"),
        ):
            lifecycle.publish_versioned(self.args)

        # One exact-attempt window, then the withdrawal's read of the tag it removes.
        self.assertEqual(state["reads"], 2)
        self.assertEqual(state["events"], ["full-publisher-validation", "tag", "attempt"])
        self.assertNotIn("aggregate", state["events"],
                         "the post-tag publisher check must remain a single exact-attempt read")
        draft = next(release for release in self.gh.releases.values()
                     if release["tag_name"] == plan["tag"])
        self.assertTrue(draft["draft"])
        self.assertTrue(self.gh.assets[draft["id"]])
        self.assertFalse(any(method == "PATCH" for _, method, _ in self.gh.writes))

    def reject_workflow_drift_without_publication(self, publish):
        """Keep an allocated plan reusable when a known permission failure is found."""
        self.gh.default_head = "b" * 40
        self.gh.github_directories[self.gh.default_head][0]["sha"] = "d" * 40
        ledger = copy.deepcopy(self.gh.ledger)
        ledger_writes = copy.deepcopy(self.gh.ledger_writes)
        writes = copy.deepcopy(self.gh.writes)
        with self.assertRaisesRegex(rc.ReleaseError, "workflows differ"):
            publish()
        self.assertEqual(self.gh.ledger, ledger)
        self.assertEqual(self.gh.ledger_writes, ledger_writes)
        self.assertEqual(self.gh.writes, writes)
        self.assertNotIn("v1.2.3", self.gh.refs)

    def test_manual_beta_and_rc_workflow_drift_preserves_publication_floor(self):
        for channel, run_id in (("beta", 100), ("rc", 101)):
            with self.subTest(channel=channel):
                self.gh.default_head = SHA
                self.start_run(channel, run_id)
                lifecycle.prepare(self.args)
                self.build_current()
                self.reject_workflow_drift_without_publication(
                    partial(lifecycle.publish_versioned, self.args)
                )
                self.assertFalse(rc.EVIDENCE.exists())

    def test_final_build_workflow_drift_preserves_rc_floor_and_evidence(self):
        candidate, _, _ = self.release_run("rc", 100)
        accepted = rc.EVIDENCE.read_bytes()
        self.start_run("stable", 101, candidate["tag"])
        lifecycle.prepare(self.args)
        self.build_current()
        self.reject_workflow_drift_without_publication(
            partial(lifecycle.publish_versioned, self.args)
        )
        self.assertEqual(rc.EVIDENCE.read_bytes(), accepted)

    def test_byte_promotion_workflow_drift_preserves_rc_floor(self):
        self.policy = policy("promote-bytes")
        self.gh.source_policies[SHA] = self.policy
        Path(rc.POLICY).write_bytes(rc.json_bytes(self.policy))
        candidate, _, _ = self.release_run("rc", 100)
        self.start_run("stable", 101, candidate["tag"])
        arguments = argparse.Namespace(repo=REPO, rc=candidate["tag"], run_id="101")
        with patch.object(rc, "GitHub", return_value=self.gh):
            self.reject_workflow_drift_without_publication(
                partial(rc.promote, arguments)
            )

    def reject_missing_notes_without_mutation(self, operation):
        """Invalid notes cannot replace retained evidence or advance the floor."""
        ledger = copy.deepcopy(self.gh.ledger)
        ledger_writes = copy.deepcopy(self.gh.ledger_writes)
        writes = copy.deepcopy(self.gh.writes)
        evidence = rc.EVIDENCE.read_bytes() if rc.EVIDENCE.exists() else None
        with (
            patch.object(
                rc, "release_notes", side_effect=rc.ReleaseError("missing notes")
            ),
            self.assertRaisesRegex(rc.ReleaseError, "missing notes"),
        ):
            operation()
        self.assertEqual(self.gh.ledger, ledger)
        self.assertEqual(self.gh.ledger_writes, ledger_writes)
        self.assertEqual(self.gh.writes, writes)
        current = rc.EVIDENCE.read_bytes() if rc.EVIDENCE.exists() else None
        self.assertEqual(current, evidence)

    def test_candidate_notes_fail_before_evidence_or_publication_floor(self):
        for channel, run_id in (("beta", 100), ("rc", 101), ("nightly", 102)):
            with self.subTest(channel=channel):
                self.start_run(channel, run_id)
                lifecycle.prepare(self.args)
                self.build_current()
                self.reject_missing_notes_without_mutation(
                    partial(lifecycle.publish_versioned, self.args)
                )

    def test_final_build_notes_fail_before_replacing_rc_evidence(self):
        candidate, _, _ = self.release_run("rc", 100)
        self.start_run("stable", 101, candidate["tag"])
        lifecycle.prepare(self.args)
        self.build_current()
        self.reject_missing_notes_without_mutation(
            partial(lifecycle.publish_versioned, self.args)
        )

    def test_byte_promotion_notes_fail_before_advancing_rc_floor(self):
        self.policy = policy("promote-bytes")
        self.gh.source_policies[SHA] = self.policy
        Path(rc.POLICY).write_bytes(rc.json_bytes(self.policy))
        candidate, _, _ = self.release_run("rc", 100)
        self.start_run("stable", 101, candidate["tag"])
        arguments = argparse.Namespace(repo=REPO, rc=candidate["tag"], run_id="101")
        with patch.object(rc, "GitHub", return_value=self.gh):
            self.reject_missing_notes_without_mutation(partial(rc.promote, arguments))

    def test_workflow_change_after_floor_write_still_cannot_create_tag(self):
        lifecycle.prepare(self.args)
        plan = self.build_current()
        original = lifecycle.begin_publication

        def advance_after_floor(*args):
            original(*args)
            self.gh.default_head = "b" * 40
            self.gh.github_directories[self.gh.default_head][0]["sha"] = "d" * 40

        with (
            patch.object(
                lifecycle, "begin_publication", side_effect=advance_after_floor
            ),
            self.assertRaisesRegex(rc.ReleaseError, "workflows differ"),
        ):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.ledger["publication_floor"], plan["build_number"])
        self.assertEqual(self.gh.writes, [])
        self.assertNotIn(plan["tag"], self.gh.refs)

    def test_stale_request_rejects_before_reserving(self):
        Path(os.environ["GITHUB_EVENT_PATH"]).write_text(
            json.dumps({"inputs": {"channel": "beta", "expected_sha": "b" * 40}}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(rc.ReleaseError, "changed since dispatch"):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.ledger_writes, [])

    def test_real_beta_rc_final_cycle_has_exact_versions_and_fresh_final_hashes(self):
        self.declare_json_artifact()
        beta, beta_plan, beta_manifest = self.release_run("beta", 100)
        candidate, rc_plan, rc_manifest = self.release_run("rc", 101)
        stable, final_plan, final_manifest = self.release_run(
            "stable", 102, candidate["tag"]
        )
        self.assertEqual(beta["tag"], "v1.2.3-beta.1")
        self.assertTrue(candidate["tag"].startswith("v1.2.3-rc."))
        self.assertEqual(stable["tag"], "v1.2.3")
        self.assertLess(beta_plan["build_number"], rc_plan["build_number"])
        self.assertLess(rc_plan["build_number"], final_plan["build_number"])
        self.assertEqual(final_plan["source_sha"], rc_plan["source_sha"])
        self.assertEqual(final_manifest["derived_from_rc"]["tag"], candidate["tag"])
        self.assertEqual(
            final_manifest["derived_from_rc"]["manifest_sha256"],
            rc.digest(rc.json_bytes(rc_manifest)),
        )
        self.assertEqual(final_manifest["derived_from_rc"]["run_id"], 101)

        def package_hash(manifest):
            return next(
                item["sha256"]
                for item in manifest["assets"]
                if item["name"] == "app.json"
            )

        self.assertEqual(
            len(
                {
                    package_hash(beta_manifest),
                    package_hash(rc_manifest),
                    package_hash(final_manifest),
                }
            ),
            3,
        )
        stable_release = next(
            item for item in self.gh.releases.values() if item["tag_name"] == "v1.2.3"
        )
        self.assertFalse(stable_release["prerelease"])
        self.assertFalse(stable_release["draft"])
        self.assertEqual(stable_release["make_latest"], "true")
        rc.validate_manifest(
            rc.json_bytes(final_manifest), REPO, "v1.2.3", allow_final=True
        )
        encoded = rc.json_bytes(final_manifest)
        with self.assertRaisesRegex(rc.ReleaseError, "Only release candidates"):
            rc.validate_manifest(encoded, REPO, "v1.2.3")

    def test_final_build_preparation_accepts_authenticated_preproducer_receipt(self):
        candidate, _, manifest = self.release_run("rc", 100)
        raw = rewrite_retained_receipt(self, manifest, lambda value: value.pop("producer"))
        self.start_run("stable", 101, candidate["tag"])
        prepared = lifecycle.prepare(self.args)
        self.assertEqual(prepared["build"], "true")
        entry = self.gh.ledger["plans"]["101"]
        self.assertEqual(entry["parent"], {
            "tag": candidate["tag"], "manifest_sha256": rc.digest(raw),
            "source_sha": SHA, "run_id": 100})

    def test_final_build_rejects_legacy_rc_before_allocating(self):
        self.start_run("stable", 100, legacy_tests.RC_TAG)
        # Model the real migration: legacy RC exists at old source SHA, while the
        # versioning policy and workflow are introduced by a later commit.
        new_sha = "b" * 40
        self.gh.source_policies[SHA] = legacy_tests.policy()
        self.gh.source_policies[new_sha] = self.policy
        self.gh.runs[100]["head_sha"] = new_sha
        self.gh.jobs_by_run[100] = [{**self.gh.jobs[0], "head_sha": new_sha}]
        event = {
            "inputs": {
                "channel": "stable",
                "expected_sha": new_sha,
                "rc_tag": legacy_tests.RC_TAG,
            }
        }
        Path(os.environ["GITHUB_EVENT_PATH"]).write_text(
            json.dumps(event), encoding="utf-8"
        )
        with (
            patch.object(rc, "checked_out_sha", return_value=new_sha),
            self.assertRaisesRegex(rc.ReleaseError, "accepted RC at current HEAD"),
        ):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.ledger_writes, [])
        self.assertEqual(self.gh.writes, [])

    def test_final_build_rejects_later_source_or_recipe_even_with_same_policy(self):
        candidate, _, _ = self.release_run("rc", 100)
        self.start_run("stable", 101, candidate["tag"])
        new_sha = "b" * 40
        self.gh.source_policies[new_sha] = copy.deepcopy(self.policy)
        self.gh.runs[101]["head_sha"] = new_sha
        self.gh.jobs_by_run[101] = [{**self.gh.jobs[0], "head_sha": new_sha}]
        Path(os.environ["GITHUB_EVENT_PATH"]).write_text(
            json.dumps(
                {
                    "inputs": {
                        "channel": "stable",
                        "expected_sha": new_sha,
                        "rc_tag": candidate["tag"],
                    }
                }
            ),
            encoding="utf-8",
        )
        writes = copy.deepcopy(self.gh.writes)
        allocations = copy.deepcopy(self.gh.ledger_writes)
        with (
            patch.object(rc, "checked_out_sha", return_value=new_sha),
            self.assertRaisesRegex(rc.ReleaseError, "accepted RC at current HEAD"),
        ):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.writes, writes)
        self.assertEqual(self.gh.ledger_writes, allocations)

    def test_final_rechecks_gate_and_publishes_without_environment_reviewers(self):
        candidate, _, _ = self.release_run("rc", 100)
        self.start_run("stable", 101, candidate["tag"])
        lifecycle.prepare(self.args)
        self.build_current()
        previous = copy.deepcopy(self.gh.writes)
        self.gh.jobs[0]["conclusion"] = "failure"
        with self.assertRaisesRegex(rc.ReleaseError, "Release gate"):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.writes, previous)
        self.gh.jobs[0]["conclusion"] = "success"
        self.gh.environment["protection_rules"] = []
        self.assertEqual(
            lifecycle.publish_versioned(self.args)["status"], "published"
        )

    def test_final_publication_still_requires_the_release_environment(self):
        candidate, _, _ = self.release_run("rc", 100)
        self.start_run("stable", 101, candidate["tag"])
        lifecycle.prepare(self.args)
        self.build_current()
        previous = copy.deepcopy(self.gh.writes)
        self.gh.environment = {"name": "production"}
        with self.assertRaisesRegex(rc.ReleaseError, "environment is missing"):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.writes, previous)

    def test_final_toolchain_drift_blocks_before_publication(self):
        candidate, _, _ = self.release_run("rc", 100)
        self.start_run("stable", 101, candidate["tag"])
        lifecycle.prepare(self.args)
        self.build_current()
        input_path = Path(self.args.assets) / "release-inputs-linux.json"
        inputs = json.loads(input_path.read_bytes())
        inputs["toolchain"]["rustc"] = "rustc unexpected different compiler"
        input_path.write_bytes(rc.json_bytes(inputs))
        previous = copy.deepcopy(self.gh.writes)
        allocations = copy.deepcopy(self.gh.ledger_writes)
        with self.assertRaisesRegex(
            rc.ReleaseError, "toolchain differs from accepted RC"
        ):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.writes, previous)
        self.assertEqual(self.gh.ledger_writes, allocations)

    def test_changed_rc_bytes_or_evidence_block_final_before_reservation(self):
        candidate, _, _ = self.release_run("rc", 100)
        self.start_run("stable", 101, candidate["tag"])
        release_id = next(
            key
            for key, value in self.gh.releases.items()
            if value["tag_name"] == candidate["tag"]
        )
        payload_id = next(
            item["id"]
            for item in self.gh.assets[release_id]
            if item["name"] == "app.json"
        )
        original = self.gh.files[payload_id]
        self.gh.files[payload_id] = b"x" * len(original)
        writes = copy.deepcopy(self.gh.writes)
        reservations = copy.deepcopy(self.gh.ledger_writes)
        with self.assertRaisesRegex(rc.ReleaseError, "checksum mismatch"):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.writes, writes)
        self.assertEqual(self.gh.ledger_writes, reservations)
        self.gh.files[payload_id] = original
        self.gh.evidence_by_run[100][0]["expired"] = True
        with self.assertRaisesRegex(rc.ReleaseError, "evidence"):
            lifecycle.prepare(self.args)
        self.assertEqual(self.gh.writes, writes)

    def test_metadata_mismatch_fails_even_with_valid_payload_receipt(self):
        self.declare_json_artifact()
        self.start_run("beta", 100)
        lifecycle.prepare(self.args)
        self.build_current()
        assets = Path(self.args.assets)
        (assets / "release-inputs-linux.json").unlink()
        (assets / "app.json").write_text('{"version":"wrong-version"}')
        receipt.create_receipt(
            lifecycle.PLAN,
            self.root / ".release-inputs.json",
            assets,
            assets / "release-inputs-linux.json",
        )
        with self.assertRaisesRegex(ValueError, "Artifact field mismatch"):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.writes, [])

    def test_publish_tag_collision_never_relabels_already_built_payloads(self):
        self.start_run("beta", 100)
        lifecycle.prepare(self.args)
        plan = self.build_current()
        self.gh.refs[plan["tag"]] = {
            "ref": f"refs/tags/{plan['tag']}",
            "object": {"type": "commit", "sha": "b" * 40},
        }
        with self.assertRaisesRegex(rc.ReleaseError, "carries no release"):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(self.gh.writes, [])
        self.assertFalse(any(tag.endswith("beta.2") for tag in self.gh.refs))

    def test_plan_receipt_source_and_effective_digest_tampering_never_publish(self):
        self.start_run("beta", 100)
        lifecycle.prepare(self.args)
        self.build_current()
        receipt_path = Path(self.args.assets) / "release-inputs-linux.json"
        raw = receipt_path.read_bytes()
        for field, value in (
            ("plan_sha256", "0" * 64),
            ("source_sha", "b" * 40),
            ("effective_inputs_sha256", "0" * 64),
        ):
            body = json.loads(raw)
            body[field] = value
            # NOSONAR(S2083) tampers the staged receipt this fixture created, at its own path.
            receipt_path.write_bytes(rc.json_bytes(body))
            with self.subTest(field=field), self.assertRaises(ValueError):
                lifecycle.publish_versioned(self.args)
            self.assertEqual(self.gh.writes, [])
        # NOSONAR(S2083) restores the same staged receipt this fixture created.
        receipt_path.write_bytes(raw)

    def test_old_allocator_cannot_publish_a_versioned_policy(self):
        arguments = argparse.Namespace(
            repo=REPO,
            channel="beta",
            version="1.2.3",
            sha=SHA,
            run_id=99,
            run_attempt=1,
            sequence=None,
            assets=self.args.assets,
        )
        with (
            patch.object(rc, "GitHub", return_value=self.gh),
            self.assertRaisesRegex(rc.ReleaseError, "frozen-plan publisher"),
        ):
            rc.candidate(arguments)
        self.assertEqual(self.gh.writes, [])

    def test_byte_promotion_rejects_final_build_rc(self):
        candidate, _, _ = self.release_run("rc", 100)
        self.start_run("stable", 101, candidate["tag"])
        before = copy.deepcopy(self.gh.writes)
        arguments = argparse.Namespace(repo=REPO, rc=candidate["tag"], run_id="101")
        with (
            patch.object(rc, "GitHub", return_value=self.gh),
            self.assertRaisesRegex(rc.ReleaseError, "separately validated final build"),
        ):
            rc.promote(arguments)
        self.assertEqual(self.gh.writes, before)

    def test_real_upload_boundary_accepts_versioned_private_staging_only(self):
        with tempfile.TemporaryDirectory(prefix="release-versioned-") as temp:
            path = Path(temp).resolve() / "app.bin"
            path.write_bytes(b"package")
            gh = rc.GitHub(REPO)
            resolved_gh = "/reviewed/bin/gh"
            with (
                patch.object(rc, "resolve_executable", return_value=resolved_gh),
                patch.object(
                    rc,
                    "run_process",
                    return_value=subprocess.CompletedProcess(
                    [],
                    0,
                    b'HTTP/2.0 201 Created\r\n\r\n{"id": 10, "name": "app.bin", "state": "uploaded", "size": 7}',
                    b"",
                    ),
                ) as run,
                patch.object(gh, "pages", return_value=[
                    {"id": 10, "name": "app.bin", "state": "uploaded", "size": 7}
                ]),
            ):
                gh.upload("v1.2.3-beta.1", path, release_id=11)
            self.assertEqual(run.call_args.args[0][0], resolved_gh)
            self.assertEqual(run.call_args.args[0][1:3], ["api", "--hostname"])


    def test_create_response_loss_keeps_original_manifest_and_one_post(self):
        lifecycle.prepare(self.args)
        self.build_current()
        before = copy.deepcopy(self.gh.__dict__)
        with patch.object(lifecycle, "datetime") as clock:
            clock.now.return_value = datetime(2026, 9, 12, tzinfo=timezone.utc)
            normal = lifecycle.publish_versioned(self.args)
            expected = rc.EVIDENCE.read_bytes()
            self.gh.__dict__ = copy.deepcopy(before)
            reader = Mock()

            def read(path):
                if path.startswith("releases/"):
                    return copy.deepcopy(self.gh.releases[int(path.split("/")[1])])
                return self.gh.api(path)

            reader.json.side_effect = read
            reader.pages.side_effect = self.gh.pages

            def lose_response(body):
                release = self.gh.api("releases", "POST", body)
                self.gh.releases[release["id"]].update(
                    published_at=None, author={"id": 41898282}, assets=[],
                    url=f"https://api.github.com/repos/{REPO}/releases/{release['id']}",
                )
                raise rc.AmbiguousCreate("response lost")

            with (patch.object(self.gh, "create_release_once", side_effect=lose_response) as create,
                  patch.object(rc, "CreateReadback", return_value=reader)):
                recovered = lifecycle.publish_versioned(self.args)
            create.assert_called_once()
        self.assertEqual(recovered, normal)
        self.assertEqual(rc.EVIDENCE.read_bytes(), expected)
        self.assertEqual(sum(path == "releases" and method == "POST" for path, method, _ in self.gh.writes), 1)
        self.assertEqual(sum(method == "PATCH" for _, method, _ in self.gh.writes), 1)
        self.assertTrue(any(self.gh.assets.values()))
        # A later call must still hit the consumed-floor guard, not this callback.
        with self.assertRaisesRegex(rc.ReleaseError, "publication floor"):
            lifecycle.publish_versioned(self.args)

    def test_create_reconciliation_does_not_waive_uploaded_bytes(self):
        lifecycle.prepare(self.args)
        self.build_current()
        self.gh.corrupt_upload = True
        reader = Mock()
        reader.json.side_effect = lambda path: (
            copy.deepcopy(self.gh.releases[int(path.split('/')[1])])
            if path.startswith('releases/') else self.gh.api(path))
        reader.pages.side_effect = self.gh.pages

        def lose_response(body):
            created = self.gh.api('releases', 'POST', body)
            self.gh.releases[created['id']].update(
                published_at=None, author={'id': 41898282}, assets=[],
                url=f"https://api.github.com/repos/{REPO}/releases/{created['id']}",
            )
            raise rc.AmbiguousCreate('response lost')

        with (patch.object(self.gh, 'create_release_once', side_effect=lose_response) as create,
              patch.object(rc, 'CreateReadback', return_value=reader),
              self.assertRaisesRegex(rc.ReleaseError, "^Release asset size or checksum mismatch$")):
            lifecycle.publish_versioned(self.args)
        create.assert_called_once()
        self.assertFalse(any(method == "PATCH" for _, method, _ in self.gh.writes))


    def _reject_tag_move_after_upload(self, recover):
        lifecycle.prepare(self.args)
        plan = self.build_current()
        upload = self.gh.upload
        reader, create = self._release_creation_fixture(recover)

        def move_tag(*args, **kwargs):
            result = upload(*args, **kwargs)
            self.gh.refs[plan['tag']] = {
                "ref": f"refs/tags/{plan['tag']}",
                "object": {"type": "commit", "sha": "b" * 40},
            }
            return result

        with (patch.object(self.gh, 'create_release_once', side_effect=create),
              patch.object(self.gh, 'upload', side_effect=move_tag),
              patch.object(rc, 'CreateReadback', return_value=reader),
              self.assertRaisesRegex(rc.ReleaseError, 'created at another commit')):
            lifecycle.publish_versioned(self.args)
        self.assertEqual(
            self.gh.refs[plan['tag']]['object']['sha'], 'b' * 40,
            "a tag another writer owns was not overwritten or removed",
        )
        draft = next(r for r in self.gh.releases.values() if r['tag_name'] == plan['tag'])
        self.assertTrue(draft['draft'])
        self.assertTrue(self.gh.assets[draft['id']])
        self.assertFalse(any(method == 'PATCH' for _, method, _ in self.gh.writes))

    def test_ordinary_publish_rechecks_tag_after_verified_uploads(self):
        self._reject_tag_move_after_upload(False)

    def test_reconciled_publish_rechecks_tag_after_verified_uploads(self):
        self._reject_tag_move_after_upload(True)

    def test_create_reconciliation_rejects_changed_default_branch(self):
        lifecycle.prepare(self.args)
        plan = self.build_current()
        reader = Mock()
        reader.json.side_effect = lambda path: (
            copy.deepcopy(self.gh.releases[int(path.split('/')[1])])
            if path.startswith('releases/') else self.gh.api(path))
        reader.pages.side_effect = self.gh.pages

        def lose_response(body):
            result = self.gh.api('releases', 'POST', body)
            self.gh.releases[result['id']].update(
                published_at=None, author={'id': 41898282}, assets=[],
                url=f"https://api.github.com/repos/{REPO}/releases/{result['id']}",
            )
            self.gh.info['default_branch'] = 'other'
            raise rc.AmbiguousCreate('response lost')

        with (patch.object(self.gh, 'create_release_once', side_effect=lose_response),
              patch.object(rc, 'CreateReadback', return_value=reader),
              self.assertRaisesRegex(rc.ReleaseError, 'Create readback default branch changed')):
            lifecycle.publish_versioned(self.args)
        draft = next(r for r in self.gh.releases.values() if r['tag_name'] == plan['tag'])
        self.assertTrue(draft['draft'])
        self.assertFalse(self.gh.assets.get(draft['id']))
        self.assertFalse(any(method == 'PATCH' for _, method, _ in self.gh.writes))

    def _reject_tag_move_during_final_source_confirmation(self, recover, api_repo=REPO):
        plan = self.automatic_build()
        reader, create = self._release_creation_fixture(recover, api_repo)
        api = self.gh.api
        callback_reads = []

        def move_tag(path, *args, **kwargs):
            result = api(path, *args, **kwargs)
            draft = next((r for r in self.gh.releases.values() if r['tag_name'] == plan['tag']), None)
            if path == 'git/ref/heads/main' and draft and self.gh.assets[draft['id']] and not callback_reads:
                callback_reads.append(path)
                self.gh.refs[plan['tag']]['object']['sha'] = 'b' * 40
            return result

        with (patch.object(self.gh, 'create_release_once', side_effect=create) as called,
              patch.object(self.gh, 'api', side_effect=move_tag),
              patch.object(rc, 'CreateReadback', return_value=reader),
              self.assertRaisesRegex(rc.ReleaseError, 'Tag moved before publication')):
            lifecycle.publish_versioned(self.args)
        called.assert_called_once()
        self.assertEqual(callback_reads, ['git/ref/heads/main'])
        draft = next(r for r in self.gh.releases.values() if r['tag_name'] == plan['tag'])
        self.assertTrue(draft['draft'])
        self.assertTrue(self.gh.assets[draft['id']])
        self.assertEqual(self.gh.refs[plan['tag']]['object']['sha'], 'b' * 40)
        self.assertEqual(self.gh.ledger['publication_floor'], plan['build_number'])
        self.assertEqual(len(self.gh.ledger_writes), 2)
        self.assertFalse(any(method == 'PATCH' for _, method, _ in self.gh.writes))

    def test_ordinary_publish_refuses_tag_moved_during_final_source_confirmation(self):
        self._reject_tag_move_during_final_source_confirmation(False)

    def test_reconciled_publish_refuses_tag_moved_during_final_source_confirmation(self):
        self._reject_tag_move_during_final_source_confirmation(True)


    def test_mixed_case_reconciliation_keeps_manifest_and_one_create(self):
        lifecycle.prepare(self.args)
        self.build_current()
        before = copy.deepcopy(self.gh.__dict__)
        with patch.object(lifecycle, "datetime") as clock:
            clock.now.return_value = datetime(2026, 9, 12, tzinfo=timezone.utc)
            normal = lifecycle.publish_versioned(self.args)
            expected = rc.EVIDENCE.read_bytes()
            self.gh.__dict__ = copy.deepcopy(before)
            reader, create = self._release_creation_fixture(True, 'Example/Project')
            with (patch.object(self.gh, 'create_release_once', side_effect=create) as called,
                  patch.object(rc, 'CreateReadback', return_value=reader) as readback):
                recovered = lifecycle.publish_versioned(self.args)
            called.assert_called_once()
            readback.assert_called_once_with(REPO)
        self.assertEqual(self.gh.repo, REPO)
        self.assertEqual(recovered, normal)
        self.assertEqual(rc.EVIDENCE.read_bytes(), expected)
        self.assertEqual(sum(path == 'releases' and method == 'POST' for path, method, _ in self.gh.writes), 1)
        self.assertEqual(sum(method == 'PATCH' for _, method, _ in self.gh.writes), 1)
        self.assertTrue(any(self.gh.assets.values()))
        release_id = next(r['id'] for r in self.gh.releases.values() if r['tag_name'] == recovered['tag'])
        self.assertEqual(self.gh.releases[release_id]['url'],
                         f'https://api.github.com/repos/Example/Project/releases/{release_id}')
        with self.assertRaisesRegex(rc.ReleaseError, 'publication floor'):
            lifecycle.publish_versioned(self.args)

    def test_mixed_case_reconciliation_still_checks_final_tag(self):
        self._reject_tag_move_during_final_source_confirmation(True, 'Example/Project')
        self.assertEqual(self.gh.repo, REPO)

    def test_mixed_case_reconciliation_still_checks_final_source(self):
        self._reject_automatic_source_move_after_upload(False, True, api_repo='Example/Project')
        self.assertEqual(self.gh.repo, REPO)


class UnevaluatedProvenanceTests(unittest.TestCase):
    """A release that publishes past a leg no runner was placed on says which."""

    def test_the_published_record_names_the_legs_it_did_not_check(self):
        with patch.dict(os.environ, {"UNELEVALUATED_LEGS":
                                     "unevaluated: 1 (owner/repo#check-0)"}):
            text = lifecycle.candidate_provenance(
                "owner/repo", "beta", SHA, 7, None)
        self.assertIn("unevaluated: 1 (owner/repo#check-0)", text)
        self.assertIn("no runner was assigned and no step started", text)

    def test_a_release_that_checked_everything_states_nothing_extra(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UNELEVALUATED_LEGS", None)
            text = lifecycle.candidate_provenance("owner/repo", "beta", SHA, 7, None)
        self.assertNotIn("unevaluated", text)


class PreparationTests(unittest.TestCase):
    def test_version_order_and_explicit_breaking_intent(self):
        self.assertEqual(
            prepare_version.choose_version("1.2.9", ["v1.2.9", "v1.2.10"]), "1.2.11"
        )
        self.assertEqual(
            prepare_version.choose_version("1.3.0", ["v1.2.9", "v1.3.0-beta.8"]),
            "1.3.0",
        )
        self.assertEqual(
            prepare_version.choose_version("1.3.0", [], bump="major"), "2.0.0"
        )
        with self.assertRaisesRegex(ValueError, "already has a stable"):
            prepare_version.choose_version("1.2.3", ["v1.2.3"], requested="1.2.3")


class PlanBaseTests(unittest.TestCase):
    """The prepare step's base check must read the authored file, not the placeholders."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "VERSION").write_text("1.2.3\n")
        self.manifests("0.0.0-state")

    def manifests(self, version):
        (self.root / "package.json").write_text(
            json.dumps({"name": "@example/product", "version": version}) + "\n"
        )
        (self.root / "package-lock.json").write_text(
            json.dumps({"name": "@example/product", "version": version,
                        "packages": {"": {"name": "@example/product", "version": version}}}) + "\n"
        )

    def policy(self, state_file=True):
        configuration = {
            "mode": "release",
            "repository": "example/product",
            "version_file": "VERSION",
            "versioning": {
                "schema": 1,
                "promotion": "promote-bytes",
                "files": [
                    {"path": "VERSION", "format": "text", "value": "package"},
                    {"path": "package.json", "format": "json", "field": "version",
                     "package": "@example/product"},
                    {"path": "package-lock.json", "format": "npm-lock",
                     "package": "@example/product"},
                ],
            },
        }
        if state_file:
            configuration["version_state"] = {"file": "VERSION"}
        return configuration

    def test_a_single_source_tree_prepares_while_its_inputs_carry_placeholders(self):
        self.assertIsNone(lifecycle.check_plan_base(self.root, self.policy(), "1.2.3"))
        self.assertEqual(json.loads((self.root / "package.json").read_text())["version"],
                         "0.0.0-state")
        self.assertEqual(json.loads((self.root / "package-lock.json").read_text())["version"],
                         "0.0.0-state")

    def test_an_authored_base_that_disagrees_with_the_plan_is_refused(self):
        policy = self.policy()
        with self.assertRaisesRegex(rc.ReleaseError,
                                    "authored version and the plan base disagree"):
            lifecycle.check_plan_base(self.root, policy, "1.2.4")

    def test_a_tree_without_version_state_still_compares_every_committed_input(self):
        policy = self.policy(state_file=False)
        with self.assertRaisesRegex(versions.VersionError,
                                    r"Version inputs do not match release plan:.*package\.json"):
            lifecycle.check_plan_base(self.root, policy, "1.2.3")
        self.manifests("1.2.3")
        self.assertIsNone(lifecycle.check_plan_base(self.root, self.policy(state_file=False), "1.2.3"))


def terminate_after_final_tag_read(gh, state, api):
    """Model a publisher that ends right after its first successful final tag read."""
    plan = state["plan"]

    def callback(path, method="GET", body=None):
        draft = next((release for release in gh.releases.values()
                      if release["tag_name"] == plan["tag"]), None)
        if path == "actions/runs/99/jobs" and draft and gh.assets[draft["id"]]:
            state["events"].append("full-publisher-validation")
        if "tag" in state["events"] and path in {"actions/runs/99", "actions/runs/99/jobs"}:
            state["events"].append("aggregate")
        result = api(path, method, body)
        if path == state["tag_path"] and draft and gh.assets[draft["id"]]:
            state["reads"] += 1
            if state["reads"] == 1:
                state["events"].append("tag")
                # The tag GET succeeds, but the publisher ends before the
                # exact-attempt GET which immediately precedes the PATCH.
                gh.runs[99].update(status="completed", conclusion="cancelled")
        elif path == "actions/runs/99/attempts/1" and state["events"]:
            state["events"].append("attempt")
        return result

    return callback


def record_full_publisher_validation(gh, state, pages):
    """Record the full-publisher-validation read, then delegate to the modelled pages."""

    def callback(path, field=None):
        draft = next((release for release in gh.releases.values()
                      if release["tag_name"] == state["plan"]["tag"]), None)
        if path == "actions/runs/99/attempts/1/jobs" and draft and gh.assets[draft["id"]]:
            state["events"].append("full-publisher-validation")
        return pages(path, field)

    return callback


def rewrite_retained_receipt(fixture, manifest, mutate):
    """Bind a historical receipt shape into its real synthetic immutable evidence."""
    gh = fixture.gh
    assets = gh.assets[next(key for key, value in gh.releases.items()
                           if value["tag_name"] == manifest["tag"])]
    asset = next(item for item in assets if item["name"] == "release-inputs-linux.json")
    receipt_data = json.loads(gh.files[asset["id"]])
    mutate(receipt_data)
    raw = rc.json_bytes(receipt_data)
    gh.files[asset["id"]] = raw
    asset.update(size=len(raw), digest="sha256:" + rc.digest(raw))
    for item in manifest["assets"]:
        if item["name"] == asset["name"]:
            item.update(size=len(raw), sha256=rc.digest(raw))
    for item in manifest["build_receipts"]:
        if item["name"] == asset["name"]:
            item["sha256"] = rc.digest(raw)
    manifest_raw = rc.json_bytes(manifest)
    declaration = next(item for item in assets if item["name"] == rc.MANIFEST)
    gh.files[declaration["id"]] = manifest_raw
    declaration.update(size=len(manifest_raw), digest="sha256:" + rc.digest(manifest_raw))
    gh.save_completed_evidence(manifest_raw)
    return manifest_raw


def compact_published_fixture(fixture, rc_tag=None):
    """Model GitHub's published projection; consumer tests do not run promotion."""
    from release_distribution import stable_distribution
    gh = fixture.gh
    release_id = (next(key for key, value in gh.releases.items() if value["tag_name"] == rc_tag)
                  if rc_tag else max(key for key, value in gh.releases.items() if "-rc." in value["tag_name"]))
    candidate_assets = gh.assets[release_id]
    candidate_raw = gh.files[next(item["id"] for item in candidate_assets if item["name"] == rc.MANIFEST)]
    candidate = json.loads(candidate_raw)
    compact = stable_distribution(candidate, candidate_raw)
    tag = compact["tag"]
    stable_id = next((key for key, value in gh.releases.items() if value["tag_name"] == tag), max(gh.releases) + 1)
    if stable_id not in gh.releases:
        gh.releases[stable_id] = {**gh.releases[release_id], "id": stable_id, "tag_name": tag, "prerelease": False}
    gh.refs[tag] = {"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": candidate["source_sha"]}}
    names = {item["name"] for item in compact["assets"]}
    projected = [(item["name"], gh.files[item["id"]]) for item in candidate_assets if item["name"] in names]
    projected.append((rc.MANIFEST, rc.json_bytes(compact)))
    gh.assets[stable_id] = []
    for name, raw in projected:
        asset_id = max(gh.files) + 1
        gh.files[asset_id] = raw
        gh.assets[stable_id].append({"id": asset_id, "name": name, "size": len(raw), "state": "uploaded",
                                   "digest": "sha256:" + rc.digest(raw)})
    return candidate, candidate_raw, compact, stable_id


class LegacyScheduledReuseTests(unittest.TestCase):
    """Keep schema-1 full-inventory reuse bound to exact manifest bytes."""

    def setUp(self):
        self.fixture = LifecycleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.result, self.plan, self.manifest = self.fixture.release_run("rc", 100)
        self.gh = self.fixture.gh
        self.gh.writes.clear()
        self.gh.ledger_writes.clear()
        self.gh.jobs_by_run[100] = [
            copy.deepcopy(self.gh.jobs[0]),
            {**self.gh.jobs[0], "name": "checks / CI gate"},
        ]
        for assets in self.gh.assets.values():
            for asset in assets:
                asset["digest"] = "sha256:" + rc.digest(self.gh.files[asset["id"]])
        self.asset = next(
            item for item in self.gh.assets[
                next(key for key, value in self.gh.releases.items()
                     if value["tag_name"] == self.result["tag"])
            ]
            if item["name"] == rc.MANIFEST
        )
        self.asset.pop("digest", None)

    def verify(self):
        lifecycle.verify_scheduled_reuse(
            self.gh, self.gh.info, self.manifest["source_policy"], self.plan,
            100, self.result["tag"],
        )

    def test_digestless_schema_one_manifest_reuse_is_accepted(self):
        self.verify()
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.ledger_writes, [])

    def test_digestless_payload_reuse_rechecks_source_attempt_after_download(self):
        release_assets = self.gh.assets[
            next(key for key, value in self.gh.releases.items()
                 if value["tag_name"] == self.result["tag"])
        ]
        payload = next(item for item in release_assets if item["name"] != rc.MANIFEST)
        payload.pop("digest", None)
        download = self.gh.download_asset

        def rerun_after_payload_read(path, output):
            download(path, output)
            if path == f"releases/assets/{payload['id']}":
                self.gh.runs[100]["run_attempt"] = 2

        with patch.object(self.gh, "download_asset", side_effect=rerun_after_payload_read), \
                self.assertRaisesRegex(
                    (ValueError, rc.ReleaseError),
                    "Source run was rerun; evidence is not from its latest attempt",
                ):
            self.verify()
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.ledger_writes, [])

    def test_digest_present_reuse_rechecks_source_attempt_after_evidence_read(self):
        artifact_id = self.gh.evidence_by_run[100][0]["id"]
        binary = self.gh.binary

        def rerun_after_evidence_read(path):
            data = binary(path)
            if path == f"actions/artifacts/{artifact_id}/zip":
                self.gh.runs[100]["run_attempt"] = 2
            return data

        with patch.object(self.gh, "binary", side_effect=rerun_after_evidence_read), \
                self.assertRaisesRegex(
                    (ValueError, rc.ReleaseError),
                    "Source run was rerun; evidence is not from its latest attempt",
                ):
            self.verify()
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.ledger_writes, [])

    def test_same_size_manifest_replacement_after_first_read_is_rejected(self):
        asset_id = self.asset["id"]
        original = self.gh.files[asset_id]
        self.assertIn(b'"run_id": 100', original)
        replacement = original.replace(b'"run_id": 100', b'"run_id": 101', 1)
        self.assertEqual(len(replacement), len(original))
        read = self.gh.binary
        changed = False

        def replace_after_initial_body(path):
            nonlocal changed
            data = read(path)
            if path == f"releases/assets/{asset_id}" and not changed:
                self.gh.files[asset_id] = replacement
                changed = True
            return data

        with patch.object(self.gh, "binary", side_effect=replace_after_initial_body), \
                self.assertRaisesRegex((ValueError, rc.ReleaseError), "size or checksum mismatch"):
            self.verify()
        self.assertTrue(changed)
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.ledger_writes, [])


class CompactConsumerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = LifecycleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.policy["versioning"]["promotion"] = "promote-bytes"
        self.fixture.gh.source_policies[SHA] = copy.deepcopy(self.fixture.policy)
        (self.fixture.root / ".release-policy.json").write_bytes(rc.json_bytes(self.fixture.policy))
        self.fixture.qualify_schedule_fixture()
        self.gh = self.fixture.gh
        self.manifest, self.raw, self.compact, self.stable_id = compact_published_fixture(self.fixture)
        self.gh.writes.clear()
        self.gh.ledger_writes.clear()

    def verify(self, stage=None):
        return lifecycle.read_verified_distribution(self.gh, self.compact["tag"], rc.json_bytes(self.compact), stage=stage)

    def test_compact_reuse_rechecks_source_attempt_after_nested_distribution_read(self):
        original = lifecycle.read_verified_distribution

        def rerun_after_nested_read(*args, **kwargs):
            result = original(*args, **kwargs)
            self.gh.runs[100]["run_attempt"] = 2
            return result

        with patch.object(lifecycle, "read_verified_distribution", side_effect=rerun_after_nested_read), \
                self.assertRaisesRegex(
                    (ValueError, rc.ReleaseError),
                    "Source run was rerun; evidence is not from its latest attempt",
                ):
            lifecycle.verify_scheduled_reuse(
                self.gh, self.gh.info, self.manifest["source_policy"],
                self.manifest["version_plan"], 100, self.compact["tag"],
            )
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.ledger_writes, [])

    def test_legacy_wrapper_streams_preproducer_receipt_but_strict_paths_reject_it(self):
        rewrite_retained_receipt(self.fixture, self.manifest, lambda value: value.pop("producer"))
        self.manifest, self.raw, self.compact, self.stable_id = compact_published_fixture(self.fixture)
        staged = []
        def transfer(path, output):
            destination = Path(output.name)
            self.assertEqual(list(destination.parent.iterdir()), [destination])
            output.write(self.gh.files[int(path.rsplit("/", 1)[-1])])
            staged.append(destination)
        with patch.object(self.gh, "download_asset", side_effect=transfer):
            manifest, proof = lifecycle.verified_rc(self.gh, self.manifest["tag"], self.gh.info, self.gh.runs[99])
        self.assertEqual(manifest, self.manifest)
        self.assertEqual(proof, {key: value for key, value in self.compact["rc_evidence"].items()
                                 if key != "run_attempt"})
        self.assertEqual(len(staged), len(self.manifest["assets"]))
        self.assertTrue(all(not path.exists() and not path.parent.exists() for path in staged))
        for strict in (lambda: lifecycle.read_verified_rc(self.gh, self.manifest["tag"]), self.verify):
            with self.subTest(resolver=strict), self.assertRaisesRegex(ValueError, "current package producer identity"):
                strict()
        self.assertEqual(self.gh.writes, [])

    def test_read_only_resolver_has_real_rc_proof_and_full_retained_stage(self):
        directory = self.fixture.root / "retained"
        directory.mkdir()
        manifest, raw, proof = lifecycle.read_verified_rc(self.gh, self.manifest["tag"], stage=directory)
        self.assertEqual((manifest, raw), (self.manifest, self.raw))
        self.assertEqual(proof, {"tag": self.manifest["tag"], "manifest_sha256": rc.digest(self.raw),
                                 "source_sha": SHA, "run_id": 100, "run_attempt": 1})
        self.assertEqual({path.name for path in directory.iterdir()}, {item["name"] for item in manifest["assets"]})
        self.assertEqual(self.gh.writes, [])

    def test_empty_payload_is_verified_and_staged_byte_for_byte(self):
        self.gh.releases.pop(self.stable_id)
        self.gh.assets.pop(self.stable_id)
        self.gh.refs.pop(self.compact["tag"])
        original = self.fixture.build_current
        def build_with_empty_payload():
            plan = original()
            assets = Path(self.fixture.args.assets)
            (assets / "release-inputs-linux.json").unlink()
            (assets / "empty.txt").write_bytes(b"")
            receipt.create_receipt(lifecycle.PLAN, self.fixture.root / ".release-inputs.json",
                                   assets, assets / "release-inputs-linux.json")
            return plan
        with patch.object(self.fixture, "build_current", side_effect=build_with_empty_payload):
            self.fixture.release_run("rc", 102)
        self.gh.jobs_by_run[102] = copy.deepcopy(self.gh.jobs_by_run[100])
        for release_assets in self.gh.assets.values():
            for item in release_assets:
                item["digest"] = "sha256:" + rc.digest(self.gh.files[item["id"]])
        self.manifest, self.raw, self.compact, self.stable_id = compact_published_fixture(self.fixture)
        stage = self.fixture.root / "empty-payload-stage"
        stage.mkdir()
        self.verify(stage)
        self.assertTrue((stage / "empty.txt").is_file())
        self.assertEqual((stage / "empty.txt").read_bytes(), b"")
        self.assertIn({"name": "empty.txt", "size": 0, "sha256": rc.digest(b"")}, self.compact["assets"])
        self.assertEqual({path.name for path in stage.iterdir()}, {"app.json", "empty.txt"})

    def test_compact_stages_only_shipped_bytes_without_current_run_or_policy_flag(self):
        directory = self.fixture.root / "shipped"
        directory.mkdir()
        manifest, raw, proof = self.verify(directory)
        self.assertEqual((manifest, raw), (self.manifest, self.raw))
        self.assertEqual(proof, self.compact["rc_evidence"])
        self.assertEqual({path.name for path in directory.iterdir()}, {item["name"] for item in self.compact["assets"]})
        self.assertNotIn("stable_distribution", manifest["source_policy"]["data"])
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.ledger_writes, [])

    def test_digestless_stable_manifest_is_bound_to_snapshot_bytes(self):
        asset = next(item for item in self.gh.assets[self.stable_id]
                     if item["name"] == rc.MANIFEST)
        asset.pop("digest")
        original = self.gh.files[asset["id"]]
        self.assertIn(b"v1.2.3", original)
        replacement = original.replace(b"v1.2.3", b"v9.9.9", 1)
        self.assertEqual(len(replacement), len(original))
        snapshot = lifecycle.published_plan_snapshot
        changed = False

        def mutate_after_caller_read(gh, tag, source, prerelease):
            nonlocal changed
            if tag == self.compact["tag"] and not changed:
                # The caller has already supplied the original manifest bytes.
                # Simulate a same-size replacement just before the inventory
                # snapshot; GitHub's asset API omits its digest.
                gh.files[asset["id"]] = replacement
                changed = True
            return snapshot(gh, tag, source, prerelease)

        with patch.object(lifecycle, "published_plan_snapshot",
                          side_effect=mutate_after_caller_read), \
                self.assertRaisesRegex(rc.ReleaseError, "size or checksum mismatch"):
            self.verify()
        self.assertTrue(changed)
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.ledger_writes, [])

    def test_omitted_receipt_still_downloaded_and_authenticated_before_stable_payload(self):
        receipt_id = next(item["id"] for assets in self.gh.assets.values() for item in assets
                          if item["name"] == "release-inputs-linux.json")
        self.gh.files[receipt_id] = b"corrupt retained receipt"
        stable_ids = {str(item["id"]) for item in self.gh.assets[self.stable_id]}
        original = self.gh.download_asset
        downloads = []
        def transfer(path, stream):
            downloads.append(path.rsplit("/", 1)[-1])
            original(path, stream)
        with patch.object(self.gh, "download_asset", side_effect=transfer), self.assertRaises((ValueError, rc.ReleaseError)):
            self.verify()
        self.assertTrue(set(downloads).isdisjoint(stable_ids))

    def test_retained_receipt_semantics_are_checked_even_when_all_hashes_match(self):
        assets = self.gh.assets[next(key for key, value in self.gh.releases.items()
                                    if value["tag_name"] == self.manifest["tag"])]
        retained = next(item for item in assets if item["name"] == "release-inputs-linux.json")
        payload = json.loads(self.gh.files[retained["id"]])
        payload["plan_sha256"] = "0" * 64
        changed = rc.json_bytes(payload)
        self.gh.files[retained["id"]] = changed
        retained.update(size=len(changed), digest="sha256:" + rc.digest(changed))
        for item in self.manifest["assets"]:
            if item["name"] == retained["name"]:
                item.update(size=len(changed), sha256=rc.digest(changed))
        self.manifest["build_receipts"][0]["sha256"] = rc.digest(changed)
        raw = rc.json_bytes(self.manifest)
        manifest_asset = next(item for item in assets if item["name"] == rc.MANIFEST)
        self.gh.files[manifest_asset["id"]] = raw
        manifest_asset.update(size=len(raw), digest="sha256:" + rc.digest(raw))
        self.gh.save_completed_evidence(raw)
        self.manifest, self.raw, self.compact, self.stable_id = compact_published_fixture(self.fixture)
        with self.assertRaisesRegex(ValueError, "different release plan"):
            self.verify()

    def test_non_fuzz_staging_does_not_import_the_optional_adapter(self):
        import builtins
        stage, output = self.fixture.root / "source-stage", self.fixture.root / "distribution-stage"
        stage.mkdir()
        output.mkdir()
        manifest, raw, _ = lifecycle.read_verified_rc(self.gh, self.manifest["tag"], stage=stage)
        original = builtins.__import__
        def without_fuzz(name, *args, **kwargs):
            if name.rsplit(".", 1)[-1] == "release_fuzz":
                raise AssertionError("Non-fuzz compact staging must not import the optional fuzz adapter")
            return original(name, *args, **kwargs)
        with patch.object(builtins, "__import__", side_effect=without_fuzz):
            rc.prepare_stable_distribution(stage, output, manifest, raw)
        self.assertEqual({path.name for path in output.iterdir()}, {"app.json", rc.MANIFEST})
        self.assertEqual(json.loads((output / rc.MANIFEST).read_bytes()), self.compact)

    def test_fuzz_receipt_is_authenticated_but_not_shipped(self):
        import importlib.util
        if importlib.util.find_spec("release_fuzz") is None:
            self.skipTest("Optional fuzz adapter is not installed in this generated consumer")
        import release_fuzz as fuzz
        self.gh.releases.pop(self.stable_id)
        self.gh.assets.pop(self.stable_id)
        self.gh.refs.pop(self.compact["tag"])
        self.fixture.policy["fuzzing"] = {"toolkit_ref": "a" * 40}
        self.fixture.require_build_receipts(["release-inputs-linux.json"])
        self.fixture.start_run("rc", 102)
        self.gh.jobs.append({"id": 200, "name": fuzz.JOB, "head_sha": SHA,
                            "status": "completed", "conclusion": "success"})
        lifecycle.prepare(self.fixture.args)
        self.fixture.build_current()
        assets = Path(self.fixture.args.assets)
        with tempfile.TemporaryDirectory(dir=self.fixture.root) as temporary:
            package = Path(temporary)
            (package / fuzz.REPORT).write_text("report already authenticated by the RC publisher")
            receipt.create_receipt(lifecycle.PLAN, self.fixture.root / ".release-inputs.json",
                                   package, package / "release-inputs-fuzz.json")
            for path in package.iterdir():
                (assets / path.name).write_bytes(path.read_bytes())
        with patch.object(fuzz, "verify_report"):
            lifecycle.publish_versioned(self.fixture.args)
        self.gh.save_completed_evidence(rc.EVIDENCE.read_bytes())
        self.gh.jobs_by_run[102] = copy.deepcopy(self.gh.jobs) + [
            {**self.gh.jobs[0], "name": "checks / CI gate"}]
        for release_assets in self.gh.assets.values():
            for item in release_assets:
                item["digest"] = "sha256:" + rc.digest(self.gh.files[item["id"]])
        self.manifest, self.raw, self.compact, self.stable_id = compact_published_fixture(self.fixture)
        stage = self.fixture.root / "fuzz-shipped"
        stage.mkdir()
        self.verify(stage)
        self.assertEqual({path.name for path in stage.iterdir()}, {"app.json"})
        self.gh.jobs_by_run[102][-2]["conclusion"] = "failure"
        with self.assertRaises((ValueError, rc.ReleaseError)):
            self.verify()

    def test_projection_and_authenticated_evidence_fail_closed(self):
        original = copy.deepcopy(self.gh)
        changes = {
            "expired": lambda gh: gh.evidence_by_run[100][0].update(expired=True),
            "rerun": lambda gh: gh.runs[100].update(run_attempt=2),
            "missing-receipt": lambda gh: gh.assets[next(key for key, value in gh.releases.items()
                if value["tag_name"] == self.manifest["tag"])].pop(),
            "stable-digest": lambda gh: gh.assets[self.stable_id][0].update(digest="sha256:" + "0" * 64),
            "stable-extra": lambda gh: gh.assets[self.stable_id].append({"id": 99999, "name": "extra", "size": 1, "state": "uploaded"}),
            "stable-tag": lambda gh: gh.refs[self.compact["tag"]]["object"].update(sha="b" * 40),
        }
        for name, change in changes.items():
            self.gh = copy.deepcopy(original)
            change(self.gh)
            with self.subTest(name=name), self.assertRaises((ValueError, rc.ReleaseError)):
                self.verify()
            self.assertEqual(self.gh.writes, [])
        self.gh = original
        for field, value in (("manifest_sha256", "0" * 64), ("run_attempt", 2), ("run_id", 200)):
            compact = copy.deepcopy(self.compact)
            compact["rc_evidence"][field] = value
            raw = rc.json_bytes(compact)
            with self.subTest(field=field), self.assertRaises((ValueError, rc.ReleaseError)):
                lifecycle.read_verified_distribution(self.gh, compact["tag"], raw)

    def test_late_rc_rerun_or_stable_mutation_cannot_qualify(self):
        original = copy.deepcopy(self.gh)
        for mutation in ("rc", "stable"):
            self.gh = copy.deepcopy(original)
            transfer = self.gh.download_asset
            stable_ids = {str(item["id"]) for item in self.gh.assets[self.stable_id]}
            def changed(path, stream, transfer=transfer, stable_ids=stable_ids, mutation=mutation):
                transfer(path, stream)
                if path.rsplit("/", 1)[-1] not in stable_ids:
                    return
                if mutation == "rc":
                    self.gh.runs[100]["run_attempt"] = 2
                else:
                    self.gh.releases[self.stable_id]["updated_at"] = "changed"
            with self.subTest(mutation=mutation), patch.object(self.gh, "download_asset", side_effect=changed), \
                    self.assertRaises((ValueError, rc.ReleaseError)):
                self.verify()

    def test_signed_consumer_rejects_compact_before_following_retained_reference(self):
        with patch.object(rc, "RELEASE_SIGNATURES_REQUIRED", True), \
                patch.object(lifecycle, "read_verified_rc") as retained, \
                self.assertRaisesRegex(rc.ReleaseError, "full-inventory signature"):
            self.verify()
        retained.assert_not_called()

    def test_scheduled_reuse_hashes_compact_payloads_when_api_digests_are_missing(self):
        candidate_id = next(key for key, value in self.gh.releases.items()
                            if value["tag_name"] == self.manifest["tag"])
        candidate_assets = self.gh.assets[candidate_id]
        stable_assets = self.gh.assets[self.stable_id]
        payload_name = self.compact["assets"][0]["name"]
        for collection in (candidate_assets, stable_assets):
            next(item for item in collection if item["name"] == payload_name).pop("digest")
        lifecycle.verify_scheduled_reuse(
            self.gh, self.gh.info, self.manifest["source_policy"],
            self.manifest["version_plan"], 100, self.compact["tag"],
        )
        self.assertEqual(self.gh.writes, [])

    def test_scheduled_reuse_rejects_wrong_bytes_when_digest_metadata_is_missing(self):
        candidate_id = next(key for key, value in self.gh.releases.items()
                            if value["tag_name"] == self.manifest["tag"])
        candidate_assets = self.gh.assets[candidate_id]
        asset = next(item for item in candidate_assets
                     if item["name"] == self.compact["assets"][0]["name"])
        asset.pop("digest")
        raw = bytearray(self.gh.files[asset["id"]])
        raw[0] ^= 1
        self.gh.files[asset["id"]] = bytes(raw)
        with self.assertRaises((ValueError, rc.ReleaseError)):
            lifecycle.verify_scheduled_reuse(
                self.gh, self.gh.info, self.manifest["source_policy"],
                self.manifest["version_plan"], 100, self.compact["tag"],
            )
        self.assertEqual(self.gh.writes, [])

    def test_scheduled_reuse_accepts_compact_and_keeps_original_plan(self):
        lifecycle.verify_scheduled_reuse(self.gh, self.gh.info, self.manifest["source_policy"],
                                         self.manifest["version_plan"], 100, self.compact["tag"])
        self.assertEqual(self.gh.writes, [])


if __name__ == "__main__":
    unittest.main()
