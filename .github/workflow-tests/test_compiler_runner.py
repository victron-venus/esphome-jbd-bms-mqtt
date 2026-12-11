"""The compiler job keeps its published contract on the shared runner ladder."""

import re
import unittest

from test_metadata_events import definition

LADDER = re.compile(
    r"^victron-venus/venus-os-ci-toolkit/\.github/workflows/runner-ladder\.yml@[0-9a-f]{40}$"
)
CONFIGS = ("jbd-all-batteries.yaml", "jbd-all-batteries1.yaml", "jbd-all-batteries2.yaml")


class CompilerRunnerTests(unittest.TestCase):
    def test_compiler_job_is_reachable_only_through_the_quality_gate(self):
        # Provider selection lives in the shared ladder, so the job carries no
        # runs-on expression. Only a same-repository caller can reach it: a fork
        # pull request cannot invoke a workflow_call-only workflow directly.
        workflow = definition(".github/workflows/ci.yml")
        self.assertEqual(list(workflow["on"]), ["workflow_call"])
        self.assertNotIn("jobs", workflow.get("on", {}))

    def test_compiler_job_keeps_the_published_check_name_and_pin(self):
        job = definition(".github/workflows/ci.yml")["jobs"]["validate"]
        self.assertEqual(job["name"], "ESPHome Config Validation & Compile")
        self.assertRegex(job["uses"], LADDER)
        self.assertEqual(job["permissions"], {"contents": "read", "actions": "write"})
        self.assertEqual(job["with"]["gate-name"], job["name"])

    def test_the_installer_runs_under_python_and_compiles_every_configuration(self):
        payload = definition(".github/workflows/ci.yml")["jobs"]["validate"]
        setup = payload["with"]["setup-command"]
        self.assertRegex(setup, r"(?m)^python3 scripts/install-esphome\.py$")
        self.assertNotRegex(setup, r"bash scripts/install-esphome\.py")
        suite = payload["with"]["suite-command"]
        self.assertRegex(suite, r"(?m)^\s*set -euo pipefail$")
        for config in CONFIGS:
            with self.subTest(config=config):
                self.assertRegex(suite, r"(?m)^\s*" + re.escape(config) + r"(?:; do| \\$)")
        self.assertEqual(CONFIGS, tuple(re.findall(r"(?m)^\s*(jbd-all-batteries\w*\.yaml)", suite)))
        self.assertIn('bash scripts/ci.sh compile "$config"', suite)
        self.assertIn("python scripts/check-generated-series.py --compile", suite)

    def test_the_quality_gate_reaches_the_compiler_job_through_trusted_events(self):
        gate = definition(".github/workflows/quality-gate.yml")
        self.assertEqual(
            sorted(gate["on"]),
            ["merge_group", "pull_request", "push", "schedule", "workflow_call", "workflow_dispatch"],
        )
        caller = gate["jobs"]["check-1"]
        self.assertEqual(caller["uses"], "./.github/workflows/ci.yml")
        self.assertEqual(caller["needs"], ["scope", "workflow-contracts"])
        self.assertEqual(caller["if"], "${{ needs.scope.outputs.run == 'true' }}")
        self.assertEqual(caller["permissions"], {"contents": "read", "actions": "write"})


if __name__ == "__main__":
    unittest.main()
