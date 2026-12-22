# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""A final package receipt must still match its actual declared build inputs."""

# Imports follow the vendored script path; each test owns its temporary checkout.
# pylint: disable=wrong-import-position,missing-class-docstring,missing-function-docstring

import json
import os
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import release_control
import version_plan
import version_receipt


# Explicit paths and evidence describe the shared build fixture.
# pylint: disable-next=too-many-instance-attributes
class CurrentBuildInputsTests(unittest.TestCase):
    def setUp(self):
        # This synthetic fixture intentionally has no detached OCI contract.
        import release_provenance
        self.enterContext(patch.object(release_provenance, "REQUIRED_PAIRS", ()))
        # unittest owns cleanup across setup, the test body and assertion failures.
        # pylint: disable-next=consider-using-with
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.metadata = self.root / "metadata"
        self.metadata.mkdir()
        self.source = self.metadata / "package.json"
        self.source.write_text(
            '{"version":"1.2.3","dependencies":{"example":"1.0.0"}}',
            encoding="utf-8",
        )
        self.policy = {
            "repository": "example/project",
            "mode": "release",
            "version_file": "metadata/package.json",
            "versioning": {
                "schema": 1,
                "promotion": "final-build",
                "files": [
                    {
                        "path": "metadata/package.json",
                        "format": "json",
                        "field": "version",
                        "value": "full",
                    }
                ],
            },
        }
        self.plan = version_plan.create_plan(
            "1.2.3", "rc", 1, "a" * 40, self.policy, 51
        )
        self.files = version_plan.sync_versions(self.root, self.policy, self.plan)
        self.evidence = {
            "source_sha": self.plan["source_sha"],
            "plan_sha256": version_plan.plan_digest(self.plan),
            "effective_inputs_sha256": version_plan.effective_inputs_digest(self.files),
            "files": self.files,
        }
        self.plan_path = self.root / ".release-plan.json"
        self.plan_path.write_text(json.dumps(self.plan), encoding="utf-8")
        self.inputs_path = self.root / ".release-inputs.json"
        self.write_evidence()
        self.assets = self.root / "assets"
        self.assets.mkdir()
        (self.assets / "package.bin").write_bytes(b"package with the full RC identity")
        self.output = self.assets / "release-inputs-linux.json"
        toolchain = patch.object(
            version_receipt, "capture_toolchain", return_value={"python": "3.12.0"}
        )
        toolchain.start()
        self.addCleanup(toolchain.stop)

    def write_evidence(self):
        self.inputs_path.write_text(json.dumps(self.evidence), encoding="utf-8")

    def create(self):
        return version_receipt.create_receipt(
            self.plan_path, self.inputs_path, self.assets, self.output
        )

    def test_unchanged_inputs_produce_a_publisher_accepted_receipt(self):
        result = self.create()
        self.assertEqual(result["files"], self.files)
        payloads = [
            {
                "name": path.name,
                "size": path.stat().st_size,
                "sha256": version_receipt.sha256(path.read_bytes()),
            }
            for path in self.assets.iterdir()
        ]
        verified = version_receipt.verify_receipts(
            self.assets, self.plan, payloads, self.policy
        )
        self.assertEqual(verified[0]["name"], self.output.name)

    def test_presigning_checks_do_not_require_the_future_signature_receipt(self):
        self.policy["versioning"]["required_build_receipts"] = [
            "release-inputs-linux.json", "release-inputs-signature.json",
        ]
        self.create()
        payloads = [{"name": p.name, "size": p.stat().st_size,
                     "sha256": version_receipt.sha256(p.read_bytes())}
                    for p in self.assets.iterdir()]
        authenticated = version_receipt.verify_receipts(
            self.assets, self.plan, payloads, self.policy)
        self.assertEqual(len(authenticated), 1)
        with self.assertRaisesRegex(ValueError, "missing=.*release-inputs-signature"):
            version_receipt.verify_required_build_receipts(authenticated, self.policy)

    def test_invalid_package_name_fails_before_toolchain_or_receipt_write(self):
        (self.assets / "unsafe package.bin").write_bytes(b"not a safe asset name")
        with (
            patch.object(version_receipt, "capture_toolchain") as toolchain,
            self.assertRaisesRegex(ValueError, "Unsafe or duplicate package name"),
        ):
            self.create()
        toolchain.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_actions_receipt_records_complete_producer_identity(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true",
                        "GITHUB_REPOSITORY": "example/project", "GITHUB_RUN_ID": "123",
                        "GITHUB_RUN_ATTEMPT": "2"}):
            result = self.create()
        expected = version_receipt.producer_identity("example/project", 123, 2, "a" * 40)
        self.assertEqual(result["producer"], expected)
        version_receipt.verify_receipt_evidence(result, self.plan, self.output.name,
                                                self.policy, expected)
        # A failed-only rerun re-executes only the publisher, so the package keeps
        # the attempt that produced it; a later attempt or another run cannot.
        version_receipt.verify_receipt_evidence(
            {**result, "producer": {**expected, "run_attempt": 1}},
            self.plan, self.output.name, self.policy, expected)
        for changed in ({"run_id": 124}, {"run_attempt": 3},
                        {"repository": "other/project"}, {"source_sha": "b" * 40}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "producer attempt"):
                version_receipt.verify_receipt_evidence(
                    {**result, "producer": {**expected, **changed}},
                    self.plan, self.output.name, self.policy, expected)

    def test_expected_producer_rejects_missing_or_ambiguous_identity(self):
        result = self.create()
        expected = version_receipt.producer_identity("example/project", 123, 2, "a" * 40)
        for bad in (None, {}, {**expected, "unexpected": 1}, {**expected, "run_attempt": True}):
            with self.subTest(producer=bad), self.assertRaisesRegex(ValueError, "producer identity"):
                version_receipt.verify_receipt_evidence(
                    {**result, "producer": bad}, self.plan, self.output.name,
                    self.policy, expected)

    def test_actions_receipt_rejects_missing_or_invalid_environment(self):
        for changed in ({"GITHUB_RUN_ID": ""}, {"GITHUB_RUN_ATTEMPT": "0"},
                        {"GITHUB_RUN_ATTEMPT": "01"}, {"GITHUB_REPOSITORY": ""}):
            env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "example/project",
                   "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2", **changed}
            with (
                self.subTest(changed=changed), patch.dict(os.environ, env),
                self.assertRaisesRegex(ValueError, "producer identity"),
            ):
                self.create()
            self.assertFalse(self.output.exists())


    def test_publisher_rejects_mutated_receipt_identity_and_coverage(self):
        original = self.create()
        artifact = original["artifacts"][0]
        for changes, message in (
            ({"plan_sha256": "0" * 64}, "different release plan"),
            ({"source_sha": "b" * 40}, "source-bound"),
            ({"toolchain": {}}, "toolchain versions"),
            ({"effective_inputs_sha256": "0" * 64}, "input digest"),
            ({"artifacts": []}, "Empty receipt artifact"),
            ({"artifacts": [{**artifact, "sha256": "0" * 64}]}, "does not match staged payload"),
            ({"artifacts": [artifact, artifact]}, "duplicate or recursive"),
            ({"artifacts": [{**artifact, "name": self.output.name}]}, "duplicate or recursive"),
        ):
            with self.subTest(message=message, changes=changes):
                value = {**original, **changes}
                self.output.write_bytes(version_receipt.canonical(value))
                payloads = [
                    {"name": path.name, "size": path.stat().st_size,
                     "sha256": version_receipt.sha256(path.read_bytes())}
                    for path in self.assets.iterdir()
                ]
                with self.assertRaisesRegex(ValueError, message):
                    version_receipt.verify_receipts(
                        self.assets, self.plan, payloads, self.policy
                    )


    def test_large_package_receipt_does_not_buffer_the_payload(self):
        payload = b"package" * 400_000
        (self.assets / "package.bin").write_bytes(payload)
        with patch.object(
            Path, "read_bytes", side_effect=AssertionError("Whole-file payload read")
        ):
            result = self.create()
        self.assertEqual(
            result["artifacts"],
            [
                {
                    "name": "package.bin",
                    "size": len(payload),
                    "sha256": version_receipt.sha256(payload),
                }
            ],
        )

    def test_oversized_receipt_reads_only_a_bounded_prefix(self):
        self.create()
        with self.output.open("ab") as output:
            output.truncate(64 * 1024 * 1024)
        with self.output.open("rb") as source:
            original_read = source.read

            def bounded_read(size=-1):
                self.assertGreater(size, 0, "Receipt read must have a size limit")
                self.assertLessEqual(size, 2_000_001)
                return original_read(size)

            with (
                patch.object(Path, "open", return_value=source),
                patch.object(source, "read", side_effect=bounded_read) as read,
                self.assertRaisesRegex(ValueError, "Oversized build receipt"),
            ):
                version_receipt.verify_receipts(
                    self.assets, self.plan, [{"name": self.output.name}], self.policy
                )
            read.assert_called_once_with(2_000_001)

    def test_receipt_size_boundary_preserves_exact_bytes_and_validation(self):
        receipt = self.create()
        original = self.output.read_bytes()
        for size in (1_999_999, 2_000_000, 2_000_001):
            with self.subTest(size=size):
                raw = original.ljust(size, b" ")
                self.output.write_bytes(raw)
                payloads = receipt["artifacts"] + [
                    {
                        "name": self.output.name,
                        "size": size,
                        "sha256": version_receipt.sha256(raw),
                    }
                ]
                if size > 2_000_000:
                    with self.assertRaisesRegex(ValueError, "Oversized build receipt"):
                        version_receipt.verify_receipts(
                            self.assets, self.plan, payloads, self.policy
                        )
                else:
                    verified = version_receipt.verify_receipts(
                        self.assets, self.plan, payloads, self.policy
                    )
                    self.assertEqual(
                        verified,
                        [
                            {
                                "name": self.output.name,
                                "sha256": version_receipt.sha256(raw),
                                "inputs": receipt,
                            }
                        ],
                    )

    def test_dependency_change_after_sync_fails_without_a_receipt(self):
        current = json.loads(self.source.read_text(encoding="utf-8"))
        current["dependencies"]["example"] = "2.0.0"
        self.source.write_text(json.dumps(current), encoding="utf-8")
        self.assertEqual(current["version"], self.plan["version"])
        with self.assertRaisesRegex(ValueError, "changed after version sync"):
            self.create()
        self.assertFalse(self.output.exists())

    def test_version_change_after_sync_fails_without_a_receipt(self):
        self.source.write_text('{"version":"1.2.3"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed after version sync"):
            self.create()
        self.assertFalse(self.output.exists())

    def test_missing_input_fails_without_a_receipt(self):
        self.source.unlink()
        with self.assertRaisesRegex(ValueError, "confined regular file"):
            self.create()
        self.assertFalse(self.output.exists())

    def test_symlink_input_with_identical_bytes_is_rejected(self):
        backup = self.root / "original.json"
        self.source.rename(backup)
        self.source.symlink_to(backup)
        with self.assertRaisesRegex(ValueError, "Symlink version input"):
            self.create()
        self.assertFalse(self.output.exists())

    def test_symlink_parent_with_identical_bytes_is_rejected(self):
        backup = self.root / "original-metadata"
        self.metadata.rename(backup)
        self.metadata.symlink_to(backup, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Symlink version input"):
            self.create()
        self.assertFalse(self.output.exists())

    def test_hardlink_input_with_identical_bytes_is_rejected(self):
        os.link(self.source, self.root / "input-alias.json")
        with self.assertRaisesRegex(ValueError, "Hard-linked version input"):
            self.create()
        self.assertFalse(self.output.exists())

    def test_outside_input_paths_are_rejected(self):
        for path in ("../outside.json", "/outside.json", "metadata/../outside.json"):
            with self.subTest(path=path):
                self.evidence["files"][0]["path"] = path
                self.write_evidence()
                with self.assertRaisesRegex(ValueError, "Unsafe version path"):
                    self.create()
                self.assertFalse(self.output.exists())

    def test_oversized_input_is_rejected_before_reading_it(self):
        with self.source.open("wb") as stream:
            stream.truncate(version_plan.MAX_METADATA + 1)
        with self.assertRaisesRegex(ValueError, "Version input is too large"):
            self.create()
        self.assertFalse(self.output.exists())

    def test_unlisted_generated_files_do_not_change_the_declared_snapshot(self):
        (self.root / "generated-info.plist").write_bytes(
            b"generated after platform init"
        )
        self.create()
        self.assertTrue(self.output.is_file())

    def test_checkout_root_comes_from_saved_plan_not_current_directory(self):
        with chdir(self.assets):
            self.create()
        self.assertTrue(self.output.is_file())


class RequiredBuildReceiptsTests(unittest.TestCase):
    def test_legacy_policy_keeps_its_existing_contract(self):
        version_receipt.verify_required_build_receipts([], {"versioning": {}})

    def test_exact_unordered_package_and_signature_set_is_required(self):
        policy = {"versioning": {"required_build_receipts": [
            "release-inputs-linux.json", "release-inputs-signature.json",
        ]}}
        receipts = [{"name": "release-inputs-signature.json"},
                    {"name": "release-inputs-linux.json"}]
        version_receipt.verify_required_build_receipts(receipts, policy)
        for invalid in (receipts[:1], receipts + [{"name": "release-inputs-extra.json"}]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "inventory differs"):
                version_receipt.verify_required_build_receipts(invalid, policy)
        with self.assertRaisesRegex(ValueError, "Duplicate authenticated"):
            version_receipt.verify_required_build_receipts(receipts + receipts[:1], policy)

    def test_policy_rejects_exact_and_case_colliding_receipt_names(self):
        """Reject impossible inventories before case-insensitive asset staging."""
        for names in (["release-inputs-linux.json"] * 2,
                      ["release-inputs-linux.json", "release-inputs-Linux.json"],
                      ["release-inputs-WINDOWS.json", "release-inputs-windows.json"]):
            policy = {"versioning": {"schema": 1, "promotion": "final-build",
                      "files": [{"path": "VERSION", "format": "text", "value": "package"}],
                      "required_build_receipts": names}}
            with self.subTest(names=names), self.assertRaisesRegex(
                version_plan.VersionError, "duplicate"
            ):
                version_plan.validate_policy(policy)

    def test_200_character_receipt_name_passes_policy_and_actual_staging(self):
        name = "release-inputs-" + "x" * 180 + ".json"
        self.assertEqual(len(name), 200)
        policy = {"versioning": {"schema": 1, "promotion": "final-build",
                  "files": [{"path": "VERSION", "format": "text", "value": "package"}],
                  "required_build_receipts": [name]}}
        self.assertEqual(version_plan.validate_policy(policy)["required_build_receipts"], [name])
        version_receipt.verify_required_build_receipts([{"name": name}], policy)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source, staged = root / "source", root / "staged"
            source.mkdir()
            staged.mkdir()
            (source / name).write_bytes(b"{}")
            assets = release_control.stage_assets(source, staged)
            self.assertEqual([item["name"] for item in assets], [name])
            self.assertEqual((staged / name).read_bytes(), b"{}")

    def test_201_character_receipt_name_fails_policy_before_staging(self):
        name = "release-inputs-" + "x" * 181 + ".json"
        self.assertEqual(len(name), 201)
        policy = {"versioning": {"schema": 1, "promotion": "final-build",
                  "files": [{"path": "VERSION", "format": "text", "value": "package"}],
                  "required_build_receipts": [name]}}
        with self.assertRaisesRegex(version_plan.VersionError, "200"):
            version_plan.validate_policy(policy)
        with self.assertRaisesRegex(version_plan.VersionError, "200"):
            version_receipt.verify_required_build_receipts([{"name": name}], policy)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source, staged = root / "source", root / "staged"
            source.mkdir()
            staged.mkdir()
            (source / name).write_bytes(b"{}")
            with self.assertRaisesRegex(release_control.ReleaseError, "Unsafe"):
                release_control.stage_assets(source, staged)
            self.assertEqual(list(staged.iterdir()), [])

    def test_noncolliding_policy_retains_exact_receipt_spelling(self):
        """Casefold detects collisions without normalizing legitimate names."""
        names = ["release-inputs-Linux.json", "release-inputs-Windows.json"]
        policy = {"versioning": {"schema": 1, "promotion": "final-build",
                  "files": [{"path": "VERSION", "format": "text", "value": "package"}],
                  "required_build_receipts": names}}
        self.assertEqual(version_plan.validate_policy(policy)["required_build_receipts"], names)
        version_receipt.verify_required_build_receipts(
            [{"name": name} for name in reversed(names)], policy)
        mismatched = [{"name": name.lower()} for name in names]
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            version_receipt.verify_required_build_receipts(mismatched, policy)

    def test_malformed_or_ambiguous_policy_names_are_rejected(self):
        invalid = (None, True, 1, "release-inputs-linux.json", {}, [],
                   [None], [True], [123], ["release-inputs-linux.json"] * 2,
                   ["../release-inputs-linux.json"], ["/release-inputs-linux.json"],
                   ["release-inputs-sub/linux.json"], ["release-inputs-sub\\linux.json"],
                   ["release-inputs-linüx.json"], ["release-inputs-linux.json\n"],
                   ["release-inputs-linux.JSON"], ["release-inputs-fuzz.json"])
        for names in invalid:
            with self.subTest(names=names), self.assertRaises(ValueError):
                version_receipt.verify_required_build_receipts(
                    [], {"versioning": {"required_build_receipts": names}})


if __name__ == "__main__":
    unittest.main()
