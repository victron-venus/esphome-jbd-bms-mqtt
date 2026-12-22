# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Single-source version state: one authored number, placeholders elsewhere."""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import subprocess  # nosec B404
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import prepare_version  # noqa: E402
def publish_module():
    """Return the publisher when this tree ships it, or None for an assets-less consumer."""
    try:
        return importlib.import_module("publish_verified")
    except ModuleNotFoundError:
        return None
import version_plan  # noqa: E402
import version_state  # noqa: E402


def policy(files=None, state=True):
    versioning = {
        "schema": 1,
        "promotion": "promote-bytes",
        "files": files
        or [
            {"path": "pyproject.toml", "format": "toml", "field": "project.version", "value": "package"},
            {"path": "package.json", "format": "json", "field": "version", "value": "package"},
            {"path": "src/example/__init__.py", "format": "python", "field": "__version__", "value": "package"},
        ],
    }
    policy = {
        "mode": "release",
        "repository": "example/product",
        "version_file": "pyproject.toml",
        "versioning": versioning,
    }
    if state:
        policy["version_state"] = {"file": "VERSION"}
    return policy


class VersionStateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def tree(self, base="1.2.3", placeholders=True):
        (self.root / "VERSION").write_text(f"{base}\n")
        pep440 = "0.0.0+state" if placeholders else base
        semver = "0.0.0-state" if placeholders else base
        (self.root / "pyproject.toml").write_text(f'[project]\nname = "example"\nversion = "{pep440}"\n')
        (self.root / "package.json").write_text(json.dumps({"version": semver}) + "\n")
        (self.root / "src" / "example").mkdir(parents=True, exist_ok=True)
        (self.root / "src" / "example" / "__init__.py").write_text(f'__version__ = "{pep440}"\n')
        return self.root

    def git(self, *args):
        return subprocess.run(  # nosec B603, B607 - fixed local Git argv in a throwaway repository
            ["git", "-C", str(self.root), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def test_policy_rejects_an_unbounded_state_file(self):
        bad = policy()
        bad["version_state"] = {"file": "../VERSION"}
        with self.assertRaises(version_state.VersionStateError):
            version_state.state_file(bad)

    def test_policy_rejects_extra_state_fields(self):
        bad = policy()
        bad["version_state"] = {"file": "VERSION", "placeholder": "0.0.0"}
        with self.assertRaises(version_state.VersionStateError):
            version_state.state_file(bad)

    def test_placeholder_follows_the_ecosystem(self):
        self.assertEqual(version_state.placeholder({"path": "pyproject.toml", "format": "toml"}), "0.0.0+state")
        self.assertEqual(version_state.placeholder({"path": "package.json", "format": "json"}), "0.0.0-state")
        self.assertEqual(version_state.placeholder({"path": "Cargo.toml", "format": "toml"}), "0.0.0-state")
        self.assertEqual(version_state.placeholder({"path": "Cargo.lock", "format": "cargo-lock"}), "0.0.0-state")
        self.assertEqual(
            version_state.placeholder({"path": "App.xcodeproj/project.pbxproj", "format": "pbxproj"}), "0.0.0"
        )
        self.assertEqual(version_state.placeholder({"path": "project.yml", "format": "yaml"}), "0.0.0")

    def test_every_placeholder_is_accepted_by_its_own_editor(self):
        cases = [
            ({"path": "package.json", "format": "json", "field": "version"}, b'{"version":"9.9.9"}'),
            ({"path": "pyproject.toml", "format": "toml", "field": "project.version"}, b'[project]\nversion = "9.9.9"\n'),
            (
                {"path": "App/Info.plist", "format": "plist", "field": "CFBundleShortVersionString"},
                b'<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>'
                b"<key>CFBundleShortVersionString</key><string>9.9.9</string></dict></plist>\n",
            ),
            (
                {"path": "App/Info.plist", "format": "plist", "field": "CFBundleVersion", "value": "apple-build"},
                b'<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>'
                b"<key>CFBundleVersion</key><string>9.9.9</string></dict></plist>\n",
            ),
            (
                {"path": "App.xcodeproj/project.pbxproj", "format": "pbxproj", "package": "A" * 24, "field": "MARKETING_VERSION"},
                ("\t" + "A" * 24 + " /* Release */ = {\n\t\tisa = XCBuildConfiguration;\n\t\tbuildSettings = {\n"
                 "\t\t\tMARKETING_VERSION = 9.9.9;\n\t\t};\n\t};\n").encode(),
            ),
            (
                {"path": "App.xcodeproj/project.pbxproj", "format": "pbxproj", "package": "A" * 24,
                 "field": "CURRENT_PROJECT_VERSION", "value": "apple-build"},
                ("\t" + "A" * 24 + " /* Release */ = {\n\t\tisa = XCBuildConfiguration;\n\t\tbuildSettings = {\n"
                 "\t\t\tCURRENT_PROJECT_VERSION = 9.9.9;\n\t\t};\n\t};\n").encode(),
            ),
            (
                {"path": "project.yml", "format": "yaml", "field": "settings.base.MARKETING_VERSION"},
                b'settings:\n  base:\n    MARKETING_VERSION: "9.9.9"\n',
            ),
        ]
        for declaration, raw in cases:
            with self.subTest(field=declaration.get("field")):
                expected = version_state.placeholder(declaration)
                edited, old = version_plan._edit(raw, declaration, expected)  # pylint: disable=protected-access
                self.assertEqual(old, ["9.9.9"])
                self.assertIn(expected.encode(), edited)

    def test_an_apple_tree_stamps_the_base_and_the_build_projection(self):
        root = self.tree()
        configurations = (
            "A" * 24 + " /* Debug */ = {\n\t\tisa = XCBuildConfiguration;\n\t\tbuildSettings = {\n"
            '\t\t\tMARKETING_VERSION = 0.0.0;\n\t\t\tCURRENT_PROJECT_VERSION = 1;\n\t\t\tDEVELOPMENT_TEAM = "";\n\t\t};\n\t};\n'
            + "B" * 24 + " /* Release */ = {\n\t\tisa = XCBuildConfiguration;\n\t\tbuildSettings = {\n"
            '\t\t\tMARKETING_VERSION = 0.0.0;\n\t\t\tCURRENT_PROJECT_VERSION = 1;\n\t\t};\n\t};\n'
        )
        (root / "App.xcodeproj").mkdir()
        (root / "App.xcodeproj" / "project.pbxproj").write_text(configurations)
        (root / "project.yml").write_text('settings:\n  base:\n    MARKETING_VERSION: "0.0.0"\n')
        (root / "Info.plist").write_bytes(
            b'<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>'
            b"<key>CFBundleShortVersionString</key><string>$(MARKETING_VERSION)</string></dict></plist>\n"
        )
        config = policy(
            files=[
                {"path": "App.xcodeproj/project.pbxproj", "format": "pbxproj", "package": "A" * 24,
                 "field": "MARKETING_VERSION", "value": "base"},
                {"path": "App.xcodeproj/project.pbxproj", "format": "pbxproj", "package": "A" * 24,
                 "field": "CURRENT_PROJECT_VERSION", "value": "apple-build"},
                {"path": "App.xcodeproj/project.pbxproj", "format": "pbxproj", "package": "B" * 24,
                 "field": "MARKETING_VERSION", "value": "base"},
                {"path": "App.xcodeproj/project.pbxproj", "format": "pbxproj", "package": "B" * 24,
                 "field": "CURRENT_PROJECT_VERSION", "value": "apple-build"},
                {"path": "project.yml", "format": "yaml", "field": "settings.base.MARKETING_VERSION", "value": "base"},
            ]
        )
        evidence = version_state.check(root, config)
        self.assertEqual(
            evidence[0]["placeholders"],
            [
                {"path": "App.xcodeproj/project.pbxproj", "placeholder": "0.0.0"},
                {"path": "App.xcodeproj/project.pbxproj", "placeholder": "0.0.0"},
                {"path": "project.yml", "placeholder": "0.0.0"},
            ],
        )
        plan = version_plan.create_plan("1.2.3", "beta", 3, "a" * 40, config, 2005043)
        (root / ".release-plan.json").write_text(json.dumps(plan))
        version_state.stamp(root, config, ".release-plan.json")
        apple = version_plan.projections(plan)["apple-build"]
        stamped = (root / "App.xcodeproj" / "project.pbxproj").read_text()
        self.assertEqual(stamped.count("MARKETING_VERSION = 1.2.3;"), 2)
        self.assertEqual(stamped.count(f"CURRENT_PROJECT_VERSION = {apple};"), 2)
        self.assertIn('DEVELOPMENT_TEAM = "";', stamped)
        self.assertEqual(
            (root / "project.yml").read_text(), 'settings:\n  base:\n    MARKETING_VERSION: "1.2.3"\n'
        )
        self.assertIn(
            "<string>$(MARKETING_VERSION)</string>", (root / "Info.plist").read_text()
        )

    def test_read_base_version_reads_the_authored_file(self):
        self.assertEqual(version_state.read_authored(self.tree(), policy()), "1.2.3")

    def test_read_base_version_rejects_a_placeholder_as_base(self):
        with self.assertRaisesRegex(version_state.VersionStateError, "strict X.Y.Z"):
            version_state.read_authored(self.tree(base="0.0.0+state"), policy())

    def test_base_version_reads_the_authored_file(self):
        self.assertEqual(version_state.base_version(self.tree(), policy()), "1.2.3")

    def test_base_version_falls_back_to_the_legacy_reader(self):
        legacy = policy(
            files=[{"path": "package.json", "format": "json", "field": "version", "value": "base"}],
            state=False,
        )
        legacy["version_file"] = "package.json"
        tree = self.tree()
        (tree / "package.json").write_text('{"version": "2.5.42"}\n')
        self.assertEqual(version_state.base_version(tree, legacy), "2.5.42")

    def test_importing_without_scripts_on_the_path_works(self):
        completed = subprocess.run(  # nosec B603 - fixed local interpreter probe
            [sys.executable, "-c",
             "import importlib.util, sys; "
             "spec = importlib.util.spec_from_file_location('probe', sys.argv[1]); "
             "module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module); "
             "print(module.base_version.__name__)",
             str(ROOT / "scripts" / "version_state.py")],
            capture_output=True, text=True, check=False,
            env={"PATH": "/usr/bin:/bin", "PYTHONPATH": ""},
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_a_declared_input_that_is_also_the_authored_file_is_not_a_placeholder(self):
        config = policy(files=[{"path": "VERSION", "format": "text", "value": "package"}])
        tree = self.tree()
        evidence = version_state.check(tree, config)
        self.assertEqual(evidence[0]["base_version"], "1.2.3")
        self.assertEqual(evidence[0]["placeholders"], [{"path": "VERSION", "authored": True}])

    def test_check_proves_placeholders(self):
        evidence = version_state.check(self.tree(), policy())
        self.assertEqual(evidence[0]["base_version"], "1.2.3")
        self.assertEqual(
            {item["placeholder"] for item in evidence[0]["placeholders"]},
            {"0.0.0+state", "0.0.0-state"},
        )

    def test_check_rejects_a_publishable_tree(self):
        root = self.tree(placeholders=False)
        config = policy()
        with self.assertRaisesRegex(version_state.VersionStateError, "placeholder"):
            version_state.check(root, config)

    def test_check_rejects_a_mixed_tree(self):
        root = self.tree()
        (root / "package.json").write_text(json.dumps({"version": "1.2.3"}) + "\n")
        config = policy()
        with self.assertRaisesRegex(version_state.VersionStateError, "0.0.0-state"):
            version_state.check(root, config)

    def test_bump_changes_one_file(self):
        root = self.tree()
        before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
        self.assertTrue(version_state.bump(root, policy(), "1.3.0")[0]["changed"])
        self.assertEqual((root / "VERSION").read_text(), "1.3.0\n")
        changed = [path.name for path, raw in before.items() if path.read_bytes() != raw]
        self.assertEqual(changed, ["VERSION"])

    def test_bump_is_idempotent(self):
        root = self.tree()
        version_state.bump(root, policy(), "1.3.0")
        self.assertFalse(version_state.bump(root, policy(), "1.3.0")[0]["changed"])

    def counter_policy(self):
        files = [
            {"path": "pyproject.toml", "format": "toml", "field": "project.version", "value": "package"},
            {"path": "package.json", "format": "json", "field": "version", "value": "package"},
            {"path": "src/example/__init__.py", "format": "python", "field": "__version__", "value": "package"},
            {"path": "Info.plist", "format": "plist", "field": "CFBundleVersion",
             "value": "apple-build"},
        ]
        return policy(files=files)

    def counter_tree(self):
        root = self.tree()
        (root / "Info.plist").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>'
            "<key>CFBundleVersion</key><string>1</string></dict></plist>\n"
        )
        return root

    def test_materialize_writes_the_authored_base_and_leaves_counters(self):
        root = self.counter_tree()
        self.assertEqual(
            version_state.materialize(root, self.counter_policy()),
            {
                "version": "1.2.3",
                "inputs": ["package.json", "pyproject.toml", "src/example/__init__.py"],
            },
        )
        self.assertIn('version = "1.2.3"', (root / "pyproject.toml").read_text())
        self.assertEqual(json.loads((root / "package.json").read_text())["version"], "1.2.3")
        self.assertIn('__version__ = "1.2.3"', (root / "src" / "example" / "__init__.py").read_text())
        self.assertIn("<string>1</string>", (root / "Info.plist").read_text())
        self.assertEqual((root / "VERSION").read_text(), "1.2.3\n")
        self.assertFalse((root / ".release-inputs.json").exists())
        with self.assertRaisesRegex(version_state.VersionStateError, "placeholder"):
            version_state.materialize(root, self.counter_policy())

    def test_materialize_leaves_a_numeric_counter_as_committed(self):
        # A JSON build counter is an integer, so the string stand-in its own
        # placeholder function returns cannot be written over it; materialize must
        # skip the counter rather than refuse the tree.
        files = [
            {"path": "package.json", "format": "json", "field": "version", "value": "package"},
            {"path": "android/version.json", "format": "json", "field": "versionName", "value": "package"},
            {"path": "android/version.json", "format": "json", "field": "versionCode", "value": "build"},
        ]
        declarations = policy(files=files)
        root = self.tree()
        (root / "android").mkdir()
        (root / "android" / "version.json").write_text(
            json.dumps({"versionName": "0.0.0-state", "versionCode": 10153}) + "\n"
        )
        self.assertEqual(
            version_state.materialize(root, declarations),
            {"version": "1.2.3", "inputs": ["android/version.json", "package.json"]},
        )
        written = json.loads((root / "android" / "version.json").read_text())
        self.assertEqual(written, {"versionName": "1.2.3", "versionCode": 10153})

    def test_materialize_refuses_a_tree_that_already_carries_the_base(self):
        root = self.tree(placeholders=False)
        with self.assertRaisesRegex(version_state.VersionStateError, "placeholder"):
            version_state.materialize(root, policy())

    def test_materialize_requires_declared_state(self):
        with self.assertRaisesRegex(version_state.VersionStateError, "version_state"):
            version_state.materialize(self.tree(), policy(state=False))

    def test_materialize_is_a_command_of_its_own(self):
        root = self.counter_tree()
        (root / ".release-policy.json").write_text(json.dumps(self.counter_policy()) + "\n")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(version_state.main(["materialize", "--root", str(root)]), 0)
        self.assertEqual(json.loads(output.getvalue())["version"], "1.2.3")

    def test_a_tar_member_with_an_unsafe_path_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            artifact = Path(temporary) / "demo-1.0.0.tar.gz"
            with tarfile.open(artifact, "w:gz") as archive:
                payload = b"metadata"
                info = tarfile.TarInfo("../PKG-INFO")
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
            with self.assertRaisesRegex(version_state.VersionStateError, "unsafe path"):
                version_state._sdist_version(artifact)
            with self.assertRaises(version_state.VersionStateError):
                version_state.artifact_version(artifact)

    def test_a_tar_member_over_the_size_cap_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            artifact = Path(temporary) / "demo-1.0.0.tar.gz"
            with tarfile.open(artifact, "w:gz") as archive:
                payload = b"x" * 16
                info = tarfile.TarInfo("PKG-INFO")
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
            with tarfile.open(artifact, "r:*") as archive:
                member = version_state._single_member(archive, "PKG-INFO", "PKG-INFO")
                with self.assertRaisesRegex(version_state.VersionStateError, "larger than"):
                    version_state._read_member(archive, member, 8)

    def test_an_npm_channel_artifact_is_read_without_extracting(self):
        with tempfile.TemporaryDirectory() as temporary:
            artifact = Path(temporary) / "demo-1.2.3.tgz"
            with tarfile.open(artifact, "w:gz") as archive:
                payload = json.dumps({"version": "1.2.3"}).encode()
                info = tarfile.TarInfo("package/package.json")
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
            self.assertEqual(version_state.artifact_version(artifact), "1.2.3")

    def test_an_artifact_path_with_a_traversal_component_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "dist").mkdir()
            artifact = root / "dist" / "demo-1.0.0.tar.gz"
            with tarfile.open(artifact, "w:gz") as archive:
                payload = json.dumps({"version": "1.0.0"}).encode()
                info = tarfile.TarInfo("package/package.json")
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
            with self.assertRaisesRegex(version_state.VersionStateError, "traversal"):
                version_state.confined_artifact("../demo-1.0.0.tar.gz", root)
            self.assertEqual(
                version_state.confined_artifact("dist/demo-1.0.0.tar.gz", root),
                artifact.resolve(),
            )

    def test_an_artifact_outside_the_tree_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary, tempfile.TemporaryDirectory() as other:
            root = Path(temporary)
            outside = Path(other) / "demo-1.0.0.tar.gz"
            outside.write_bytes(b"")
            with self.assertRaisesRegex(version_state.VersionStateError, "must be inside"):
                version_state.confined_artifact(str(outside), root)

    def test_bump_refuses_a_placeholder(self):
        root = self.tree()
        for value in ("0.0.0+state", "1.2", "v1.3.0"):
            with self.subTest(value=value):
                with self.assertRaises(version_state.VersionStateError):
                    version_state.bump(root, policy(), value)

    def test_bump_requires_declared_state(self):
        with self.assertRaisesRegex(version_state.VersionStateError, "version_state"):
            version_state.bump(self.tree(), policy(state=False), "1.3.0")

    def test_sync_writes_the_plan_identity_over_placeholders(self):
        root = self.tree()
        editable = policy()
        plan = version_plan.create_plan("1.3.0", "stable", None, "0" * 40, editable)
        evidence = version_plan.sync_versions(root, editable, plan)
        self.assertEqual((root / "pyproject.toml").read_text().count("1.3.0"), 1)
        self.assertEqual((root / "src" / "example" / "__init__.py").read_text().count("1.3.0"), 1)
        self.assertEqual(json.loads((root / "package.json").read_text())["version"], "1.3.0")
        self.assertTrue(all(item["changed"] for item in evidence))
        self.assertTrue(version_plan.sync_versions(root, editable, plan, check=True))

    def test_stamp_writes_the_plan_over_placeholders(self):
        root = self.tree()
        plan = version_plan.create_plan("1.2.3", "beta", 1, "0" * 40, policy())
        (root / ".release-plan.json").write_text(json.dumps(plan))
        result = version_state.stamp(root, policy(), Path(".release-plan.json"))
        packaged = plan["version"]
        self.assertNotEqual(packaged, "0.0.0+state")
        self.assertEqual(result["version"], packaged)
        self.assertEqual((root / "pyproject.toml").read_text().count(packaged), 1)
        self.assertTrue((root / ".release-inputs.json").is_file())

    def test_stamp_refuses_when_the_authored_version_disagrees(self):
        root = self.tree()
        plan = version_plan.create_plan("1.4.0", "stable", None, "0" * 40, policy())
        (root / ".release-plan.json").write_text(json.dumps(plan))
        with self.assertRaisesRegex(version_state.VersionStateError, "disagree"):
            version_state.stamp(root, policy(), Path(".release-plan.json"))

    def test_publish_refuses_a_local_version(self):
        published = publish_module()
        if published is None:
            self.skipTest("This tree publishes no assets and ships no publisher")
        self.assertIsNone(published.require_publishable("1.2.3b1"))
        for value in ("0.0.0+state", "0.0.0+local", " 1.2.3"):
            with self.subTest(value=value):
                with self.assertRaises(Exception):
                    published.require_publishable(value)

    def prepare_fixture(self, monkeypatch_free=True):
        root = self.tree()
        self.git("init", "-q", "--initial-branch=main")
        self.git("config", "user.email", "release@example.invalid")
        self.git("config", "user.name", "Release Fixture")
        self.git("config", "commit.gpgSign", "false")
        (root / ".release-policy.json").write_text(json.dumps(policy()))
        self.git("add", "-A")
        self.git("commit", "-qm", "placeholder tree")
        self.git("tag", "v1.2.3")
        return root, self.git("rev-parse", "HEAD")

    def test_prepare_dry_run_reports_the_one_file(self):
        root, head = self.prepare_fixture()
        with mock.patch.object(
            prepare_version, "_validate_preparation_checkout",
            return_value=("example/product", "main", head),
        ), mock.patch.object(prepare_version, "advertised_tags", return_value=([], set())):
            result = prepare_version.prepare(root, bump="minor", dry_run=True)
        self.assertEqual(result["files"], ["VERSION"])
        self.assertEqual(result["version"], "1.3.0")

    def test_prepare_writes_one_line_locally(self):
        root, head = self.prepare_fixture()
        before = (root / "pyproject.toml").read_bytes()
        with mock.patch.object(
            prepare_version, "_validate_preparation_checkout",
            return_value=("example/product", "main", head),
        ), mock.patch.object(prepare_version, "advertised_tags", return_value=([], set())):
            result = prepare_version.prepare(root, bump="minor")
        self.assertEqual(result["version"], "1.3.0")
        self.assertEqual([item["path"] for item in result["files"]], ["VERSION"])
        self.assertEqual((root / "pyproject.toml").read_bytes(), before)
        self.assertEqual(self.git("diff", "--name-only").split(), ["VERSION"])


if __name__ == "__main__":
    unittest.main()
