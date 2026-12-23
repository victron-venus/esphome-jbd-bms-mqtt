#!/usr/bin/env python3
# Vendored release toolkit; change the toolkit source, then render again.
# ruff: noqa
# mypy: ignore-errors
# pylint: skip-file
# fmt: off
"""Check the CI entry point and CodeQL compatibility before expensive validation."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

# This module is also loaded by file from a test harness, where a sibling import
# has no reason to resolve; the directory is on the path when it runs as a
# script, so add it here rather than let the two modes diverge.
sys.path.insert(0, str(Path(__file__).resolve().parent))


COMMIT_SHA_PATTERN = r"[0-9a-f]{40}"
QUALITY_GATE = "quality-gate.yml"
RELEASE_PIPELINE = "release-pipeline.yml"
NATIVE_LEGS = "python-action-tests.yml"
# Only a successful classifier that explicitly named the change as outside its
# surface may stand a native leg down; anything else runs it.
STAND_DOWN = (
    "${{ !cancelled() && (needs.platform-scope.result != 'success' "
    "|| needs.platform-scope.outputs.platform != 'false') }}"
)
LOCAL_WORKFLOW_PREFIX = "./.github/workflows/"
WORKFLOWS_DIRECTORY = ".github/workflows"
SONAR_PROPERTIES = ".sonarcloud.properties"
SONAR_ORGANIZATION = "sonar.organization"
SONAR_MULTICRITERIA = "sonar.issue.ignore.multicriteria"
# Rule repositories accepted in a tracked SonarCloud settings file. A misspelled
# repository such as "shelldre" would otherwise silence the entry without any
# error from SonarCloud, which only answers "Rule not found" through its API.
SONAR_RULE_REPOSITORIES = frozenset(
    {
        "Web",
        "cfamily",
        "csharpsquid",
        "docker",
        "githubactions",
        "go",
        "java",
        "javascript",
        "kotlin",
        "php",
        "python",
        "pythonsecurity",
        "rust",
        "shell",
        "swift",
        "terraform",
        "typescript",
    }
)


class UniqueKeyLoader(yaml.BaseLoader):
    """Keep YAML scalars as strings and reject ambiguous mappings."""

    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in mapping:
                raise ValueError(
                    f"Duplicate or non-string YAML key at {key_node.start_mark}"
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def workflow_nodes(node):
    """Yield every node of one composed workflow document."""
    yield node
    if isinstance(node, yaml.SequenceNode):
        for child in node.value:
            yield from workflow_nodes(child)
    elif isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            yield from workflow_nodes(key)
            yield from workflow_nodes(value)


def workflow_scalars(node):
    """Yield every scalar node of one composed workflow document."""
    for candidate in workflow_nodes(node):
        if isinstance(candidate, yaml.ScalarNode):
            yield candidate


def _node_layout_violations(document):
    """Return the line-local layout problems of one composed document."""
    found = set()
    for node in workflow_nodes(document):
        if not isinstance(node, yaml.ScalarNode):
            if node.flow_style and node.start_mark.line != node.end_mark.line:
                found.add(
                    (
                        node.start_mark.line + 1,
                        "flow collection continues on a continuation line",
                    )
                )
            continue
        if node.style in ("|", ">") or node.start_mark.line == node.end_mark.line:
            continue
        shape = (
            "quoted value continues on a continuation line"
            if node.style
            else "plain value continues on a continuation line"
        )
        found.add((node.start_mark.line + 1, shape))
    return found


def _line_layout_violations(lines):
    """Return the key/value layout problems of one workflow source."""
    found = set()
    for index, line in enumerate(lines):
        match = re.match(r"^( *)([A-Za-z0-9_.-]+):\s*(#.*)?$", line)
        if match is None:
            continue
        indent = len(match.group(1))
        following = next(
            ((number, item) for number, item in enumerate(lines[index + 1:], start=index + 2)
             if item.strip()),
            (0, ""),
        )
        if following[1].startswith(" " * indent + "- "):
            found.add((index + 1, "sequence item shares its key's column"))
        if re.match(r"^\s*[\[{]", following[1]):
            found.add((following[0], "flow collection starts on the line after its key"))
    for number, line in enumerate(lines, start=1):
        if re.match(r"^\s*-\s+[&*]\S+\s*$", line):
            found.add((number, "sequence item holds only an anchor or alias"))
    return found


def layout_violations(source):
    """List the workflow shapes that a strict config reader refuses.

    GitHub accepts every one of them, so actionlint and a YAML loader stay
    silent while the configuration check fails and keeps failing on every pull
    request of the repository.
    """
    found = set()
    for document in yaml.compose_all(source, Loader=yaml.BaseLoader):
        found.update(_node_layout_violations(document))
    found.update(_line_layout_violations(source.splitlines()))
    return sorted(found)


def validate_layout(directory: Path) -> None:
    """Refuse the shapes that keep a strict configuration check failing."""
    problems = [
        f"{path.name}:{line}: {shape}"
        for path in sorted((directory / WORKFLOWS_DIRECTORY).glob("*.y*ml"))
        for line, shape in layout_violations(path.read_text())
    ]
    if problems:
        raise ValueError("Strict config reader rejects " + "; ".join(problems))


def codeql_pins(job):
    """Read just the analyzer action references from one job."""
    return {
        step["uses"].rsplit("@", 1)[-1]
        for step in job.get("steps", [])
        if re.match(
            r"github/codeql-action/(init|autobuild|analyze|upload-sarif)@",
            step.get("uses", ""),
        )
    }


def validate_codeql(workflows):
    """All CodeQL components in the repository share one immutable release."""
    repository_pins = set()
    for filename, workflow in workflows.items():
        for name, job in workflow.get("jobs", {}).items():
            pins = codeql_pins(job)
            if len(pins) > 1 or any(
                not re.fullmatch(COMMIT_SHA_PATTERN, pin) for pin in pins
            ):
                raise ValueError(
                    f"{filename}/{name}: CodeQL actions must share one full commit SHA"
                )
            repository_pins.update(pins)
    if len(repository_pins) > 1:
        raise ValueError(
            "CodeQL actions across workflows must share one full commit SHA"
        )


def yaml_member(node, name):
    """Locate one parsed YAML value without constructing Python objects."""
    if isinstance(node, yaml.MappingNode):
        return next((value for key, value in node.value if key.value == name), None)
    return None


def yaml_step_references(source):
    """Yield action reference nodes while retaining their source locations."""
    root = yaml.compose(source, Loader=yaml.BaseLoader)
    jobs = yaml_member(root, "jobs")
    if not isinstance(jobs, yaml.MappingNode):
        return
    for _, job in jobs.value:
        steps = yaml_member(job, "steps")
        if not isinstance(steps, yaml.SequenceNode):
            continue
        for step in steps.value:
            yield yaml_member(step, "uses")


def codeql_release_comment(filename, reference, lines):
    """Read the ASCII release comment adjacent to an immutable CodeQL reference."""
    mark = reference.end_mark
    tail = lines[mark.line][mark.column:] if mark.line < len(lines) else ""
    comment = re.match(r"[ \t]*#[ \t]*(v\d+\.\d+\.\d+)(?:[ \t]|$)", tail, flags=re.ASCII)
    if comment is None:
        raise ValueError(
            f"{filename}:{reference.start_mark.line + 1}: "
            "CodeQL SHA needs an inline full release comment for Renovate"
        )
    return comment[1]


def validate_codeql_update_metadata(sources):
    """Keep every CodeQL SHA discoverable by Renovate, including SARIF uploads."""
    versions = set()
    for filename, source in sources.items():
        lines = source.splitlines()
        for reference in yaml_step_references(source):
            if not isinstance(reference, yaml.ScalarNode) or not re.fullmatch(
                r"github/codeql-action/(init|autobuild|analyze|upload-sarif)@"
                + COMMIT_SHA_PATTERN, reference.value
            ):
                continue
            versions.add(codeql_release_comment(filename, reference, lines))
    if len(versions) > 1:
        raise ValueError("CodeQL version comments must name the same release")


def validate_action_reference(filename, reference, pins):
    """Check one external action against immutable and canonical pins."""
    if not reference or reference.startswith("./"):
        return
    action, _, revision = reference.partition("@")
    if reference.startswith("docker://"):
        if not re.fullmatch(
            r"docker://[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[0-9a-f]{64}", reference
        ):
            raise ValueError(f"{filename}: Docker actions must use an immutable SHA-256 digest")
    elif not re.fullmatch(COMMIT_SHA_PATTERN, revision):
        raise ValueError(f"{filename}: {action} must use a full commit SHA")
    if pins is not None and (action not in pins or revision != pins[action]):
        raise ValueError(f"{filename}: {action} differs from generator pins")


def validate_workflow_pins(filename, workflow, pins):
    """Require immutable actions and compare canonical generator pins when present."""
    for job in workflow.get("jobs", {}).values():
        references = [job.get("uses", "")] + [
            step.get("uses", "") for step in job.get("steps", [])
        ]
        for reference in references:
            validate_action_reference(filename, reference, pins)


def configured_workflow_pins(directory):
    """Allow only canonical toolkit workflows explicitly enabled by the policy."""
    policy_path = directory / ".release-policy.json"
    policy = json.loads(policy_path.read_text()) if policy_path.exists() else {}
    pins = {}
    for section, workflow in (("coverage", "coverage-upload.yml"), ("fuzzing", "fuzz.yml")):
        configuration = policy.get(section)
        if configuration is not None:
            if not isinstance(configuration, dict):
                raise ValueError("Toolkit workflow configuration must be a mapping")
            reference = configuration.get("toolkit_ref")
            if not isinstance(reference, str) or not re.fullmatch(COMMIT_SHA_PATTERN, reference):
                raise ValueError("Toolkit workflow pins must be full commit SHAs")
            pins[f"victron-venus/venus-os-ci-toolkit/.github/workflows/{workflow}"] = reference
    return pins


def generator_pins(directory):
    """Load canonical action pins and explicitly configured toolkit workflows."""
    manifest = directory / ".github/action-pins.json"
    # Consumers vendor the generated scripts, not the generator or its manifest.
    # The canonical toolkit must retain the manifest consumed by its generator.
    if not manifest.exists() and (directory / "scripts/install_release.py").exists():
        raise ValueError("Missing generator action-pin manifest")
    pins = (
        None
        if not manifest.exists()
        else {
            pin["packageName"]: pin["digest"]
            for pin in json.loads(manifest.read_text())
        }
    )
    if pins is not None and any(
        not re.fullmatch(COMMIT_SHA_PATTERN, pin) for pin in pins.values()
    ):
        raise ValueError("Generator pins must be full commit SHAs")
    if pins is not None:
        pins.update(configured_workflow_pins(directory))
    return pins


def validate_generator_pins(directory, workflows):
    """Validate generated consumers and the toolkit's canonical pin manifest."""
    pins = generator_pins(directory)
    for filename, workflow in workflows.items():
        if filename not in {QUALITY_GATE, RELEASE_PIPELINE, "release-quality-gate.yml"}:
            validate_workflow_pins(filename, workflow, None)
            continue
        source = (directory / WORKFLOWS_DIRECTORY / filename).read_text()
        if not source.startswith(
            "# Generated by venus-os-ci-toolkit/scripts/install_release.py;"
        ):
            raise ValueError(f"{filename}: missing generator marker")
        validate_workflow_pins(filename, workflow, pins)
    validate_fuzz_pins(directory, workflows)


def validate_fuzz_pins(directory, workflows):
    """Consumers must update their wrapper, runtime and policy atomically."""
    configured = configured_workflow_pins(directory)
    action = "victron-venus/venus-os-ci-toolkit/.github/workflows/fuzz.yml"
    if action not in configured:
        return
    reference = configured[action]
    job = workflows.get(RELEASE_PIPELINE, {}).get("jobs", {}).get("fuzz", {})
    if job.get("uses") != action + "@" + reference or job.get("with", {}).get("toolkit-ref") != reference:
        raise ValueError("Fuzz workflow, runtime and policy toolkit_ref must match")


def _callable_workflow(
    workflows, visited, filename, chain=(), *, caller=None, gate_triggers=False
):
    """Traverse one validator and everything it reaches through a local `uses:`.

    `caller` names the workflow whose job reaches this file through `uses:`, and
    GitHub refuses such a reference unless the target declares an
    `on.workflow_call` trigger, so that trigger is required whenever a caller
    exists. A policy that does not declare `single_entry_ci` keeps its own CI
    graph: it lists validators for the render to know about, and those files
    start on the triggers they run on. They are entry points, so only what they
    call is judged by the reusable-workflow rule.
    """
    if filename in chain:
        raise ValueError(f"Recursive validation: {chain} -> {filename}")
    if filename in visited:
        return
    if filename not in workflows:
        raise ValueError(
            f"{filename}: named in validation_workflows but .github/workflows/{filename} "
            "does not exist, so nothing is validated under that name"
        )
    workflow = workflows[filename]
    triggers = workflow.get("on")
    if not isinstance(triggers, dict):
        triggers = {}
    declared = ", ".join(sorted(triggers)) or "none"
    if caller is not None and "workflow_call" not in triggers:
        raise ValueError(
            f"{filename}: {caller} calls it through `uses:`, and GitHub runs a called "
            "workflow only when it declares an `on.workflow_call` trigger; this file "
            f"declares {declared}"
        )
    if gate_triggers and set(triggers) - {"workflow_call", "workflow_dispatch"}:
        # The gate closes on the conclusions of the jobs it needs, and a step of
        # the gate cannot be required of the merge on its own. A validator that
        # is not a job of the gate is therefore a red nobody blocks on, which is
        # why one entry point earns one trigger set.
        raise ValueError(
            f"{filename}: validation must start through Quality gate: this policy "
            "declares single_entry_ci, whose only required check is "
            f"{QUALITY_GATE}, so the validators it calls may declare only "
            f"workflow_call and workflow_dispatch; this file declares {declared}"
        )
    visited.add(filename)
    for name, job in workflow.get("jobs", {}).items():
        reference = job.get("uses", "")
        if reference.startswith(LOCAL_WORKFLOW_PREFIX):
            _callable_workflow(
                workflows,
                visited,
                reference.rsplit("/", 1)[-1],
                (*chain, filename),
                caller=filename,
                gate_triggers=gate_triggers,
            )
        elif "runs-on" in job and "timeout-minutes" not in job:
            raise ValueError(f"{filename}/{name}: an explicit timeout is required")


def validate_graph(workflows, validators, *, caller=None, gate_triggers=False):
    """Walk configured validators and return every workflow reachable from them.

    With `caller` the validators are callees of that workflow and must be
    reusable workflows. Without it they are the entry points a repository that
    keeps its own CI graph starts itself.
    """
    visited = set()

    for filename in validators:
        _callable_workflow(
            workflows, visited, filename, caller=caller, gate_triggers=gate_triggers
        )
    return visited


def validate_coverage_producer(producer, report, ref):
    """Keep a producer's exported artifact and shared pin aligned with policy."""
    name = "coverage-" + report["name"]
    if "uses" in producer:
        inputs = producer.get("with", {})
        # The shared runner ladder publishes the suite's artifact itself, so a
        # producer that moved onto the ladder still exports the same name the
        # upload caller downloads. Anything else would break the chain silently.
        if re.fullmatch(
            r"victron-venus/venus-os-ci-toolkit/\.github/workflows/"
            r"runner-ladder\.yml@" + COMMIT_SHA_PATTERN,
            producer["uses"],
        ):
            if inputs.get("artifact-name") != name:
                raise ValueError("Coverage producer pin or artifact differs from policy")
            if inputs.get("artifact-path") != report["path"]:
                raise ValueError("Coverage producer export differs from policy")
            return
        workflow = {"cobertura": "python-ci.yml", "go": "go-ci.yml"}.get(report["format"])
        expected = f"victron-venus/venus-os-ci-toolkit/.github/workflows/{workflow}@{ref}"
        if (
            workflow is None
            or producer["uses"] != expected
            or inputs.get("coverage-artifact-name") != name
        ):
            raise ValueError("Coverage producer pin or artifact differs from policy")
        return
    step_id = "export_coverage_" + report["name"].replace("-", "_")
    exports = [step for step in producer.get("steps", []) if step.get("id") == step_id]
    if (
        len(exports) != 1
        or not re.fullmatch(
            r"actions/upload-artifact@" + COMMIT_SHA_PATTERN,
            exports[0].get("uses", ""),
        )
        or exports[0].get("with", {}).get("name") != name + "-${{ github.run_attempt }}"
        or exports[0].get("with", {}).get("path") != report["path"]
    ):
        raise ValueError("Coverage producer export differs from policy")


def validate_coverage_callers(policy, workflows, gate):
    """Validate the opt-in upload graph and return its expected remote reference."""
    coverage = policy.get("coverage")
    if not coverage:
        return set()
    ref = coverage["toolkit_ref"]
    if not isinstance(ref, str) or not re.fullmatch(COMMIT_SHA_PATTERN, ref):
        raise ValueError("Coverage toolkit_ref must be a full commit SHA")
    reference = (
        "victron-venus/venus-os-ci-toolkit/.github/workflows/coverage-upload.yml@" + ref
    )
    for report in coverage["reports"]:
        name = "coverage-" + report["name"]
        upload = gate.get(name, {})
        producer_index = policy["validation_workflows"].index(report["workflow"])
        if (
            upload.get("uses") != reference
            or upload.get("needs") != ["scope", f"check-{producer_index}"]
            or upload.get("permissions")
            != {"contents": "read", "actions": "read", "id-token": "write"}
            or upload.get("with")
            != {
                "artifact-name": name,
                "report-file": report["path"].rsplit("/", 1)[-1],
                "format": report["format"],
                "flags": report["name"],
                "required": str(report["required"]).lower(),
            }
        ):
            raise ValueError(
                "Coverage upload caller differs from its policy or producer dependency"
            )
        producer = workflows[report["workflow"]]["jobs"][report["job"]]
        validate_coverage_producer(producer, report, ref)
    return {reference}


def validate_release_baseline(jobs, baseline):
    """Retain every default check with its own condition, on every channel.

    A release profile adds validators; it never stands a default check down.
    """
    for job_name, original in baseline.items():
        if job_name in {"scope", "gate"}:
            continue
        if jobs[job_name] != original:
            raise ValueError(
                "Release validation must retain the complete default checks"
            )


def validate_beta_callers(jobs, beta):
    """Require the policy-selected beta workflows and their dependencies."""
    for index, filename in enumerate(beta):
        job = jobs[f"beta-check-{index}"]
        if (
            job.get("uses") != LOCAL_WORKFLOW_PREFIX + filename
            or job.get("needs") != ["scope", "workflow-contracts"]
            or job.get("if")
            != "${{ inputs.channel == 'beta' && needs.scope.outputs.run == 'true' }}"
        ):
            raise ValueError("Beta validation caller differs from channel policy")


def validate_release_scope(scope):
    """Require explicit channel selection and full validation in the release scope."""
    selector = [
        step
        for step in scope.get("steps", [])
        if step.get("name") == "Validate release channel"
    ]
    if (
        scope.get("name") != "Validation profile (${{ inputs.channel }})"
        or "if" in scope
        or len(selector) != 1
        or selector[0].get("run")
        != 'python3 scripts/release_validation.py select --channel "$RELEASE_CHANNEL"'
        or selector[0].get("env") != {"RELEASE_CHANNEL": "${{ inputs.channel }}"}
        or not any(
            step.get("env", {}).get("FORCE_FULL") == "true"
            for step in scope.get("steps", [])
        )
    ):
        raise ValueError(
            "Release validation must prove its channel and force real checks"
        )


def validate_release_gate(gate, workflow=None):
    """Require the shared fail-closed gate with all dependency results."""
    commands = [step for step in gate.get("steps", []) if "run" in step]
    execution_overrides = {"shell", "working-directory"}
    for scope in (workflow or {}, gate):
        if execution_overrides.intersection(scope.get("defaults", {}).get("run", {})):
            raise ValueError("Release validation gate cannot override its shell or working-directory")
    if any(execution_overrides.intersection(step) for step in commands):
        raise ValueError("Release validation gate cannot override its shell or working-directory")
    if (
        gate.get("name") != "CI gate"
        or gate.get("if") != "${{ always() }}"
        or gate.get("continue-on-error", "false") != "false"
        or len(commands) != 1
        or commands[0].get("continue-on-error", "false") != "false"
        or "if" in commands[0]
        or commands[0].get("run")
        != 'python3 scripts/release_validation.py gate --channel "$RELEASE_CHANNEL"'
        or commands[0].get("env")
        != {
            "RESULTS": "${{ toJSON(needs) }}",
            "RELEASE_CHANNEL": "${{ inputs.channel }}",
            # The run's own jobs are the only record of whether a validator was ever
            # placed on a runner, and the step reads them with the run's token.
            # A workflow expression, not a credential: the token the run already has.
            "GH_TOKEN": "${{ github.token }}",  # nosec B105
        }
    ):
        raise ValueError("Release validation must use the fail-closed profile gate")


def validate_release_channels(policy, workflows):
    """A channel-specific release gate cannot alter or bypass the required PR gate."""
    name = "release-quality-gate.yml"
    if "channel_validation_workflows" not in policy:
        if name in workflows:
            raise ValueError("Release validation workflow has no channel policy")
        return
    if __package__:
        from .release_validation import channel_workflows, expected_results
    else:
        from release_validation import channel_workflows, expected_results

    beta = channel_workflows(policy)
    validate_graph(workflows, beta, caller=name, gate_triggers=True)
    wrapper = workflows.get(name, {})
    if wrapper.get("on") != {
        "workflow_call": {
            "inputs": {
                "channel": {"type": "string", "required": "true"},
            },
            # One output: the legs no runner was placed on, so the release that
            # publishes can name them in its own record.
            "outputs": {
                "unevaluated": {
                    "description": "The validation legs no runner was placed on",
                    "value": "${{ jobs.gate.outputs.unevaluated }}",
                }
            },
        }
    }:
        raise ValueError(
            "Release validation takes only its explicit channel input and states "
            "only the legs it did not evaluate")
    jobs = wrapper.get("jobs", {})
    expected = set(expected_results(policy, "beta"))
    if (
        set(jobs) != expected | {"gate"}
        or set(jobs["gate"].get("needs", [])) != expected
    ):
        raise ValueError(
            "Release validation gate inventory differs from channel policy"
        )
    validate_release_baseline(jobs, workflows[QUALITY_GATE]["jobs"])
    validate_beta_callers(jobs, beta)
    validate_release_scope(jobs["scope"])
    validate_release_gate(jobs["gate"], wrapper)
    caller = workflows.get(RELEASE_PIPELINE, {}).get("jobs", {}).get("checks", {})
    if (
        caller.get("uses") != LOCAL_WORKFLOW_PREFIX + name
        or caller.get("needs") != "prepare"
        or caller.get("with") not in (
            {"channel": "${{ needs.prepare.outputs.channel }}"},
            {
                "channel": "${{ needs.prepare.outputs.channel || "
                "(github.event_name == 'push' && 'beta' || "
                "github.event_name == 'schedule' && 'nightly' || inputs.channel) }}"
            },
        )
    ):
        raise ValueError("Release validation must consume the prepared channel")


def validate_automatic_push_admission(policy, workflows):
    """Keep this release-only exception explicit and reject regeneration drift."""
    selected = policy.get("change_scope", {}).get("automatic_release_test_paths")
    for name, workflow in workflows.items():
        markers = [
            job_name
            for job_name, job in workflow.get("jobs", {}).items()
            for step in job.get("steps", [])
            if step.get("name") == "Retain test-only push admission"
        ]
        if markers and (
            name != RELEASE_PIPELINE
            or selected is None
            or markers != ["prepare"]
        ):
            raise ValueError("Unconfigured automatic push admission")
    if selected is not None:
        if __package__:
            from .release_push_scope import validate_workflow  # pylint: disable=import-outside-toplevel
        else:
            from release_push_scope import validate_workflow  # pylint: disable=import-outside-toplevel
        validate_workflow(policy, workflows.get(RELEASE_PIPELINE, {}))


def sonar_multicriteria(text):
    """Split a SonarCloud settings file into list declarations and entries."""
    declarations = []
    entries = {}
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        value = value.strip()
        if key == SONAR_MULTICRITERIA:
            declarations.append((number, value))
        elif key.startswith(SONAR_MULTICRITERIA + "."):
            name, _, field = key[len(SONAR_MULTICRITERIA) + 1 :].rpartition(".")
            if name and field in {"ruleKey", "resourceKey"}:
                entries.setdefault(name, {})[field] = (value, number)
    return declarations, entries


def sonar_multicriteria_problems(text):
    """List the reasons the multicriteria block cannot do what it claims."""
    declarations, entries = sonar_multicriteria(text)
    problems = []
    if len(declarations) > 1:
        lines = ", ".join(str(number) for number, _ in declarations)
        problems.append(
            f"{SONAR_PROPERTIES}: the multicriteria list is declared {len(declarations)} "
            f"times (lines {lines}); a later declaration hides the earlier entries"
        )
    if declarations:
        declared = [name.strip() for name in declarations[-1][1].split(",")]
        declared = [name for name in declared if name]
        repeated = sorted({name for name in declared if declared.count(name) > 1})
        if repeated:
            problems.append(
                f"{SONAR_PROPERTIES}: the multicriteria list names {', '.join(repeated)} "
                "more than once"
            )
        unlisted = sorted(set(entries) - set(declared))
        if unlisted:
            problems.append(
                f"{SONAR_PROPERTIES}: entries {', '.join(unlisted)} are written in the "
                f"file but missing from the {SONAR_MULTICRITERIA} list"
            )
        unnamed = sorted(set(declared) - set(entries))
        if unnamed:
            problems.append(
                f"{SONAR_PROPERTIES}: the {SONAR_MULTICRITERIA} list names "
                f"{', '.join(unnamed)} with no ruleKey and resourceKey"
            )
    elif entries:
        problems.append(
            f"{SONAR_PROPERTIES}: multicriteria entries exist but the "
            f"{SONAR_MULTICRITERIA} list is missing"
        )
    for name, fields in sorted(entries.items()):
        for field in ("ruleKey", "resourceKey"):
            if field not in fields:
                problems.append(f"{SONAR_PROPERTIES}: entry {name} has no {field}")
        if "ruleKey" not in fields:
            continue
        rule_key, number = fields["ruleKey"]
        repository, separator, rule = rule_key.partition(":")
        if not separator or not rule:
            problems.append(
                f"{SONAR_PROPERTIES}:{number}: {rule_key} is not a rule key of the form "
                "<repository>:<rule>"
            )
        elif repository not in SONAR_RULE_REPOSITORIES:
            problems.append(
                f"{SONAR_PROPERTIES}:{number}: unknown rule repository '{repository}' "
                f"in {rule_key}"
            )
    return problems


def validate_sonar_multicriteria(directory: Path) -> None:
    """Reject multicriteria entries that SonarCloud would silently ignore."""
    path = directory / SONAR_PROPERTIES
    if not path.exists():
        return
    problems = sonar_multicriteria_problems(path.read_text())
    if problems:
        raise ValueError("\n".join(problems))


def sonar_organization_problems(text, repository):
    """List the organisation declarations that cannot scan this repository."""
    owner = repository.partition("/")[0]
    problems = []
    for number, line in enumerate(text.splitlines(), start=1):
        key, separator, value = line.partition("=")
        if separator and key.strip() == SONAR_ORGANIZATION and value.strip() != owner:
            problems.append(
                f"{SONAR_PROPERTIES}:{number}: {SONAR_ORGANIZATION} is "
                f"'{value.strip()}' but the repository owner is '{owner}' "
                f"({repository})"
            )
    return problems


def validate_sonar_organization(directory: Path, repository: str) -> None:
    """Reject an organisation that would scan into another owner's projects.

    Automatic analysis takes the project from its own binding and ignores this
    line, so a wrong value reports nothing there; the scanner reads it, so a
    repository that moved between organisations would analyse into the old one.
    """
    path = directory / SONAR_PROPERTIES
    if not path.exists():
        return
    problems = sonar_organization_problems(path.read_text(), repository)
    if problems:
        raise ValueError("\n".join(problems))


def validate_platform_scope(workflows) -> None:
    """A native-runner leg stands down only for a verdict the classifier recorded."""
    workflow = workflows.get(NATIVE_LEGS)
    if workflow is None:
        return
    jobs = workflow.get("jobs", {})
    classifier = jobs.get("platform-scope")
    if not isinstance(classifier, dict) or classifier.get("uses") != (
        "./.github/workflows/change-scope.yml"
    ):
        raise ValueError("Native legs must classify with the shared change scope")
    declared = str(classifier.get("with", {}).get("platform-paths", "")).strip()
    if not declared.strip("[] \n\t"):
        raise ValueError("Native legs must declare the surface they observe")
    for name, job in jobs.items():
        if name == "platform-scope":
            continue
        systems = job.get("strategy", {}).get("matrix", {}).get("os", [])
        if not any(str(system).startswith(("macos", "windows")) for system in systems):
            continue
        if job.get("needs") != "platform-scope" or job.get("if") != STAND_DOWN:
            raise ValueError(
                f"{name}: a native platform leg must stand down only for a recorded verdict"
            )


def pull_request_types(workflow):
    """The pull_request activity types a workflow runs on, or None if it runs on all.

    A workflow that names only closing types runs *after* the pull request is over: it
    has no head to judge and no check that could be required of the merge, because the
    merge has already happened. That is a different trigger from `pull_request` and it
    is read from the document rather than assumed, so a workflow that adds `opened` or
    `synchronize` later is a pull-request validator again without anyone remembering.
    """
    triggers = workflow.get("on") or {}
    if not isinstance(triggers, dict):
        return None
    if "pull_request" not in triggers:
        return set()
    config = triggers["pull_request"] or {}
    if not isinstance(config, dict):
        # A bare `pull_request:` or a list of types runs on the default set, which
        # includes opened and synchronize.
        return None
    types = config.get("types")
    if not isinstance(types, list) or not types:
        return None
    return {str(value) for value in types}


CLOSING_TYPES = {"closed"}


def is_closing_only(workflow):
    """Whether a workflow's pull_request trigger is only the closing of a pull request."""
    types = pull_request_types(workflow)
    return bool(types) and types <= CLOSING_TYPES


def validate(directory: Path, *, actions_only=False) -> str:
    """Reject duplicate validation triggers, missing gate jobs, mixed CodeQL pins and
    SonarCloud settings that cannot apply, and return what was checked.

    Two CI models reach this reader. A policy that declares `single_entry_ci`
    hands its whole graph to the toolkit: Quality gate is the only required
    check, so every configured validator is a job of it and no other workflow may
    run on a pull request. A policy that does not declare it keeps its own graph
    and registers its own required checks, so its validators start on their own
    triggers and the gate containment rules would ask a question the repository
    never answered — those run only where the renderer wrote that gate.
    """
    policy = json.loads((directory / ".release-policy.json").read_text())
    sources = {
        path.name: path.read_text()
        for path in (directory / WORKFLOWS_DIRECTORY).glob("*.y*ml")
    }
    workflows = {
        # UniqueKeyLoader inherits BaseLoader: no Python object construction.
        name: yaml.load(source, Loader=UniqueKeyLoader)  # nosec B506
        for name, source in sources.items()
    }
    validate_codeql(workflows)
    validate_codeql_update_metadata(sources)
    validate_generator_pins(directory, workflows)
    validate_sonar_multicriteria(directory)
    validate_sonar_organization(directory, policy["repository"])
    single_entry = policy.get("single_entry_ci") is True
    if actions_only:
        return "Actions, CodeQL and SonarCloud contracts are consistent."
    validate_automatic_push_admission(policy, workflows)
    validate_platform_scope(workflows)
    # A pipeline that records a proof must record it the way the renderer wrote it.
    from release_proven_head import validate_workflow as validate_proven_head
    validate_proven_head(workflows.get(RELEASE_PIPELINE, {}))
    visited = validate_graph(
        workflows,
        policy["validation_workflows"],
        caller=QUALITY_GATE if single_entry else None,
        gate_triggers=single_entry,
    )
    if not single_entry:
        validate_release_channels(policy, workflows)
        return (
            "Actions, CodeQL and SonarCloud contracts are consistent. This policy does "
            "not declare single_entry_ci, so the repository starts its own validators "
            f"and the {QUALITY_GATE} containment rules, which only hold where the render "
            "writes it as the required check, are not applied."
        )
    for filename, workflow in workflows.items():
        if (
            "pull_request" in workflow.get("on", {})
            # A closing event is not a verdict on a head: the merge is behind it, so it
            # can be neither required nor a reason to refuse a promotion. Everything else
            # that runs on a pull request must be inside the required gate.
            and not is_closing_only(workflow)
            and filename not in visited
            and filename not in {QUALITY_GATE, "auto-approve.yml", "auto-merge.yml"}
        ):
            raise ValueError(
                f"{filename}: PR validator is outside the required gate: this policy "
                f"declares single_entry_ci, so {QUALITY_GATE} is the only required check "
                "and every workflow that runs on a pull request must be a job of it — "
                f"call it from the gate (a job with `uses: "
                f"{LOCAL_WORKFLOW_PREFIX}{filename}`, listed in validation_workflows), "
                "give it the triggers workflow_call and workflow_dispatch, or drop "
                "single_entry_ci from .release-policy.json so the repository keeps its "
                "own required checks"
            )
    gate = workflows[QUALITY_GATE]["jobs"]
    expected = {
        f"./.github/workflows/{filename}" for filename in policy["validation_workflows"]
    }
    expected.update(validate_coverage_callers(policy, workflows, gate))
    actual = {job.get("uses") for job in gate.values() if "uses" in job}
    if actual != expected or set(gate["gate"].get("needs", [])) != set(gate) - {"gate"}:
        raise ValueError(
            "CI gate must require every configured validator and contract job: "
            f"validation_workflows and coverage configure {sorted(expected)}, "
            f"{QUALITY_GATE} calls {sorted(actual)}, and its gate job needs "
            f"{sorted(gate['gate'].get('needs', []))}"
        )
    if "workflow-contracts" not in gate:
        raise ValueError(
            f"{QUALITY_GATE}: this policy declares single_entry_ci, so the gate must "
            "carry the workflow-contracts job that runs this reader; re-render the gate"
        )
    validate_release_channels(policy, workflows)
    return "CI entry point, timeouts and CodeQL pins are consistent."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--actions-only", action="store_true")
    parser.add_argument(
        "--workflow-layout",
        action="store_true",
        help="refuse the workflow shapes a strict configuration reader rejects",
    )
    arguments = parser.parse_args()
    if arguments.workflow_layout:
        validate_layout(Path.cwd())
        print("Workflow layout is accepted by strict configuration readers.")
    else:
        print(validate(Path.cwd(), actions_only=arguments.actions_only))
