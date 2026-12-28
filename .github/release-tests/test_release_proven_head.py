# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Contracts for the proof that lets a release skip a gate it has already passed."""

from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest import mock

import yaml

from scripts import release_proven_head as proven

DUE = (
    "(needs.prepare.outputs.build == 'true' || "
    "needs.prepare.outputs.status == 'version-required' || "
    "github.event_name == 'push')"
)

NOW = datetime(2026, 12, 15, 18, 0, tzinfo=timezone.utc)
TREE = "a" * 40
OTHER = "b" * 40
HEAD = "1" * 40
PROVEN_HEAD = "2" * 40
REPO = "victron-venus/venus-os-ci-toolkit"


def run(**overrides):
    value = {
        "id": 900,
        "head_sha": PROVEN_HEAD,
        "conclusion": "success",
        "event": "pull_request",
        "created_at": "2026-12-15T17:00:00Z",
        "head_repository": {"full_name": REPO},
    }
    value.update(overrides)
    return value


def commit(tree):
    return {"tree": {"sha": tree}}


def build_runs(condition, checks_result, proven):
    """Evaluate the rendered build condition for one checks/proven outcome."""
    expression = condition.removeprefix("${{").removesuffix("}}").strip()
    expression = expression.replace("!cancelled()", "True")
    expression = expression.replace("needs.prepare.outputs.build", "'true'")
    expression = expression.replace("needs.prepare.outputs.direct", "'false'")
    expression = expression.replace("needs.checks.result", repr(checks_result))
    expression = expression.replace("needs.proven.outputs.proven", repr(proven))
    expression = expression.replace("&&", " and ").replace("||", " or ")
    return bool(eval(expression, {"__builtins__": {}}, {}))  # nosec B307 - fixed rendered condition


class CandidateTests(unittest.TestCase):
    def test_a_successful_pull_request_run_at_a_matching_tree_is_a_candidate(self):
        self.assertEqual(proven.proving_head(run(), repo=REPO, now=NOW), PROVEN_HEAD)

    def test_a_red_run_never_proves_anything(self):
        self.assertIsNone(
            proven.proving_head(run(conclusion="failure"), repo=REPO, now=NOW)
        )

    def test_a_push_run_is_not_a_pull_request_gate(self):
        self.assertIsNone(proven.proving_head(run(event="push"), repo=REPO, now=NOW))

    def test_a_fork_run_cannot_prove_this_repository(self):
        self.assertIsNone(
            proven.proving_head(
                run(head_repository={"full_name": "someone/fork"}), repo=REPO, now=NOW
            )
        )

    def test_a_stale_success_expires(self):
        old = (NOW - timedelta(days=8)).isoformat().replace("+00:00", "Z")
        self.assertIsNone(proven.proving_head(run(created_at=old), repo=REPO, now=NOW))

    def test_an_unparseable_date_is_not_fresh(self):
        self.assertIsNone(
            proven.proving_head(run(created_at="yesterday"), repo=REPO, now=NOW)
        )


class FullScopeTests(unittest.TestCase):
    def test_the_full_gate_requires_both_the_contract_job_and_the_gate(self):
        document = {
            "jobs": [
                {"name": proven.FULL_SCOPE_JOB, "conclusion": "success"},
                {"name": proven.GATE_JOB, "conclusion": "success"},
            ]
        }
        self.assertTrue(proven.full_scope(document))

    def test_a_documentation_only_run_proves_nothing(self):
        # The scope job skips this job for documentation-only changes.
        document = {
            "jobs": [
                {"name": proven.FULL_SCOPE_JOB, "conclusion": "skipped"},
                {"name": proven.GATE_JOB, "conclusion": "success"},
            ]
        }
        self.assertFalse(proven.full_scope(document))

    def test_a_missing_job_inventory_proves_nothing(self):
        self.assertFalse(proven.full_scope({}))
        self.assertFalse(proven.full_scope({"jobs": "none"}))


class EvaluateTests(unittest.TestCase):
    def test_one_head_at_the_same_tree_proves_the_head(self):
        result = proven.evaluate(
            HEAD, TREE, [PROVEN_HEAD], {PROVEN_HEAD: TREE}, [(900, PROVEN_HEAD, "x")]
        )
        self.assertTrue(result["proven"])
        self.assertEqual(result["proof"]["run_id"], 900)

    def test_a_different_tree_is_not_a_proof(self):
        result = proven.evaluate(
            HEAD, TREE, [PROVEN_HEAD], {PROVEN_HEAD: OTHER}, [(900, PROVEN_HEAD, "x")]
        )
        self.assertFalse(result["proven"])
        self.assertEqual(result["reason"], "no-full-gate-at-this-tree")

    def test_a_matching_tree_without_a_full_gate_is_not_a_proof(self):
        result = proven.evaluate(HEAD, TREE, [PROVEN_HEAD], {PROVEN_HEAD: TREE}, [])
        self.assertFalse(result["proven"])
        self.assertEqual(result["reason"], "no-full-gate-at-this-tree")

    def test_two_heads_over_one_tree_refuse_rather_than_pick(self):
        result = proven.evaluate(
            HEAD,
            TREE,
            [PROVEN_HEAD, OTHER],
            {PROVEN_HEAD: TREE, OTHER: TREE},
            [(900, PROVEN_HEAD, "x"), (901, OTHER, "y")],
        )
        self.assertFalse(result["proven"])
        self.assertEqual(result["reason"], "ambiguous-proof")

    def test_a_missing_commit_lookup_does_not_authorise_a_release(self):
        result = proven.evaluate(HEAD, TREE, [PROVEN_HEAD], {}, [(900, PROVEN_HEAD, "x")])
        self.assertFalse(result["proven"])


class HeadTests(unittest.TestCase):
    def event(self, **overrides):
        value = {
            "ref": "refs/heads/main",
            "after": HEAD,
            "created": False,
            "deleted": False,
            "forced": False,
        }
        value.update(overrides)
        return value

    def test_an_ordinary_main_push_resolves_to_its_tree(self):
        with mock.patch.object(proven, "read_git", side_effect=[
            b"false", b"commit", b"tree " + TREE.encode() + b"\nparent x\n",
        ]):
            head, tree, reason = proven.resolve_head(REPO, "push", self.event(), HEAD, "main")
        self.assertEqual((head, tree, reason), (HEAD, TREE, None))

    def test_another_branch_is_not_the_release_branch(self):
        _, _, reason = proven.resolve_head(
            REPO, "push", self.event(ref="refs/heads/topic"), HEAD, "main"
        )
        self.assertEqual(reason, "not-main-push")

    def test_a_runner_at_another_revision_is_refused(self):
        _, _, reason = proven.resolve_head(REPO, "push", self.event(), OTHER, "main")
        self.assertEqual(reason, "mismatched-revision")

    def test_a_forced_push_is_not_an_ordinary_push(self):
        _, _, reason = proven.resolve_head(
            REPO, "push", self.event(forced=True), HEAD, "main"
        )
        self.assertEqual(reason, "non-ordinary-push")

    def test_a_shallow_checkout_cannot_prove_a_tree(self):
        with mock.patch.object(proven, "read_git", return_value=b"true"):
            _, _, reason = proven.resolve_head(REPO, "push", self.event(), HEAD, "main")
        self.assertEqual(reason, "incomplete-history")


class GatherTests(unittest.TestCase):
    def test_one_head_proves_its_tree_once(self):
        listing = {"workflow_runs": [run(id=900), run(id=901)]}
        documents = {
            "repos/%s/actions/workflows/quality-gate.yml/runs?status=success&per_page=100" % REPO: listing,
            "repos/%s/git/commits/%s" % (REPO, PROVEN_HEAD): commit(TREE),
            "repos/%s/actions/runs/900/jobs?per_page=100" % REPO: {
                "jobs": [
                    {"name": proven.FULL_SCOPE_JOB, "conclusion": "success"},
                    {"name": proven.GATE_JOB, "conclusion": "success"},
                ]
            },
        }
        with mock.patch.object(proven, "gh_json", side_effect=lambda path: documents[path]):
            heads, trees, scope = proven.gather(REPO, TREE, NOW)
        self.assertEqual(heads, [PROVEN_HEAD])
        self.assertEqual(trees, {PROVEN_HEAD: TREE})
        self.assertEqual(scope, [(900, PROVEN_HEAD, "2026-12-15T17:00:00Z")])

    def test_a_failed_api_read_never_claims_a_proof(self):
        with mock.patch.object(proven, "gh_json", side_effect=ValueError("boom")):
            result = proven.prove(REPO, HEAD, TREE, NOW)
        self.assertFalse(result["proven"])
        self.assertEqual(result["reason"], "api-unavailable")


class RenderTests(unittest.TestCase):
    """The renderer and the contracts must agree on one shape, not two."""

    def workflow(self):
        gate_script = (
            "import json, os\n"
            "results = json.loads(os.environ['RESULTS'])\n"
            "expected = dict.fromkeys(('prepare', 'checks', 'build'), 'success')\n"
            "if results.get('prepare', {}).get('outputs', {}).get('status') == 'version-required':\n"
            "    expected['build'] = 'skipped'\n"
            "if set(results) != set(expected):\n"
            "    raise SystemExit('Release job inventory differs')\n"
            "failed = {}\n"
            "for name, result in expected.items():\n"
            "    actual = results.get(name, {}).get('result')\n"
            "    if actual != result:\n"
            "        failed[name] = actual\n"
            "if failed:\n"
            "    raise SystemExit(f'Release blocked: {failed}')\n"
        )
        return {
            "jobs": {
                "prepare": {"needs": "scope", "steps": [{"id": "metadata"}]},
                "checks": {
                    "needs": "prepare",
                    "uses": "./.github/workflows/quality-gate.yml",
                    "if": (
                        "${{ !cancelled() && ((needs.prepare.result == 'success' && "
                        "(needs.prepare.outputs.build == 'true' || "
                        "needs.prepare.outputs.status == 'version-required' || "
                        "github.event_name == 'push')) || "
                        "(needs.prepare.result == 'failure' && github.ref == 'refs/heads/main')) }}"
                    ),
                },
                "gate": {"needs": ["prepare", "checks", "build"], "steps": [{"run": gate_script}]},
            }
        }

    def applied(self):
        return proven.apply(
            self.workflow(),
            runners=["ubuntu-24.04"],
            upload="actions/upload-artifact@v7",
            checkout="actions/checkout@v7",
            token="${{ github.token }}",  # nosec B106 - a GitHub expression, not a credential
            due=DUE,
        )

    def test_the_proof_sits_between_preparation_and_the_gate(self):
        jobs = self.applied()["jobs"]
        self.assertEqual(list(jobs), ["prepare", "proven", "checks", "gate"])

    def test_the_gate_runs_only_when_no_proof_exists(self):
        checks = self.applied()["jobs"]["checks"]
        self.assertEqual(checks["needs"], ["prepare", "proven"])
        self.assertIn("needs.proven.outputs.proven != 'true'", checks["if"])
        # The trusted red-preparation branch still runs the gate unconditionally.
        self.assertIn("needs.prepare.result == 'failure'", checks["if"])

    def test_a_skipped_gate_is_accepted_only_by_a_recorded_proof(self):
        job = self.applied()["jobs"]["gate"]
        self.assertIn("proven", job["needs"])
        self.assertIn(proven.PROOF_BLOCK, job["steps"][0]["run"])
        self.assertIn("(('prepare', 'checks', 'build', 'proven')", job["steps"][0]["run"])

    def test_a_signing_build_runs_when_the_proof_stands_the_gate_down(self):
        """A build that needs the validators still runs when they are proven skipped."""
        workflow = self.workflow()
        workflow["jobs"]["build"] = {
            "needs": ["prepare", "checks"],
            "if": "${{ needs.prepare.outputs.build == 'true' }}",
            "uses": "./.github/workflows/release-build.yml",
        }
        applied = proven.apply(
            workflow,
            runners=["ubuntu-24.04"],
            upload="actions/upload-artifact@v7",
            checkout="actions/checkout@v7",
            token="${{ github.token }}",  # nosec B106 - a GitHub expression, not a credential
            due=DUE,
        )
        build = applied["jobs"]["build"]
        self.assertEqual(build["needs"], ["prepare", "checks", "proven"])
        self.assertEqual(build["if"], proven.BUILD_CONDITION)
        self.assertTrue(build_runs(build["if"], "skipped", "true"))
        self.assertTrue(build_runs(build["if"], "success", "false"))
        for starved in proven.STARVED_CHECKS:
            self.assertTrue(build_runs(build["if"], starved, "false"))
        self.assertFalse(build_runs(build["if"], "failure", "true"))
        self.assertFalse(build_runs(build["if"], "failure", "false"))
        self.assertFalse(build_runs(build["if"], "skipped", "false"))
        proven.validate_workflow(yaml.safe_load(yaml.safe_dump(applied)))

    def test_the_contract_accepts_the_rendered_shape(self):
        proven.validate_workflow(yaml.safe_load(yaml.safe_dump(self.applied())))

    def test_the_contract_rejects_a_gate_that_stops_reading_the_proof(self):
        processed = self.applied()
        processed["jobs"]["gate"]["steps"][0]["run"] = "print('skipped')"
        with self.assertRaises(ValueError):
            proven.validate_workflow(processed)

    def test_the_contract_rejects_a_proof_that_widens_its_permissions(self):
        processed = self.applied()
        processed["jobs"]["proven"]["continue-on-error"] = True
        with self.assertRaises(ValueError):
            proven.validate_workflow(processed)

    def test_the_contract_ignores_a_pipeline_without_a_proof(self):
        proven.validate_workflow({"jobs": {"checks": {}}})

    def test_a_pipeline_without_the_shared_gate_is_refused(self):
        workflow = self.workflow()
        workflow["jobs"]["checks"]["uses"] = "./.github/workflows/other.yml"
        with self.assertRaises(ValueError):
            proven.apply(
                workflow,
                runners=["ubuntu-24.04"],
                upload="u",
                checkout="c",
                token="${{ github.token }}",  # nosec B106 - a GitHub expression, not a credential
                due=DUE,
            )


def shipped_pipeline() -> dict:
    """The release pipeline in this checkout, when it carries the shared proof.

    Consumers receive this suite next to their own rendered pipeline, and a
    pipeline that never opted into the proof job has nothing to assert here.
    """
    from pathlib import Path

    workflow = yaml.safe_load(
        Path(".github/workflows/release-pipeline.yml").read_text()
    )
    if "proven" not in (workflow.get("jobs") or {}):
        raise unittest.SkipTest("this pipeline carries no shared proof job")
    return workflow


class ShippedWorkflowTests(unittest.TestCase):
    def test_the_shipped_pipeline_carries_the_reviewed_proof(self):
        proven.validate_workflow(shipped_pipeline())

    def test_the_gate_script_is_valid_python_and_accepts_a_recorded_proof(self):
        workflow = shipped_pipeline()
        script = proven.gate_script(workflow["jobs"]["gate"])
        body = script.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        compile(body, "release-gate", "exec")
        needs = {
            "prepare": {"result": "success", "outputs": {"status": "planned", "build": "true"}},
            "proven": {"result": "success", "outputs": {"proven": "true", "reason": "proven"}},
            "checks": {"result": "skipped"},
            "build": {"result": "success"},
            "fuzz": {"result": "skipped"},
        }
        gate = compile(body, "release-gate", "exec")
        with mock.patch.dict(
            "os.environ", {"RESULTS": json.dumps(needs), "FUZZ_REQUIRED": "false"}
        ):
            exec(gate, {})  # nosec B102 - the reviewed gate text  # noqa: S102

    def test_a_skipped_gate_without_a_proof_blocks_the_release(self):
        workflow = shipped_pipeline()
        script = proven.gate_script(workflow["jobs"]["gate"])
        body = script.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        needs = {
            "prepare": {"result": "success", "outputs": {"status": "planned", "build": "true"}},
            "proven": {"result": "success", "outputs": {"proven": "false", "reason": "no-full-gate-at-this-tree"}},
            "checks": {"result": "skipped"},
            "build": {"result": "success"},
            "fuzz": {"result": "skipped"},
        }
        gate = compile(body, "release-gate", "exec")
        with mock.patch.dict(
            "os.environ", {"RESULTS": json.dumps(needs), "FUZZ_REQUIRED": "false"}
        ):
            with self.assertRaises(SystemExit):
                exec(gate, {})  # nosec B102 - the reviewed gate text  # noqa: S102

    def test_the_gate_still_refuses_when_the_proof_never_ran(self):
        workflow = shipped_pipeline()
        body = proven.gate_script(workflow["jobs"]["gate"]).split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        needs = {
            "prepare": {"result": "success", "outputs": {"status": "planned", "build": "true"}},
            "proven": {"result": "cancelled", "outputs": {}},
            "checks": {"result": "skipped"},
            "build": {"result": "success"},
            "fuzz": {"result": "skipped"},
        }
        gate = compile(body, "release-gate", "exec")
        with mock.patch.dict(
            "os.environ", {"RESULTS": json.dumps(needs), "FUZZ_REQUIRED": "false"}
        ):
            with self.assertRaises(SystemExit):
                exec(gate, {})  # nosec B102 - the reviewed gate text  # noqa: S102


    def test_the_evidence_file_must_be_a_plain_name(self):
        with mock.patch.dict("os.environ", {"RUNNER_TEMP": "/tmp"}):  # nosec B108 - the runner temporary directory
            self.assertEqual(str(proven.evidence_path("proven-head.json")),
                             "/tmp/proven-head.json")  # nosec B108 - asserted path, never opened
            self.assertIsNone(proven.evidence_path(""))
            for name in ("../escape.json", "/etc/passwd", "a/b.json", ".hidden"):
                with self.subTest(name=name), self.assertRaises(SystemExit):
                    proven.evidence_path(name)

if __name__ == "__main__":
    unittest.main()
