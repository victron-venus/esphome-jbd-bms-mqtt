# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Offline release-profile policy, gate and immutable-evidence contracts."""

import copy
import importlib.util
import json
import os
# Subprocesses use explicit argv and never a shell.
import subprocess  # nosec B404
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import release_control as rc  # noqa: E402
import release_validation as validation  # noqa: E402

# The profile generator lives here and is not part of what a consumer is rendered.
INSTALLER = ROOT / "scripts" / "install_release.py"
GENERATOR_ONLY = unittest.skipUnless(
    INSTALLER.exists(),
    "the profile generator is toolkit-only; a rendered consumer ships its output, not itself")


def policy():
    return {
        "mode": "release",
        "single_entry_ci": True,
        "versioning": {},
        "validation_workflows": ["ci.yml", "native.yml", "codeql.yml"],
        "channel_validation_workflows": {"beta": ["beta-checks.yml"]},
    }


class ReleaseValidationTests(unittest.TestCase):
    def results(self, channel):
        rows = {
            key: {"result": value}
            for key, value in validation.expected_results(policy(), channel).items()
        }
        rows["scope"]["outputs"] = {"run": "true"}
        return rows

    def test_beta_adds_its_checks_to_the_default_set(self):
        """A release proves at least what the mainline proves, on every channel."""
        for channel in ("beta", "rc", "nightly", "stable"):
            rows = self.results(channel)
            validation.check_results(policy(), channel, rows)
            self.assertEqual(rows["check-0"]["result"], "success")
            self.assertEqual(rows["beta-check-0"]["result"],
                             "success" if channel == "beta" else "skipped")
        reduced = self.results("beta")
        reduced["check-0"]["result"] = "skipped"
        with self.assertRaises(ValueError):
            validation.check_results(policy(), "beta", reduced)

    def test_every_bad_result_and_missing_or_extra_job_is_rejected(self):
        config = policy()
        for channel in ("beta", "rc", "stable", "nightly"):
            original = self.results(channel)
            for name, row in original.items():
                for result in {"success", "skipped", "failure", "cancelled"} - {
                    row["result"]
                }:
                    with self.subTest(channel=channel, name=name, result=result):
                        rows = copy.deepcopy(original)
                        rows[name]["result"] = result
                        with self.assertRaises(ValueError):
                            validation.check_results(config, channel, rows)
                rows = copy.deepcopy(original)
                del rows[name]
                with self.assertRaises(ValueError):
                    validation.check_results(config, channel, rows)
            original["unexpected"] = {"result": "success"}
            with self.assertRaises(ValueError):
                validation.check_results(config, channel, original)

    def test_bad_policy_cannot_reduce_rc_or_hide_validators(self):
        base = policy()
        for config in (
            None,
            {},
            {"rc": ["fast.yml"]},
            {"beta": []},
            {"beta": "fast.yml"},
            {"beta": ["../fast.yml"]},
            {"beta": [validation.WORKFLOW]},
            {"beta": ["fast.yml", "fast.yml"]},
            {"beta": [None]},
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                validation.channel_workflows(
                    {**base, "channel_validation_workflows": config}
                )
        for key, value in (
            ("mode", "validation-only"),
            ("ci_execution", "local"),
            ("single_entry_ci", False),
            ("versioning", None),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                validation.channel_workflows({**base, key: value})
        with self.assertRaises(ValueError):
            validation.profile(base, "unknown")

    def test_old_manifest_is_unchanged_but_new_profile_cannot_be_omitted_or_relabelled(
        self,
    ):
        old = {"source_policy": {"data": {}}, "channel": "rc"}
        rc.validate_validation_manifest(old)
        for channel in ("beta", "rc"):
            manifest = {
                "source_policy": {"data": policy()},
                "channel": channel,
                "validation_profile": validation.profile(policy(), channel),
            }
            rc.validate_validation_manifest(manifest)
            for wrong in (
                None,
                validation.profile(policy(), "nightly"),
                {**manifest["validation_profile"], "schema": True},
                {**manifest["validation_profile"], "workflows": []},
            ):
                with (
                    self.subTest(channel=channel, wrong=wrong),
                    self.assertRaises(rc.ReleaseError),
                ):
                    rc.validate_validation_manifest(
                        {**manifest, "validation_profile": wrong}
                    )

    def test_successful_fast_beta_cannot_be_promoted(self):
        manifest = {
            "schema": 1,
            "repository": "owner/repo",
            "version": "1.2.3",
            "channel": "beta",
            "tag": "v1.2.3-beta.1",
            "validation_profile": validation.profile(policy(), "beta"),
        }
        raw = rc.json_bytes(manifest)
        with self.assertRaisesRegex(rc.ReleaseError, "Only release candidates"):
            rc.validate_manifest(raw, "owner/repo", manifest["tag"])

    def test_run_proof_requires_channel_marker_ci_success_and_exact_sha(self):
        sha = "a" * 40
        jobs = [
            {
                "name": name,
                "status": "completed",
                "conclusion": "success",
                "head_sha": sha,
            }
            for name in ("checks / CI gate", "checks / Validation profile (beta)")
        ]
        validation.check_run_jobs(jobs, "beta", sha)
        with self.assertRaises(ValueError):
            validation.check_run_jobs(jobs, "rc", sha)
        for index in range(2):
            for field, value in (
                ("status", "in_progress"),
                ("conclusion", "skipped"),
                ("head_sha", "b" * 40),
            ):
                bad = copy.deepcopy(jobs)
                bad[index][field] = value
                with self.assertRaises(ValueError):
                    validation.check_run_jobs(bad, "beta", sha)
            with self.assertRaises(ValueError):
                validation.check_run_jobs(jobs[:index] + jobs[index + 1 :], "beta", sha)
            with self.assertRaises(ValueError):
                validation.check_run_jobs(jobs + [jobs[index]], "beta", sha)

    def test_real_gate_cli_rejects_pr_or_wrong_dispatch_channel(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".release-policy.json").write_text(json.dumps(policy()))
            event = root / "event.json"
            event.write_text(json.dumps({"inputs": {"channel": "rc"}}))
            for kind, channel, expected in (
                ("push", "beta", 0),
                ("schedule", "nightly", 0),
                ("workflow_dispatch", "rc", 0),
                ("workflow_dispatch", "beta", 1),
                ("pull_request", "beta", 1),
            ):
                result = subprocess.run(  # nosec B603 - reviewed local CLI with explicit fixture argv
                    [
                        sys.executable,
                        str(ROOT / "scripts/release_validation.py"),
                        "gate",
                        "--channel",
                        channel,
                    ],
                    cwd=root,
                    env={
                        **os.environ,
                        "GITHUB_EVENT_NAME": kind,
                        "GITHUB_EVENT_PATH": str(event),
                        "RESULTS": json.dumps(self.results(channel)),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_a_starved_validator_is_named_instead_of_refused(self):
        """Every channel publishes past a leg no runner was placed on, and says which.

        `4alvit/room-inventory-ios`'s `check-0 / Core and iOS tests` settled
        `completed/cancelled` with `runner_name: ""` and no step after 59 minutes in
        the queue; that is the absence of a verdict, so the release names it rather
        than failing for a runner that never arrived.
        """
        jobs = [{"name": "check-0 / Core and iOS tests", "status": "completed",
                 "conclusion": "cancelled", "runner_name": "", "steps": []}]
        for channel in ("beta", "rc", "stable", "nightly"):
            rows = self.results(channel)
            rows["check-0"]["result"] = "cancelled"
            with self.subTest(channel=channel):
                self.assertEqual(
                    validation.check_results(policy(), channel, rows, jobs),
                    ("check-0:Core and iOS tests",))
                rows["check-0"]["result"] = "abandoned"
                self.assertEqual(
                    validation.check_results(policy(), channel, rows, jobs),
                    ("check-0:Core and iOS tests",))

    def test_an_rc_starved_macos_leg_is_named_instead_of_refused(self):
        """`open-ott-play/ottplay-foss` rc run 52033608542: the macOS leg starved.

        `check-0` became `abandoned` because its macOS-15 Unix multiview worker was
        cancelled with no runner and no step after fifteen minutes queued; no test
        failed. The rc gate names the leg instead of refusing the release.
        """
        rows = self.results("rc")
        rows["check-0"]["result"] = "abandoned"
        jobs = [
            {"name": "check-0 / Linux and macOS tests", "status": "completed",
             "conclusion": "success", "runner_name": "GitHub Actions 1",
             "steps": [{"name": "run"}]},
            {"name": "check-0 / Unix multiview (macos-15)", "status": "completed",
             "conclusion": "cancelled", "runner_name": "", "steps": []},
        ]
        self.assertEqual(
            validation.check_results(policy(), "rc", rows, jobs),
            ("check-0:Unix multiview (macos-15)",))

    def test_a_starved_job_of_a_landed_validator_is_named_by_its_own_name(self):
        """A validator is a container: one worker without a runner is not all of them.

        `victron-venus/venus-os-ci-toolkit`'s `check-2` settled `abandoned` while
        thirty-eight of its forty jobs were placed and passed, because two hosted
        `macos-26` workers were never given a machine. Judging the validator as a
        whole published that as a failed leg.
        """
        jobs = [
            {"name": "check-0 / Core and iOS tests", "status": "completed",
             "conclusion": "success", "runner_name": "GitHub Actions 1",
             "steps": [{"name": "run"}]},
            {"name": "check-0 / Secret recovery (macos-26, 3.14)", "status": "completed",
             "conclusion": "cancelled", "runner_name": "", "steps": []},
        ]
        for channel in ("beta", "rc", "stable", "nightly"):
            rows = self.results(channel)
            rows["check-0"]["result"] = "abandoned"
            with self.subTest(channel=channel):
                self.assertEqual(
                    validation.check_results(policy(), channel, rows, jobs),
                    ("check-0:Secret recovery (macos-26, 3.14)",))

    def test_a_job_that_ran_and_failed_refuses_beside_a_starved_sibling(self):
        """`room-inventory-ios`'s sibling took eight steps: that is a verdict, not an absence."""
        jobs = [
            {"name": "check-0 / Core and iOS tests", "status": "completed",
             "conclusion": "cancelled", "runner_name": "", "steps": []},
            {"name": "check-0 / Recovery journey", "status": "completed",
             "conclusion": "cancelled", "runner_name": "GitHub Actions 1000196433",
             "steps": [{"name": "run"}] * 8},
        ]
        for channel in ("beta", "rc", "stable", "nightly"):
            rows = self.results(channel)
            rows["check-0"]["result"] = "cancelled"
            with self.subTest(channel=channel), self.assertRaisesRegex(
                ValueError, "after 8 step"
            ):
                validation.check_results(policy(), channel, rows, jobs)

    def test_every_other_unsettled_validator_still_refuses(self):
        for channel in ("beta", "rc", "stable", "nightly"):
            for actual in ("failure", "cancelled", "timed_out", "skipped"):
                rows = self.results(channel)
                rows["check-0"]["result"] = actual
                with self.subTest(channel=channel, actual=actual):
                    with self.assertRaises(ValueError):
                        validation.check_results(policy(), channel, rows)

    def test_a_cancelled_validator_that_ran_a_step_refuses_with_its_evidence(self):
        jobs = [{"name": "check-0 / Recovery journey", "status": "completed",
                 "conclusion": "cancelled", "runner_name": "GitHub Actions 1000196433",
                 "steps": [{"name": "step"}] * 8}]
        for channel in ("beta", "rc", "stable", "nightly"):
            rows = self.results(channel)
            rows["check-0"]["result"] = "cancelled"
            with self.subTest(channel=channel), self.assertRaisesRegex(
                ValueError, "8 step\\(s\\) on GitHub Actions"
            ):
                validation.check_results(policy(), channel, rows, jobs)

    def test_a_runner_with_no_step_and_a_missing_job_both_refuse(self):
        for channel in ("beta", "rc", "stable", "nightly"):
            rows = self.results(channel)
            rows["check-0"]["result"] = "cancelled"
            with self.subTest(channel=channel):
                with self.assertRaisesRegex(ValueError, "no step is recorded"):
                    validation.check_results(policy(), channel, rows, [{
                        "name": "check-0 / Core and iOS tests", "status": "completed",
                        "conclusion": "cancelled", "runner_name": "GitHub Actions 1",
                        "steps": []}])
                with self.assertRaisesRegex(ValueError, "no job of this run carries this name"):
                    validation.check_results(policy(), channel, rows, [])

    def test_unreadable_jobs_refuse_on_every_channel(self):
        """An unreadable job list is never a silent pass, on any channel."""
        for channel in ("beta", "rc", "stable", "nightly"):
            rows = self.results(channel)
            rows["check-0"]["result"] = "cancelled"
            with self.subTest(channel=channel):
                with self.assertRaisesRegex(ValueError, "no job of this run carries this name"):
                    validation.check_results(policy(), channel, rows, None)
                with self.assertRaisesRegex(ValueError, "no job of this run carries this name"):
                    validation.check_results(policy(), channel, rows, [])
                with self.assertRaisesRegex(ValueError, "has not settled"):
                    validation.check_results(policy(), channel, rows, [{
                        "name": "check-0 / Core and iOS tests", "status": "in_progress",
                        "conclusion": None, "runner_name": "", "steps": []}])

    def test_a_green_profile_names_nothing(self):
        for channel in ("beta", "rc", "stable", "nightly"):
            with self.subTest(channel=channel):
                self.assertEqual(
                    validation.check_results(policy(), channel, self.results(channel)), ())

    def test_the_gate_publishes_the_count_where_the_release_reads_it(self):
        with tempfile.TemporaryDirectory() as area:
            paths = {name: os.path.join(area, name)
                     for name in ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_STEP_SUMMARY")}
            with patch.dict(os.environ, {**paths, "GITHUB_REPOSITORY": "owner/repo"}):
                validation.publish(("check-0", "beta-check-0"))
                validation.publish(())
            for env_name, key in (("GITHUB_OUTPUT", "unevaluated"),
                                  ("GITHUB_ENV", "UNELEVALUATED_LEGS")):
                with open(paths[env_name], encoding="utf-8") as handle:
                    written = handle.read()
                self.assertIn(key + "=unevaluated: 2 (owner/repo#check-0, "
                              "owner/repo#beta-check-0)\n", written)
                self.assertIn(key + "=\n", written)
                self.assertNotIn("unevaluated: 0", written)
            with open(paths["GITHUB_STEP_SUMMARY"], encoding="utf-8") as handle:
                self.assertIn("unevaluated: 2 (owner/repo#check-0", handle.read())

    def test_the_rc_gate_publishes_the_unevaluated_legs_where_the_release_reads_them(self):
        with tempfile.TemporaryDirectory() as area:
            root = Path(area)
            (root / ".release-policy.json").write_text(json.dumps(policy()))
            event = root / "event.json"
            event.write_text(json.dumps({"inputs": {"channel": "rc"}}))
            paths = {name: os.path.join(area, name)
                     for name in ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_STEP_SUMMARY")}
            rows = self.results("rc")
            rows["check-0"]["result"] = "abandoned"
            jobs = [{"name": "check-0 / Unix multiview (macos-15)", "status": "completed",
                     "conclusion": "cancelled", "runner_name": "", "steps": []}]
            previous = os.getcwd()
            os.chdir(root)
            try:
                with patch.dict(os.environ, {
                    **paths,
                    "GITHUB_REPOSITORY": "owner/repo",
                    "GITHUB_EVENT_NAME": "workflow_dispatch",
                    "GITHUB_EVENT_PATH": str(event),
                    "RESULTS": json.dumps(rows),
                }), patch.object(
                    validation.evidence(), "for_this_run", return_value=(jobs, "")
                ), patch("sys.argv", ["release_validation.py", "gate", "--channel", "rc"]):
                    validation.main()
            finally:
                os.chdir(previous)
            expected = ("unevaluated: 1 (owner/repo#check-0:Unix multiview (macos-15))")
            for env_name, key in (("GITHUB_OUTPUT", "unevaluated"),
                                  ("GITHUB_ENV", "UNELEVALUATED_LEGS")):
                with open(paths[env_name], encoding="utf-8") as handle:
                    self.assertIn(key + "=" + expected + "\n", handle.read())
            with open(paths["GITHUB_STEP_SUMMARY"], encoding="utf-8") as handle:
                self.assertIn(expected, handle.read())

    def test_a_gate_output_that_cannot_be_written_fails(self):
        with tempfile.TemporaryDirectory() as area:
            missing = os.path.join(area, "missing", "output")
            with patch.dict(
                os.environ,
                {"GITHUB_OUTPUT": missing, "GITHUB_ENV": "",
                 "GITHUB_STEP_SUMMARY": missing},
            ):
                with self.assertRaises(OSError):
                    validation.publish(())
            with patch.dict(
                os.environ,
                {"GITHUB_OUTPUT": "", "GITHUB_ENV": "",
                 "GITHUB_STEP_SUMMARY": missing},
            ):
                validation.publish(())

    @GENERATOR_ONLY
    def test_the_rendered_profile_carries_the_token_and_its_output(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("install_release", INSTALLER)
        generator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(generator)
        gate = generator.release_quality(policy())["jobs"]["gate"]
        self.assertEqual(gate["steps"][1]["env"]["GH_TOKEN"], generator.GITHUB_TOKEN)
        self.assertEqual(gate["steps"][1]["id"], "profile")
        self.assertEqual(gate["outputs"]["unevaluated"],
                         "${{ steps.profile.outputs.unevaluated }}")
        pipeline = generator.release({**policy(), "repository": "owner/repo",
                                      "versioning": {"kind": "single"},
                                      "release_notes": "CHANGELOG.md"})
        self.assertEqual(pipeline["jobs"]["gate"]["outputs"]["unevaluated"],
                         "${{ steps.unevaluated.outputs.unevaluated }}")
        self.assertEqual(pipeline["jobs"]["gate"]["steps"][-1]["env"]["LEGS"],
                         "${{ needs.checks.outputs.unevaluated || "
                         "steps.profile.outputs.unevaluated }}")
        for job in ("candidate", "final"):
            step = next(item for item in pipeline["jobs"][job]["steps"]
                        if "UNELEVALUATED_LEGS" in (item.get("env") or {}))
            self.assertEqual(step["env"]["UNELEVALUATED_LEGS"],
                             "${{ needs.gate.outputs.unevaluated }}")
        legacy = generator.release({**policy(), "repository": "owner/repo",
                                    "channel_validation_workflows": {}, "versioning": None})
        self.assertNotIn("outputs", legacy["jobs"]["gate"])

    @GENERATOR_ONLY
    def test_the_runtime_ships_the_evidence_reader_the_gate_imports(self):
        """A consumer runs `release_validation.py`, which imports its sibling module."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("install_release", INSTALLER)
        generator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(generator)
        shipped = generator.runtime_release_files(ROOT, policy())
        self.assertIn("scripts/unevaluated_legs.py", shipped)
        self.assertIn("scripts/release_validation.py", shipped)

    def test_direct_stable_bypassed_legs_name_the_skipped_validation_matrix(self):
        config = {
            **policy(),
            "runner_ladder": {
                "toolkit_ref": "a" * 40,
                "suite": "python3 -m unittest",
            },
            "coverage": {
                "toolkit_ref": "a" * 40,
                "reports": [{
                    "name": "unit",
                    "workflow": "ci.yml",
                    "job": "test",
                    "path": "coverage.xml",
                    "format": "cobertura",
                    "required": True,
                }],
            },
        }
        self.assertEqual(
            validation.bypassed_legs(config),
            (
                "checks/scope",
                "checks/attribution",
                "checks/agent-config",
                "checks/check-0",
                "checks/check-1",
                "checks/check-2",
                "checks/suite",
                "checks/workflow-contracts",
                "checks/release-contracts",
                "checks/coverage-unit",
            ),
        )
        self.assertNotIn("checks/beta-check-0", validation.bypassed_legs(config))
        self.assertNotIn("checks/gate", validation.bypassed_legs(config))
        with self.assertRaisesRegex(ValueError, "only for stable"):
            validation.bypassed_legs(config, "rc")

    def test_direct_stable_validation_skips_profile_but_still_checks_fuzz(self):
        if importlib.util.find_spec("release_fuzz") is None:
            self.skipTest("Optional fuzz adapter is not installed in this generated consumer")
        config = {
            **policy(),
            "fuzzing": {"toolkit_ref": "a" * 40},
        }
        run = {"id": 7, "run_attempt": 1, "head_sha": "a" * 40}

        class Jobs:
            def __init__(self, jobs):
                self.jobs = jobs

            def pages(self, path, field=None):
                self.assert_path = path
                return self.jobs

        rc.validate_validation_run(
            Jobs([{"name": "fuzz / RC fuzzing", "conclusion": "skipped"}]),
            run, config, "stable", direct=True,
        )
        with self.assertRaisesRegex(rc.ReleaseError, "Fuzzing must not run outside RC"):
            rc.validate_validation_run(
                Jobs([{"name": "fuzz / RC fuzzing", "conclusion": "success"}]),
                run, config, "stable", direct=True,
            )
        with self.assertRaisesRegex(rc.ReleaseError, "must skip validation checks"):
            rc.validate_validation_run(
                Jobs([
                    {"name": "checks / CI gate", "conclusion": "success"},
                    {"name": "fuzz / RC fuzzing", "conclusion": "skipped"},
                ]),
                run, config, "stable", direct=True,
            )
        with self.assertRaisesRegex(rc.ReleaseError, "exactly one channel profile"):
            rc.validate_validation_run(
                Jobs([{"name": "fuzz / RC fuzzing", "conclusion": "skipped"}]),
                run, config, "stable",
            )
        with self.assertRaisesRegex(rc.ReleaseError, "only to stable"):
            rc.validate_validation_run(Jobs([]), run, config, "rc", direct=True)

    def test_legacy_policy_does_not_require_new_run_api_calls(self):
        with patch.object(rc.GitHub, "pages") as pages:
            rc.validate_validation_run(rc.GitHub("owner/repo"), {}, {}, "rc")
        pages.assert_not_called()


if __name__ == "__main__":
    unittest.main()
