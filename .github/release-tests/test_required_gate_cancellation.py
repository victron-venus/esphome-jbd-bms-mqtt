# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Required aggregate checks run after cancellation and reject incomplete validation."""

import ast
import json
# Subprocesses use explicit argv and never a shell.
import subprocess  # nosec B404
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


class RequiredGateCancellationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = yaml.safe_load((ROOT / ".github/workflows/quality-gate.yml").read_text())
        policy = json.loads((ROOT / ".release-policy.json").read_text())
        always_workflows = {
            f"./.github/workflows/{name}"
            for name in policy["change_scope"]["always_validate_workflows"]
        }
        validators = {
            job["uses"]: name for name, job in workflow["jobs"].items() if "uses" in job
        }
        if not always_workflows <= validators.keys():
            raise AssertionError("Required policy validators are missing from the workflow")
        cls.code_job = validators[f"./.github/workflows/{policy['validation_workflows'][0]}"]
        cls.gate = workflow["jobs"]["gate"]
        step = next(step for step in cls.gate["steps"] if step.get("name") == "Require every validation workflow")
        lines = step["run"].splitlines()
        if lines[0] != "python3 - <<'PY'" or lines[-1] != "PY":
            raise AssertionError("Unexpected aggregate validator wrapper")
        cls.validator = "\n".join(lines[1:-1])
        declared = next(
            line for line in lines if line.startswith("always = ")
        )
        # The aggregate's own always-run set is what authorizes a docs-only skip;
        # it is not the policy's validator list, which cannot name built-in jobs.
        cls.documentation_required = set(ast.literal_eval(declared.split("=", 1)[1].strip()))
        # The renderer adds `workflow-contracts` to the always-run set only for a
        # single-entry tree whose policy always validates a validator; a consumer
        # without that job has nothing to require here.
        required_builtins = {"scope"}
        if (
            "workflow-contracts" in workflow["jobs"]
            and always_workflows
        ):
            required_builtins.add("workflow-contracts")
        if not required_builtins <= cls.documentation_required:
            raise AssertionError("Aggregate always-run set omits required checks")
        cls.policy_documentation_required = {
            validators[reference] for reference in always_workflows
        }
        if not cls.policy_documentation_required <= cls.documentation_required:
            raise AssertionError("Aggregate always-run set omits a policy-required validator")

    def results(self, docs_only=False):
        results = {
            name: {"result": "success" if not docs_only or name in self.documentation_required else "skipped"}
            for name in self.gate["needs"]
        }
        results["scope"]["outputs"] = {
            "run": "false" if docs_only else "true",
            "reason": "documentation-only" if docs_only else "code",
        }
        return results

    def evaluate(self, results):
        return subprocess.run(  # nosec B603 - fixed local interpreter with test-owned argv
            [sys.executable, "-c", self.validator],
            env={"RESULTS": json.dumps(results)},
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )

    def test_required_gate_runs_after_dependency_cancellation(self):
        self.assertEqual(self.gate["if"], "${{ always() }}")

    def test_successful_code_and_documentation_validation_pass(self):
        for docs_only in (False, True):
            with self.subTest(docs_only=docs_only):
                result = self.evaluate(self.results(docs_only))
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_cancelled_failed_or_skipped_code_validation_fails(self):
        for status in ("cancelled", "failure", "skipped"):
            with self.subTest(status=status):
                results = self.results()
                results[self.code_job]["result"] = status
                self.assertNotEqual(self.evaluate(results).returncode, 0)

    def test_cancelled_scope_fails_even_when_every_other_check_passed(self):
        results = self.results()
        results["scope"]["result"] = "cancelled"
        self.assertNotEqual(self.evaluate(results).returncode, 0)

    def test_cancelled_required_documentation_check_fails(self):
        for name in self.documentation_required:
            with self.subTest(name=name):
                results = self.results(True)
                results[name]["result"] = "cancelled"
                self.assertNotEqual(self.evaluate(results).returncode, 0)

    def test_missing_validation_job_fails(self):
        results = self.results()
        results.pop(self.code_job)
        self.assertNotEqual(self.evaluate(results).returncode, 0)


if __name__ == "__main__":
    unittest.main()
