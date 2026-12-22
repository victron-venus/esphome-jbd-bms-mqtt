# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""One command applies a frozen plan to a single-source tree or a legacy one."""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import apply_release_plan  # noqa: E402
import version_plan  # noqa: E402

SHA = "a" * 40


def legacy_policy():
    return {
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
            ],
        },
    }


def state_policy():
    policy = legacy_policy()
    policy["version_state"] = {"file": "VERSION"}
    return policy


def write_tree(root, version):
    (root / "VERSION").write_text(version + "\n")
    (root / "package.json").write_text(
        json.dumps({"name": "@example/product", "version": version}) + "\n"
    )


def freeze(root, policy, channel="beta"):
    plan = version_plan.create_plan("1.2.3", channel, 7 if channel != "stable" else None,
                                    SHA, policy)
    (root / ".release-plan.json").write_text(json.dumps(plan))
    return plan


class ApplyPlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_a_tree_without_version_state_writes_the_plan_exactly_as_sync_did(self):
        # The legacy path keeps the shipped command's behaviour: the same writes,
        # the same input evidence, the same reported version.
        write_tree(self.root, "1.2.3")
        policy = legacy_policy()
        plan = freeze(self.root, policy)
        legacy = self.root / "legacy"
        shutil.copytree(self.root, legacy)
        applied = apply_release_plan.apply_plan(self.root, policy, Path(".release-plan.json"))
        synced = version_plan.sync_versions(legacy, policy, plan)
        version_plan._write_input_evidence(legacy.resolve(), Path(".release-inputs.json"),
                                           policy, plan, synced)
        self.assertEqual(applied["version"], plan["version"])
        self.assertEqual(applied["inputs"], [item["path"] for item in synced])
        for name in ("VERSION", "package.json", ".release-inputs.json"):
            self.assertEqual((self.root / name).read_bytes(), (legacy / name).read_bytes(), name)

    def git(self, *args):
        return subprocess.run(  # nosec B603, B607 - fixed local Git argv in a throwaway repository
            ["git", "-C", str(self.root), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self):
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=Release fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def test_a_single_source_tree_is_stamped_because_sync_refuses_its_placeholders(self):
        write_tree(self.root, "0.0.0-state")
        (self.root / "VERSION").write_text("1.2.3\n")
        policy = state_policy()
        (self.root / ".release-policy.json").write_text(json.dumps(policy))
        sha = self.commit()
        plan = version_plan.create_plan("1.2.3", "beta", 7, sha, policy)
        (self.root / ".release-plan.json").write_text(json.dumps(plan))
        refused = subprocess.run(  # nosec B603 - fixed local interpreter
            [sys.executable, str(ROOT / "scripts" / "version_plan.py"), "sync",
             "--root", str(self.root), "--plan", ".release-plan.json"],
            capture_output=True, text=True,
        )
        self.assertEqual(refused.returncode, 1)
        self.assertIn("Committed version input differs from planned base", refused.stderr)
        result = apply_release_plan.apply_plan(self.root, policy, Path(".release-plan.json"))
        self.assertEqual(result["version"], plan["version"])
        self.assertEqual(json.loads((self.root / "package.json").read_text())["version"],
                         plan["version"])
        evidence = json.loads((self.root / ".release-inputs.json").read_text())
        self.assertEqual(sorted(item["path"] for item in evidence["files"]),
                         ["VERSION", "package.json"])

    def test_the_command_reports_a_refusal_and_exits_nonzero(self):
        write_tree(self.root, "0.0.0-state")
        (self.root / "VERSION").write_text("9.9.9\n")
        policy = state_policy()
        (self.root / ".release-policy.json").write_text(json.dumps(policy))
        freeze(self.root, policy)
        self.assertEqual(apply_release_plan.main(["--root", str(self.root)]), 1)


if __name__ == "__main__":
    unittest.main()
