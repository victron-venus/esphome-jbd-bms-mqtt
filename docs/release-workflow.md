# CI and release operations — victron-venus/esphome-jbd-bms-mqtt

The source of truth is `.release-policy.json`. `quality-gate.yml` runs the callable
validation workflows and produces the required **CI gate** status on every PR
and merge-queue commit. Superseded PR runs are cancelled. Without an explicit
`change_scope` policy, every change keeps full CI and normal release preparation.
Documentation-only skipping requires that explicit opt-in. When enabled, the
Change scope job checks the complete Git diff first; the gate accepts only proven
documentation skips. Missing, failed or unexpectedly skipped workflows fail the
gate. Unknown files, incomplete history, code, workflows and lockfile changes run
full validation.

The required ordinary **CI gate** uses `always()` so its existing result checks
still run after cancellation. [GitHub accepts skipped required checks](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks#handling-skipped-but-required-checks),
so using `!cancelled()` on this aggregate could allow an unfinished validator to
be hidden behind a skipped gate. Failed, cancelled, missing or unauthorized
skipped dependencies must produce a failing aggregate. A cancelled run whose
validators already all succeeded retains that valid result. Superseded runs can
therefore retain a short queued aggregate; do not trade this protection for
faster queue cleanup. Keep the separate release publication and signing guards
unchanged: cancellation must still stop those operations.

The optional `change_scope` policy provides exact `documentation_paths`, exact
`required_paths` for documentation used as a build input,
`always_validate_workflows` for independently required checks, and
`platform_paths` naming the exact files and directory prefixes a compiled or
browser leg observes. The scope job answers a third question from the same diff:
`platform` is `true` unless the complete change provably touches none of that
surface, so a consumer that declares nothing keeps every leg running and only the
consumer can narrow it. Documentation paths cannot exempt source, tests,
fixtures, build configuration or dependencies.
Documentation-only PRs may skip expensive validation after explicit opt-in.
Main-branch release pushes, manual dispatch and scheduled runs keep full
preparation and qualification. A newer automatic run supersedes unfinished
candidates, so it must remain eligible to replace them and run the required
security checks. Release-note files parsed by contracts remain required inputs.
The configured nightly policy is unchanged.

## Live release execution

Release steps pass the official `job.check_run_id` context as
`RELEASE_EXECUTION_CHECK_RUN_ID`. If aggregate run metadata is delayed, the
publisher first checks the exact attempt, then may match this identifier to the
unique attempt job's exact GitHub `check_run_url`. The job must still be executing
on the current runner with a current-attempt executing step. Display names and
matrix labels do not identify the job. The shared five-minute deadline and all
prerequisite gates remain required; terminal or conflicting metadata fails.
Older workflows and hosts without this context keep the strict aggregate-status
path. Adopt both the reviewed generated workflow and publisher together.
Ambiguous-create confirmation uses a fresh bounded job read, never a saved status.
Completed historical RCs still require successful terminal validation.

## Local checks

Use Python 3.11+ for the CLI and the project toolchains documented in `scripts/ci.sh`.
The scripts fail on missing dependencies and do not publish anything during checks.

```bash
python3 scripts/release.py check
python3 scripts/release.py status
```

Callable validation workflows:
- `.github/workflows/validate.yml`
- `.github/workflows/ci.yml`
- `.github/workflows/codeql.yml`
- `.github/workflows/trivy-fs.yml`
- `.github/workflows/dependency-review.yml`

## Nightly validation and deployment

This repository uses validation-only policy: PR/merge queue checks and staggered
nightly validation. It does not publish synthetic application beta/RC releases.
Infrastructure deployments remain manual and use the checks and explicit source
approval declared by their deployment workflow. Terraform validation uses backend-disabled
copies; a green syntax/validate job is not a reviewed plan or a deployment.

## Project limits and rollout requirements

- Validation-only policy: no synthetic beta/RC artifacts or tag-triggered stable releases.
- ESPHome compile matrix remains required; no flashing or hardware BLE/MQTT checks. External JBD components are commit-pinned.
- Dependency review remains a PR-only comparison; callable full-source validation workflows run for nightly and candidate checks.

For public repositories, merge and verify the workflows before enabling the
additive Terraform **CI gate** ruleset. Where release/deployment workflows use
environments, configure reviewers and default-branch-only policies. The governance
repositories contain `release-standards.tf` and opt-in examples for public
repositories only. Do not extend these requirements to private repositories by
buying a plan or to workflows that have not landed.

Existing review/security rules remain in force. Physical hardware, real
credentials/streams and production access are not implied by unit tests or builds.

The release engine/client are vendored from `victron-venus/venus-os-ci-toolkit`.
They are excluded from consumer-specific formatting/type policy. Application
release workflows run the mandatory Release tooling contracts job; validation-only
projects receive the local client, whose contracts run in the toolkit. Update the toolkit source, then run
`python3 scripts/install_release.py /path/to/consumer` from the toolkit checkout;
add `--check` to detect drift without writing files. The installer is not vendored
into consumer repositories.

References: [GitHub schedules](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule),
[protected environments](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments),
[artifact provenance](https://docs.github.com/en/rest/actions/artifacts).
