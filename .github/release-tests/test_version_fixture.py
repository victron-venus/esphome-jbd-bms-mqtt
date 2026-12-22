# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Release fixtures get the committed base and placeholder-proven input bytes."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import version_fixture  # noqa: E402
import version_plan  # noqa: E402
import version_state  # noqa: E402


def policy(state=True):
    files = [
        {"path": "package.json", "format": "json", "field": "version", "value": "package"},
        {"path": "Cargo.toml", "format": "toml", "field": "package.version", "value": "package"},
        {
            "path": "Info.plist",
            "format": "plist",
            "field": "CFBundleVersion",
            "value": "apple-build",
        },
    ]
    config = {
        "mode": "release",
        "repository": "example/product",
        "version_file": "package.json",
        "versioning": {"schema": 1, "promotion": "promote-bytes", "files": files},
    }
    if state:
        config["version_state"] = {"file": "VERSION"}
    return config


class FixtureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def tree(self, placeholders=True):
        """Write a single-source tree whose inputs are either placeholders or a release."""
        value = "0.0.0-state" if placeholders else "1.2.3"
        (self.root / "VERSION").write_text("1.2.3\n")
        (self.root / "package.json").write_text(json.dumps({"version": value}) + "\n")
        (self.root / "Cargo.toml").write_text(f'[package]\nversion = "{value}"\n')
        (self.root / "Info.plist").write_bytes(
            b'<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>'
            b"<key>CFBundleVersion</key><string>"
            + ("1" if placeholders else "2.3.40").encode()
            + b"</string></dict></plist>\n"
        )
        (self.root / ".release-policy.json").write_text(json.dumps(policy()) + "\n")
        return self.root

    def test_the_committed_base_comes_from_the_authored_file(self):
        tree = self.tree()
        self.assertEqual(version_fixture.committed_base(tree, policy()), "1.2.3")

    def test_a_legacy_tree_reads_its_declared_manifest(self):
        tree = self.tree(placeholders=False)
        (tree / "VERSION").unlink()
        self.assertEqual(
            version_fixture.committed_base(tree, policy(state=False)), "1.2.3"
        )

    def test_the_authored_file_and_every_declared_input_are_read_as_bytes(self):
        tree = self.tree()
        inputs = version_fixture.input_bytes(tree, policy())
        self.assertEqual(
            sorted(inputs), ["Cargo.toml", "Info.plist", "VERSION", "package.json"]
        )
        for name, payload in inputs.items():
            self.assertEqual(payload, (tree / name).read_bytes())

    def test_reading_refuses_a_path_outside_the_repository(self):
        tree = self.tree()
        config = policy()
        config["versioning"]["files"][0]["path"] = "../package.json"
        with self.assertRaisesRegex(version_plan.VersionError, "Unsafe version path"):
            version_fixture.input_bytes(tree, config)

    def test_materializing_replaces_the_marketing_placeholder_only(self):
        tree = self.tree()
        written = version_fixture.materialized_inputs(tree, policy(), "1.3.0")
        self.assertEqual(sorted(written), ["Cargo.toml", "package.json"])
        self.assertEqual(json.loads(written["package.json"])["version"], "1.3.0")
        self.assertIn(b'version = "1.3.0"', written["Cargo.toml"])
        self.assertNotIn("Info.plist", written)
        self.assertEqual(json.loads((tree / "package.json").read_text())["version"], "0.0.0-state")

    def test_materializing_refuses_a_checkout_that_carries_a_release(self):
        tree = self.tree(placeholders=False)
        with self.assertRaisesRegex(version_state.VersionStateError, "placeholder"):
            version_fixture.materialized_inputs(tree, policy(), "1.3.0")

    def test_materializing_requires_a_strict_base(self):
        tree = self.tree()
        for base in ("1.3", "v1.3.0", "1.3.0-beta.1", ""):
            with self.subTest(base=base), self.assertRaises(version_state.VersionStateError):
                version_fixture.materialized_inputs(tree, policy(), base)


if __name__ == "__main__":
    unittest.main()
