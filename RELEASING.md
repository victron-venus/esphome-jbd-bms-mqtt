<!-- Generated from venus-os-ci-toolkit/templates/release-strategy.md and .release-policy.json. -->
# Release strategy

This document defines the release policy for **victron-venus/esphome-jbd-bms-mqtt**. The
[release runbook](docs/release-workflow.md) contains commands, prerequisites and
recovery steps. The [machine-readable policy](.release-policy.json) declares the
actual validation workflows, version source and project-specific blockers. The
[canonical application runbook](https://github.com/victron-venus/venus-os-ci-toolkit/blob/main/docs/APPLICATION_RELEASES.md)
covers shared queue behavior and recovery after workflow changes.

**Release readiness:** channels are implemented; activation and every required gate must pass before publication.

## Development and versioning

Changes use short-lived branches and reviewed pull requests into
`main`. The default branch is the integration and release source;
there is no separate permanent beta, RC or release branch. Branch/tag pushes do
not publish stable releases. Every repository versions and releases independently.

When present, `release-version-state` is a persistent allocation ledger. Retain
it separately from development branches; never merge, rebase or reset it. See
[ledger retention and recovery](https://github.com/victron-venus/venus-os-ci-toolkit/blob/main/docs/VERSIONING.md#durable-allocation-and-retries).

The committed base version comes from `SOURCE_VERSION`. A release preparation PR
updates that version and any required native/package companion versions together.
Version numbers are explicit; a commit message does not automatically select one.

Use `python3 scripts/release.py prepare-version --pr` to synchronize the declared source fields. A saved release plan fixes the full candidate version before compilation. See [version plans](docs/VERSIONING.md) for adapters, counters, retries and provenance. Automatic nightlies keep all checks and builds but skip duplicate publication when retained evidence qualifies a beta/RC/stable with the same source, policy and base. Manual nightly requests still publish.

Use [Semantic Versioning](https://semver.org/): patch for compatible fixes, minor
for compatible functionality and major for incompatible changes. State changes to
configuration, APIs, protocols and stored data in the release notes. For `0.x`,
document breaking changes explicitly; do not imply a stable compatibility contract.
The `v` prefix belongs to the Git tag, not the numeric base version.

## Release channels

- **Nightly** is a daily integration build from the default branch. It runs the
  declared checks and complete build matrix. When candidate publication is enabled,
  its tag is `vX.Y.Z-nightly.<UTC timestamp>.<run>.<attempt>`. It is for development
  testing and provides no production support promise.
- **Beta** is a preview of the next version, built after a default-branch push or
  explicit request. Tags are `vX.Y.Z-beta.N`. Betas are intended for broader testing;
  features and behavior may still change before the RC.
- **Release candidate (RC)** is an explicit maintainer request for a version ready
  for acceptance testing. Tags are `vX.Y.Z-rc.N`. Each RC reruns the required checks
  and build matrix. A code, dependency or packaging change requires a new RC.
- **Stable** is a separate manual promotion of one accepted RC to `vX.Y.Z`.
  Promotion copies the verified RC payloads byte for byte; it never rebuilds them.
  Stable publication must not be inferred from a successful branch build.

Nightly and beta are previews; neither is directly promotable to stable. An RC
may be requested without a previous beta. Channel order is a workflow policy,
not a comparison of tag strings. Declared adapters map the saved full version to each package format. Native OS fields may retain the numeric base while the application embeds its full identity. RC packages under promote-bytes already use the final base; their original candidate identity remains provenance.



Once the committed base has a stable tag, automatic push betas report
`version-required`: quality and security checks still run, while packaging and
publication are skipped. Prepare the next committed base through a reviewed PR.
Explicit beta/RC requests still reject an occupied base; nightlies are unchanged.

## Required validation and evidence

1. The aggregate **CI gate** requires every workflow selected by the source policy to
   succeed. Failed, missing, canceled or skipped required checks block the gate.
2. Candidate publication additionally requires the complete platform build matrix
   and **Release gate**. Artifacts from a partially successful matrix are not a
   releasable candidate.
3. The candidate manifest binds the source commit, source policy, run and attempt,
   complete asset inventory and SHA-256 checksums. A separate Actions artifact
   preserves the promotion evidence for 90 days.
4. Stable promotion verifies the original RC run, default-branch ancestry,
   qualification at the RC's source revision, retained evidence and every asset.
   Missing or expired evidence requires a new RC.

A failed-only rerun (`gh run rerun --failed`) publishes from the previous attempt
of the same run. Each artifact is collected from its newest attempt of that run,
so the packages, receipts and successful jobs an earlier attempt produced can
complete the current one. The run, source commit, version plan and repository
are still verified, and an earlier attempt of another run or a later attempt of
this one never qualifies. Re-run all jobs when a fresh build of every input is
required.

To verify a partial restart end to end, dispatch a disposable nightly, cancel the
pipeline run as soon as its `candidate` job starts, then run `gh run rerun --failed`.
The new attempt runs only that job: the `candidate` download log names
`release-assets*-run-<run_id>-attempt-<earlier attempt>`, and the published
`release-inputs-package.json` still records that attempt in `producer.run_attempt`.
Delete the check release afterwards with
`gh release delete <tag> --cleanup-tag --yes`.

The release CLI has no force-publish, replace-tag or skip-checks option. A later
policy edit cannot retroactively qualify an older RC. Build artifact retention is declared by
each build adapter (currently 14 or 30 days across the fleet);
published candidate assets are not automatically deleted by this workflow.

## Release ownership and acceptance

The maintainer requesting the RC owns its release notes and acceptance evidence.
Before requesting stable, the maintainer must:

- Review the changes, compatibility impact, known issues and upgrade/recovery
  instructions. Update the existing changelog when present; otherwise include a
  human-readable summary in the release preparation PR. The categories in
  [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) are a useful format.
- Test the exact RC assets on the intended targets, including applicable hardware,
  operating systems, integrations and configuration/data migrations. Record the
  tested RC tag, source SHA, results and limitations in the PR or linked issue.
- Confirm the original RC run succeeded and that no unresolved release blocker
  applies. Changing a binary after acceptance invalidates that acceptance.
- Request the exact RC's stable promotion and approve the pending release job.
  Publish user-facing notes alongside the generated provenance without replacing
  any payload or manifest.

The current application adapter uses the `release` environment's required reviewer
on public repositories, where that capability is available without a paid private
repository security plan. A single maintainer may request and approve a release;
this is not an independently enforced two-person review policy. Administrative
bypass allowed by the owner's GitHub environment policy is separate from the CLI
and does not disable the publisher's provenance checks. Human acceptance
and release-note quality remain maintainer responsibilities, not inferred CI results.

## Publication and deployment

Candidate publication is initially disabled. The maintainer enables
`RELEASE_CHANNELS_ENABLED=true` only after the workflows pass, release approval is
configured and legacy deployment hooks have been migrated. Until then automatic
builds retain Actions artifacts and manual beta/RC/stable publication fails closed.

GitHub release publication, registry/package import and production deployment are
separate operations. Where configured, import the verified stable OCI or Python
assets with the local publication tool, then deploy immutable image digests or
versioned packages. Prereleases, tag pushes and generic CI completion must not
trigger production deployment. See the runbook for this repository's adapters.

## Hotfixes, rollback and support

A hotfix follows the same reviewed change, checks, RC acceptance and stable
promotion path with a new patch version. The release CLI has no emergency
skip-checks path. The current pipeline releases from the default branch only;
backport release branches require
an explicitly reviewed extension of the policy and are not implicitly supported.

For rollback, redeploy a previously accepted immutable artifact using the project's
deployment procedure. Check data/configuration compatibility first. Preserve the
failed version, tags and evidence for diagnosis; do not overwrite them. A corrected
build receives a new version and a new RC.

This policy does not promise an LTS branch or support duration. Prerelease feedback
does not substitute for acceptance of the selected RC.

## Project-specific limits

- Source archive only: the three ESPHome series configurations, the packages and components they include, the native telemetry parser, the tests and the build/release instructions; no firmware binaries, compiled artefacts or operator secrets.
- ESPHome compile matrix remains required; acceptance runs the native parser and replay suites on the extracted archive. No flashing or hardware BLE/MQTT checks are performed.
- The component pin changes upstream BLE frame handling; confirm readings and recovery on the intended hardware before operational acceptance.

Local checks run all commands in `local_checks`; missing toolchains, container
runtimes or credentials are failures, not successful skips. They help reproduce
CI but do not create promotion evidence or certify untested physical targets.



## Maintaining this policy

Changes to the lifecycle, required gates or version/asset mappings go through PR
review together with the corresponding workflow changes. Update the toolkit
template and `.release-policy.json`, then regenerate and review this document and
the runbook. The README links here rather than duplicating the release procedure.

## Release-candidate fuzzing

Every RC must pass bounded, network-isolated fuzz campaigns against the exact candidate source. The release inventory includes the report and its version-plan receipt. PRs, betas, nightlies and stable builds do not run these campaigns; stable qualification verifies the accepted RC evidence. See [the shared fuzzing contract](docs/rc-fuzzing.md) and this project's `.github/fuzz.json` for targets and budgets.
