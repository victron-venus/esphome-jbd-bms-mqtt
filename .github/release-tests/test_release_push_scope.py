# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Prove the narrow main-push exception without weakening release validation."""

import hashlib
import importlib.util
import json
import os
import subprocess  # nosec B404: fixed interpreter and Git argv, shell is never enabled
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


with patch.dict(sys.modules, {"change_scope": load("change_scope")}):
    SCOPE = load("release_push_scope")

BASE = "a" * 40
HEAD = "b" * 40
PATHS = [
    "tests/helpers/aspect-readiness-diagnostics.cjs",
    "tests/test_hls_aspect_fixture.cjs",
    "tests/test_native_local_media_siblings.py",
]


def event(before=BASE, after=HEAD):
    return {
        "ref": "refs/heads/main",
        "repository": {"default_branch": "main"},
        "before": before,
        "after": after,
        "created": False,
        "deleted": False,
        "forced": False,
    }


def record(
    path, status="M", old_mode="100644", new_mode="100644", old_hash=BASE, new_hash=HEAD
):
    return f":{old_mode} {new_mode} {old_hash} {new_hash} {status}\0{path}\0".encode()


class WorkflowShellTests(unittest.TestCase):
    """Reject shell overrides that would replace the audited run commands."""

    @staticmethod
    def workflow():
        return {
            "jobs": {
                "scope": {"steps": [{"id": "scope"}]},
                "prepare": {
                    "steps": [
                        {"id": "metadata"},
                        {
                            "name": "Retain test-only push admission",
                            "uses": f"actions/upload-artifact@{BASE}",
                        },
                    ]
                },
            }
        }

    def test_every_shell_scope_is_rejected(self):
        mutations = {
            "workflow": lambda workflow: workflow.update(
                defaults={"run": {"shell": "bash -c true {0}"}}
            ),
            "job": lambda workflow: workflow["jobs"]["prepare"].update(
                defaults={"run": {"shell": "bash -c true {0}"}}
            ),
            # The fixture value is never executed; it only has to be rejected.
            "step": lambda workflow: workflow["jobs"]["prepare"]["steps"][0].update(
                shell="bash -c true {0}"  # nosec B604
            ),
        }
        for name, mutate in mutations.items():
            with self.subTest(scope=name):
                workflow = self.workflow()
                mutate(workflow)
                with self.assertRaisesRegex(ValueError, "overrides the run shell"):
                    SCOPE.reject_shell_override(
                        workflow,
                        [workflow["jobs"]["scope"], workflow["jobs"]["prepare"]],
                    )

    def test_reviewed_workflow_enforces_the_shell_guard(self):
        workflow = self.workflow()
        workflow["jobs"]["prepare"]["defaults"] = {
            "run": {"shell": "bash -c true {0}"}
        }
        with self.assertRaisesRegex(ValueError, "overrides the run shell"):
            SCOPE.validate_workflow(
                {"change_scope": {"automatic_release_test_paths": PATHS}}, workflow
            )


def admitted_workflow(build="${{ steps.metadata.outputs.build }}"):
    """Return one reviewed workflow in the shape BaseLoader presents to the check."""
    receipt = SCOPE.receipt_step(f"actions/upload-artifact@{BASE}")
    # Workflow contracts use BaseLoader; normalize its scalar representation.
    receipt["with"]["include-hidden-files"] = "true"
    receipt["with"]["retention-days"] = "14"
    return {
        "jobs": {
            "scope": {
                "steps": [
                    {
                        "id": "scope",
                        "env": {"FORCE_FULL": "true"},
                        "run": (
                            'args=()\nif [[ "$FORCE_FULL" == true ]]; then args+=(--force); fi\n'
                            'python3 scripts/change_scope.py "${args[@]}" '
                            '--documentation-paths-json "$DOCUMENTATION_PATHS" '
                            '--required-paths-json "$REQUIRED_PATHS" '
                            '--platform-paths-json "$PLATFORM_PATHS"\n'
                        ),
                    }
                ],
                "outputs": {
                    "run": "${{ steps.scope.outputs.run }}",
                    "reason": "${{ steps.scope.outputs.reason }}",
                    "platform": "${{ steps.scope.outputs.platform }}",
                },
            },
            "prepare": {
                "needs": "scope",
                "if": "${{ needs.scope.outputs.run == 'true' }}",
                "outputs": {
                    "channel": "${{ steps.metadata.outputs.channel }}",
                    "build": build,
                    "status": "${{ steps.metadata.outputs.status }}",
                },
                "steps": [
                    {
                        "id": "metadata",
                        "run": (
                            "python3 scripts/release_versioned.py prepare "
                            '--repo "$GITHUB_REPOSITORY"'
                        ),
                    },
                    receipt,
                ],
            },
        }
    }


class PrepareOutputTests(unittest.TestCase):
    """Downstream jobs read the job output, so prepare must republish it."""

    POLICY = {"change_scope": {"automatic_release_test_paths": PATHS}}

    def test_reviewed_workflow_publishes_the_step_build_output(self):
        SCOPE.validate_workflow(self.POLICY, admitted_workflow())

    def test_missing_or_rewritten_build_output_is_rejected(self):
        for case in ("missing", "rewritten"):
            workflow = admitted_workflow()
            outputs = workflow["jobs"]["prepare"]["outputs"]
            if case == "missing":
                outputs.pop("build")
            else:
                outputs["build"] = "${{ steps.metadata.outputs.channel }}"
            with self.subTest(case=case), self.assertRaisesRegex(
                ValueError, "build job output"
            ):
                SCOPE.validate_workflow(self.POLICY, workflow)

    def test_non_mapping_outputs_are_rejected(self):
        workflow = admitted_workflow()
        workflow["jobs"]["prepare"]["outputs"] = "build"
        with self.assertRaisesRegex(ValueError, "build job output"):
            SCOPE.validate_workflow(self.POLICY, workflow)


class ClassifierTests(unittest.TestCase):
    def test_helper_supports_existing_package_import_callers(self):
        result = subprocess.run(  # nosec B603
            [
                sys.executable,
                "-B",
                "-c",
                "from scripts import release_push_scope; assert release_push_scope.decision('not-main-push')['test_only'] is False",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def classify_raw(self, raw, payload=None, kind="push", runner=HEAD):
        def git(_repo, operation, revision=""):
            if operation == "shallow":
                return b"false\n"
            if operation == "commit-type":
                return b"commit\n"
            self.assertEqual(operation, "diff")
            self.assertEqual(revision, f"{BASE}..{HEAD}")
            return raw

        with patch.object(SCOPE.change_scope, "git", side_effect=git):
            return SCOPE.classify("unused", kind, payload or event(), runner, PATHS)

    def test_exact_three_file_profile_and_each_regular_addition_or_modification(self):
        result = self.classify_raw(b"".join(record(path) for path in PATHS))
        self.assertTrue(result["test_only"])
        self.assertEqual(result["test_paths"], PATHS)
        self.assertEqual(result["before"], BASE)
        self.assertEqual(result["after"], HEAD)
        for path in PATHS:
            for raw in (record(path), record(path, "A", "000000", old_hash="0" * 40)):
                with self.subTest(path=path, raw=raw):
                    self.assertTrue(self.classify_raw(raw)["test_only"])

    def test_mixed_unknown_production_config_dependency_and_documentation_stay_full(
        self,
    ):
        for path in (
            "src/channels.ts",
            "package-lock.json",
            "Cargo.lock",
            "README.md",
            "docs/example.md",
            "CHANGELOG.md",
            ".github/workflows/ci.yml",
            "scripts/release_push_scope.py",
            "tests/new-test.py",
            "tests/fixtures/media.mp4",
            "tests/helpers/other.cjs",
            "../tests/test_hls_aspect_fixture.cjs",
        ):
            for raw in (record(path), record(PATHS[0]) + record(path)):
                with self.subTest(path=path):
                    self.assertFalse(self.classify_raw(raw)["test_only"])

    def test_nonregular_deletion_rename_mode_change_and_invalid_headers_stay_full(self):
        cases = [
            record(PATHS[0], "D", new_mode="000000", new_hash="0" * 40),
            record(PATHS[0], "R100"),
            record(PATHS[0], "T"),
            record(PATHS[0], old_mode="100755"),
            record(PATHS[0], new_mode="100755"),
            record(PATHS[0], new_mode="120000"),
            record(PATHS[0], new_mode="160000"),
            record(PATHS[0], old_hash="0" * 40),
            record(PATHS[0], new_hash="0" * 40),
            record(PATHS[0], new_hash=BASE),
            record(PATHS[0], old_hash="-option"),
            record(PATHS[0], "A", "000000"),
            record(PATHS[0]) + record(PATHS[0]),
            record(PATHS[0]).replace(b":100644", b"100644"),
            b"invalid\0path\0",
            b"header\0",
            b"",
            b"\xff\0\xff\0",
            record(PATHS[0])[:-1],
            record(PATHS[0]) + b"unterminated",
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                self.assertFalse(self.classify_raw(raw)["test_only"])
        with patch.object(SCOPE.change_scope, "MAX_DIFF_BYTES", 10):
            self.assertFalse(self.classify_raw(record(PATHS[0]))["test_only"])

    def test_nonpush_events_never_read_git_or_skip(self):
        with patch.object(SCOPE.change_scope, "git") as git:
            for kind in (
                "workflow_dispatch",
                "schedule",
                "pull_request",
                "merge_group",
                "",
                "other",
            ):
                with self.subTest(kind=kind):
                    self.assertFalse(
                        SCOPE.classify("unused", kind, event(), HEAD, PATHS)[
                            "test_only"
                        ]
                    )
            git.assert_not_called()

    def test_nonmain_created_deleted_forced_or_incomplete_events_stay_full(self):
        cases = [
            None,
            [],
            {},
            {**event(), "ref": "refs/heads/topic"},
            {**event(), "repository": {"default_branch": "other"}},
            {**event(), "repository": None},
        ]
        for flag in ("created", "deleted", "forced"):
            for value in (True, None, "false", 0):
                cases.append({**event(), flag: value})
            missing = event()
            del missing[flag]
            cases.append(missing)
        with patch.object(SCOPE.change_scope, "git") as git:
            for payload in cases:
                self.assertFalse(
                    SCOPE.classify("unused", "push", payload, HEAD, PATHS)["test_only"]
                )
            git.assert_not_called()

    def test_invalid_or_stale_revisions_stay_full(self):
        with patch.object(SCOPE.change_scope, "git") as git:
            for field in ("before", "after"):
                for value in ("0" * 40, "abc", "A" * 40, "--help", None, 42):
                    self.assertFalse(
                        SCOPE.classify(
                            "unused", "push", {**event(), field: value}, HEAD, PATHS
                        )["test_only"]
                    )
            for runner in ("", BASE, "--help"):
                self.assertFalse(
                    SCOPE.classify("unused", "push", event(), runner, PATHS)[
                        "test_only"
                    ]
                )
            git.assert_not_called()

    def test_missing_objects_shallow_history_and_git_errors_stay_full(self):
        results = (
            [b"true\n"],
            [b"false\n", b"blob\n"],
            [b"false\n", b"commit\n", subprocess.CalledProcessError(128, "git")],
            [OSError("missing Git")],
            [subprocess.TimeoutExpired("git", 30)],
        )
        for calls in results:
            with (
                self.subTest(calls=calls),
                patch.object(SCOPE.change_scope, "git", side_effect=calls),
            ):
                self.assertFalse(
                    SCOPE.classify("unused", "push", event(), HEAD, PATHS)["test_only"]
                )

    def test_current_push_returns_bounded_admission_without_event_secrets(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = event()
            payload["commits"] = [{"message": "secret https://private.invalid/token"}]
            (root / "event.json").write_text(json.dumps(payload))
            env = {
                "GITHUB_EVENT_PATH": str(root / "event.json"),
                "GITHUB_EVENT_NAME": "push",
                "GITHUB_SHA": HEAD,
                "GITHUB_OUTPUT": str(root / "outputs"),
            }
            raw = b"".join(record(path) for path in PATHS)
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(
                    SCOPE.change_scope,
                    "git",
                    side_effect=[b"false", b"commit", b"commit", raw],
                ),
            ):
                result = SCOPE.current_push(root, PATHS, "main")
            self.assertEqual(
                result,
                {
                    "schema": 1,
                    "test_only": True,
                    "reason": "test-infrastructure-only",
                    "before": BASE,
                    "after": HEAD,
                    "diff_sha256": hashlib.sha256(raw).hexdigest(),
                    "test_paths": PATHS,
                },
            )
            receipt = json.dumps(result)
            self.assertLess(len(receipt), 1024)
            self.assertNotIn("private.invalid", receipt)
            self.assertNotIn("secret", receipt)
            self.assertEqual(list(root.iterdir()), [root / "event.json"])

    def test_current_push_unreadable_malformed_and_oversized_events_stay_full(self):
        with tempfile.TemporaryDirectory() as directory:
            event_path = Path(directory) / "event.json"
            env = {
                "GITHUB_EVENT_PATH": str(event_path),
                "GITHUB_EVENT_NAME": "push",
                "GITHUB_SHA": HEAD,
            }
            for content in (None, b"{", b"\xff", b"[]", json.dumps(event()).encode().ljust(1025)):
                if content is not None:
                    event_path.write_bytes(content)
                with (
                    self.subTest(content=content),
                    patch.dict(os.environ, env, clear=True),
                    patch.object(SCOPE.change_scope, "MAX_DIFF_BYTES", 1024),
                    patch.object(SCOPE.change_scope, "git") as git,
                ):
                    result = SCOPE.current_push(directory, PATHS, "main")
                    self.assertFalse(result["test_only"])
                    self.assertEqual(result["reason"], "invalid-event")
                    git.assert_not_called()

    def test_current_push_accepts_event_at_size_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            event_path = Path(directory) / "event.json"
            event_path.write_bytes(json.dumps(event()).encode().ljust(1024))
            env = {
                "GITHUB_EVENT_PATH": str(event_path),
                "GITHUB_EVENT_NAME": "push",
                "GITHUB_SHA": HEAD,
            }
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(SCOPE.change_scope, "MAX_DIFF_BYTES", 1024),
                patch.object(
                    SCOPE.change_scope,
                    "git",
                    side_effect=[b"false", b"commit", b"commit", record(PATHS[0])],
                ),
            ):
                self.assertTrue(SCOPE.current_push(directory, PATHS, "main")["test_only"])


class CompleteGitRangeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git("init", "-q", "-b", "main")
        for path in [*PATHS, "src/channels.ts"]:
            self.write(path, "baseline\n")
        self.base = self.commit("baseline")

    def git(self, *arguments):
        env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        }
        # Fixed Git argv against this test's own temporary repository.
        return subprocess.check_output(  # nosec B603, B607
            [
                "git",
                "-c",
                "core.hooksPath=" + os.devnull,
                "-c",
                "commit.gpgsign=false",
                *arguments,
            ],
            cwd=self.root,
            env=env,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        ).strip()

    def write(self, path, value):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value)

    def commit(self, message):
        self.git("add", "--all")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def test_main_merge_compares_before_to_merge_tip_for_all_three_test_files(self):
        self.git("checkout", "-qb", "test-topic")
        for path in PATHS:
            self.write(path, "extended fixture\n")
            self.commit("extend fixture")
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "-qm", "merge tests", "test-topic")
        tip = self.git("rev-parse", "HEAD")
        result = SCOPE.classify(self.root, "push", event(self.base, tip), tip, PATHS)
        self.assertTrue(result["test_only"])
        self.assertEqual(result["test_paths"], PATHS)

    def test_earlier_production_commit_in_same_push_cannot_hide_behind_last_test_commit(
        self,
    ):
        self.write("src/channels.ts", "production change\n")
        earlier = self.commit("change production")
        self.write(PATHS[0], "test-only tail\n")
        tip = self.commit("change test")
        self.assertTrue(
            SCOPE.classify(self.root, "push", event(earlier, tip), tip, PATHS)[
                "test_only"
            ]
        )
        self.assertFalse(
            SCOPE.classify(self.root, "push", event(self.base, tip), tip, PATHS)[
                "test_only"
            ]
        )


if __name__ == "__main__":
    unittest.main()
