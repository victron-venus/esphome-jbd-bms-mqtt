# Version plans and manifest synchronization

Repositories opt in through `versioning` in `.release-policy.json`. The toolkit
still supports legacy policies without this key. Never select a new promotion
mode implicitly when updating a consumer.

## Preparing the source version

From a clean checkout at the current default-branch HEAD:

```bash
python3 scripts/release.py prepare-version --dry-run
python3 scripts/release.py prepare-version --pr
python3 scripts/release.py prepare-version --bump minor --pr
python3 scripts/release.py prepare-version --version 2.0.0 --pr
```

The default refreshes tags, considers only stable tags merged into the current
line, and chooses the next patch after the latest stable. An already prepared,
unreleased source base is retained. Minor and major changes require explicit
intent. `--pr` creates a dedicated branch and reuses an existing open preparation
PR for that version. Without `--pr`, the declared source files are edited locally.
No command commits unrelated files, pushes the default branch, or creates a
public release. Normal project checks still apply to the preparation PR.

After the stable tag for a committed base exists, automatic push betas report
`version-required` before allocating a plan or building packages. The full quality
and security checks still run, and their failures still fail the release gate.
No candidate is published. Prepare and merge the next base version to resume beta
publication. Explicit beta/RC requests still reject an occupied stable base;
scheduled nightlies keep their existing behavior.

Only owned fields change: JSON/TOML fields, the named package's lock entries,
text versions, `key=value` entries, declared Python constants, and native
configuration fields. Unrelated dependencies and independently versioned
components are preserved. Build-counter fields are excluded from a source-base PR.

`properties` owns exactly one `key=value` entry and preserves every other byte,
because a platform toolchain reads those files itself: a Roku `app/manifest`
(`major_version`, `minor_version`, `build_version`) and a Gradle
`version.properties` (`versionName`, `versionCode`). A duplicate key, a missing
key, trailing whitespace or an escape in the owned value is refused instead of
rewritten, so the file a reader parses is the file the plan wrote.

A format whose own field is numeric takes `build` for the allocated native
counter and `major`/`minor`/`patch` for the released line, so a channel suffix
never reaches an integer field and no consumer edits those numbers by hand.

## Before compilation

The release workflow freezes `.release-plan.json` before checks/builds. It contains
the exact base/full version, tag/channel/sequence, source SHA, policy digest,
promotion profile, and allocated native build number. Every platform downloads
the same immutable Actions plan artifact and runs:

```bash
python3 scripts/apply_release_plan.py --plan .release-plan.json
```

The command checks checkout identity and owned source fields, changes only
declared version inputs, and writes `.release-inputs.json`. A tree that declares
`version_state` carries placeholders those fields cannot match, so the same
command stamps the frozen identity over them instead of syncing. Its file hashes and
effective-input digest distinguish committed source from the build overlay.
`main` and the source tag retain the base version: reproducing a candidate also
requires its saved plan. Automatic per-candidate version commits are not enabled
by this implementation.

SemVer prereleases map to Python PEP 440 where declared. Apple marketing versions
remain numeric; the product UI can independently use the full embedded identity.
Python nightlies use `X.Y.Z.dev<run_id * 1000000 + attempt>`: attempts must be
below one million and the numeric component must fit `uv`'s unsigned 64-bit
limit (at most `2**64 - 2`). This preserves run/attempt ordering and uniqueness
without a local suffix. The full tag and frozen plan retain the UTC timestamp.
The former concatenated timestamp/run/attempt projection exceeded that limit;
do not reuse previously produced package receipts after changing the recipe.
Native counters must be seeded above existing compatible published values.
The Apple build projection uses bounded numeric components; changing an older,
incompatible build-number format needs a reviewed platform migration.

Tauri applications that build Windows MSI packages must project the numeric
`base` version into `tauri.conf.json`. Keep the `full` candidate in owned package
manifests and expose the frozen plan identity to the UI/runtime, so beta and RC
labels remain visible without putting an unsupported prerelease string in MSI
metadata. Tauri can serialize Cargo manifests with LF while preparing a build;
because receipts intentionally compare exact input bytes after packaging, keep
those checkout bytes stable on Windows:

```gitattributes
src-tauri/Cargo.toml text eol=lf
src-tauri/Cargo.lock text eol=lf
```

## Durable allocation and retries

The repository's dedicated `release-version-state` branch stores the allocator's
logical state in `release-version-state.json`. It starts at the source commit
used for the first allocation, so its tree also contains that commit's files;
the allocator changes only the JSON ledger. GitHub's Contents API blob-SHA
compare-and-swap serializes allocations. Conflicts fail; they never silently
rename a compiled candidate. This metadata branch is not a release/deployment
trigger.

Keep this branch separate from ordinary development-branch cleanup. It is
expected to appear behind the default branch: the inherited source tree is not
an unfinished implementation. Do not open a pull request to merge it, rebase it,
or delete it after a release. The release workflow reads and writes the ledger on
this exact branch; copying its file into `main` does not replace that state.
Exclude it from stale-branch deletion automation.

### Refreshing the inherited tree

Nothing regenerates the files this branch inherited at its first allocation, so
its workflows drift away from the generator. A strict configuration reader that
validates every branch push — `run.cloud / config`, for example — then rejects
the branch with `unexpected indent`, `unexpected sequence item in mapping` or
`expected key`, even though the default branch is clean. The failure says
nothing about the ledger, and no release is blocked by it.

Repair the branch by publishing the default branch's tree on it while keeping
`release-version-state.json` byte for byte:

```bash
git fetch origin main release-version-state
git checkout -B release-version-state origin/release-version-state
git merge --no-ff origin/main
# Unrelated history instead of a merge?
#   git checkout --detach origin/main
#   git show origin/release-version-state:release-version-state.json > release-version-state.json
#   git add release-version-state.json && git write-tree
#   git commit-tree <tree> -p origin/release-version-state -F message.txt
#   git update-ref refs/heads/release-version-state <commit>
git push origin release-version-state
```

Two invariants make this safe: the allocator reads and writes only the ledger
file, so the rest of the tree carries no state, and the ledger must hash the same
before and after. Never resolve a conflict by choosing a side of
`release-version-state.json`; stop instead, because a rewritten ledger can
reissue a consumed build number. Publishing the merge commit is not a release or
deployment trigger.

When `release_notes` selects `CHANGELOG.md`, preparation validates the exact
source commit's base-version section before reserving a plan or starting builds.
The section must include substantive `### Upgrade` and `### Security` guidance.
The publisher repeats the same content and Git-identity checks before mutation.
Generated consumer CI also validates the current checkout through the real parser:
`python3 -m unittest discover -s .github/release-tests -p test_checkout_release_notes.py`.
That checkout-only test explicitly skips policies without a committed `version`
or `version_file`: manual input and tag-derived versions are validated by
preparation after the actual base is selected, without relying on review-checkout tags.
Fix rejected notes in a new commit; do not reset prior reservations. Closed push
cycles still return `version-required`, and byte promotion still validates the
accepted RC rather than allocating a new build from the current checkout.

A reservation is keyed by Actions run ID and bound to the source, policy, channel,
base, and accepted RC when applicable. Rerunning that run reuses the plan; a new
run consumes a new number. Failed runs may leave gaps. Preserve the state branch
and issued numbers during rollback. The ordinary release workflow remains
serialized through publication. Publication also rejects delayed builds when a
newer reserved build has already been published. Existing public tags/assets are
never overwritten.

Immediately before publication, a compare-and-swap permanently advances the
publication floor. Deleting GitHub release metadata cannot make an older build
publishable again. A failed publication consumes the number and needs a new run;
if it already created the stable tag, that immutable tag also prevents a same-base
retry. Investigate the partial publication before preparing a new base. Removing
the ledger file from an existing state branch fails closed.

Deleting the entire branch is different: the allocator can mistake it for a
repository that has never allocated a version and initialize a new ledger.
Existing tags do not recover all reserved build numbers or the publication
floor. If the branch is lost, pause release allocation and restore the most
recent complete ledger from a trusted commit or backup. Before resuming,
confirm that its counter, publication floor and plans preserve every previously
issued reservation and publication; an older valid snapshot is insufficient.
If completeness cannot be established, keep allocation paused. Do not reset
counters or discard reservations from failed runs to make the branch look current.

## Automatic nightly publication reuse

Versioned repositories still allocate a fresh plan and run all required checks,
current security scans and the complete nightly build matrix. This preserves
coverage of mutable base images, downloaded packages and hosted toolchains even
when the source commit is unchanged. After the Release gate and new build receipts
pass, a scheduled nightly can report `reused` instead of publishing duplicate
GitHub release assets. It requires a published beta, RC or stable with the exact
same source, policy and base version, successful originating CI/Release gates,
retained immutable Actions evidence, and matching asset sizes and digests.

Only publication is skipped: the new build artifacts remain in Actions under
normal adapter retention. No new release/tag or promotion evidence is created,
and the publication floor stays unchanged so this nightly does not invalidate the
accepted RC. The allocated build number remains reserved; gaps are intentional.
Manual nightly requests, new sources, and missing, expired or unverifiable prior
evidence follow normal publication. Failed current checks/builds still fail the
run. This does not reset an existing floor or restore an already obsolete RC;
those still require a new RC. Legacy repositories retain their existing behavior.

## Checking the packages

Each platform performs its package-specific metadata checks, then stages its
final payloads into a flat directory and creates a uniquely named receipt:

```bash
python3 scripts/version_receipt.py create \
  --plan .release-plan.json --inputs .release-inputs.json \
  --assets release-assets/linux \
  --output release-assets/linux/release-inputs-linux.json
```

The receipt binds the effective version inputs to every payload's exact size and
SHA-256. The publisher rejects missing, duplicate, mismatched, or uncovered files.
CLI receipt and binary-metadata paths must stay inside the checkout containing
the installed scripts; Git metadata, symlink escapes and existing output files
are rejected. The receipt also rechecks declared source-file hashes after packaging.
It records installed compiler/runtime versions and GitHub runner image identifiers
per platform; final-build compares
these with the accepted RC and rejects toolchain drift. Failure diagnostics cover
all platform receipts in deterministic order, with field paths, missing fields
and changed types; receipt values are withheld. Diagnostics show at most 100 field
differences, count any omitted differences, and redact unsafe or oversized labels.
Receipt inventory, byte integrity and JSON failures still stop verification.
Floating runner image rollouts can give successive jobs different `ImageVersion`
values, so a new RC alone does not guarantee matching final-build inputs. Inspect
the verified RC and final receipts and runner/toolchain availability before
starting another RC/final cycle. Exact equality remains required for publication;
the diagnostic does not permit dropping fields or overriding the receipt.
It additionally reads all metadata targets declared in `versioning.artifacts`;
each declared pattern must match a real package in the complete matrix.

The release manifest keeps the existing schema-1 base fields for readers and adds
`version_plan`, `plan_sha256`, `build_receipts`, and inspected `package_versions`.
The immutable Actions evidence still records the exact manifest bytes.

## Explicit stable profiles

`promote-bytes` retains verified RC payloads without rebuilding. Package versions
already contain the final base for RC. The embedded RC origin cannot change
offline; external stable assignment and build origin are distinct. Full beta
versions may be embedded because beta is not directly promoted.

The current driver can separately opt into compact stable metadata with the
top-level `stable_distribution: "rc-payloads-v1"` policy field. Its schema-2 stable
manifest links the authenticated full RC proof and lists unchanged shipped
payloads; declared receipts and the exact declared fuzz report remain at the RC.
Absent means legacy full-manifest copying. This does not alter the RC's frozen
plan, source or build number, and older schema-1 stable manifests remain readable.
See [compact stable distribution](release-distribution.md) for validation,
retention and the targeted migration that preserves existing workflows.

`final-build` builds final-version packages from the accepted RC's exact source
commit, including the dependency locks and recipe. The RC must match the current
default-branch HEAD; create a new RC after code, policy or workflow changes.
The complete checks and matrix run again. The protected release approval applies
to the new final artifacts, whose manifest records `derived_from_rc` and new
hashes. This is not a claim of byte-for-byte RC promotion. Old RCs that predate the
versioned policy cannot qualify for final-build.

Stable remains an explicit dispatch with an exact RC tag. Hardware/device
acceptance, app-store admission, registry import and production deployment remain
separate checks. Version stamping alone does not implement npm/crates publication
or enable Python prerelease publication.

## Policy example

```json
{
  "versioning": {
    "schema": 1,
    "promotion": "final-build",
    "build_number_floor": 2005042,
    "files": [
      {"path": "package.json", "format": "json", "field": "version", "value": "full"},
      {"path": "src-tauri/Cargo.toml", "format": "toml", "field": "package.version", "value": "full"},
      {"path": "src-tauri/Cargo.lock", "format": "cargo-lock", "package": "owned-app", "value": "full"},
      {"path": "src-tauri/tauri.conf.json", "format": "json", "field": "version", "value": "base"}
    ]
  }
}
```

Use the real package name and fields for each consumer. A policy owns exactly the
listed fields; unsupported formats and ambiguous selectors fail closed. Render
the shared scripts/workflows with `install_release.py`, pin the toolkit revision
in the consumer policy, and run the generated contract tests plus project checks.

Retired package families can be preserved with a top-level `asset_restrictions`
list, for example `{"suffixes": [".apk", ".aab"], "reason": "Android publication moved"}`.
The renderer embeds these reviewed restrictions in the release engine. It rejects
matching suffixes case-insensitively before staging any bytes and before any
publication API call, including promotion of an older RC.

## Package identity across reruns

Each Actions package receipt records its producer repository, workflow run ID,
run attempt and exact source SHA. The live publisher compares these fields with
its independently verified GitHub run before it signs or publishes packages.
A receipt from any attempt at or before the current one of that same run is
accepted, because a failed-only rerun re-executes only the failed jobs. Missing
identity, another run and a later attempt fail closed even when their version
plan and payload hashes match. Offline local packaging remains available, but an
offline receipt cannot qualify a live Actions publication.

The generated build adapters, signer and publisher also scope Actions artifact
names to `-run-<run ID>-attempt-<attempt>`. Payload filenames inside the archive
stay unchanged. Browser-candidate artifact IDs, frozen plan selection and retained
historical RC verification retain their separate existing contracts.

Downloads selected by artifact ID require an independent consumer check: the
name-scoping helper does not authenticate their provenance. Before using an ID
selected candidate, its adapter must verify the receipt's repository, run,
attempt, source and payload digest against the expected execution. A nonempty
artifact ID alone is not proof. Name-based downloads must use one explicit
selector; unknown run or repository overrides require the verified ID path.

The publisher collects each downloaded artifact from its newest attempt of the
same run, so a failed-only retry completes the current attempt with earlier
uploads and recorded successful jobs instead of failing on their absence. The
run ID, source SHA, version plan and successful job records are still verified;
a later attempt of the same run never supplies bytes to an earlier one.

Before publication starts, use **Re-run all jobs** only if the allocator and
release policy permit reuse of that run's reservation and every input must be
rebuilt. A missing or expired upload needs the full rerun or a new run.

For a fresh candidate or final build, once publication has started
(`begin_publication`), or its external publication result is partial or uncertain,
inspect the existing release, tags and assets before retrying. A consumed build
number requires a new workflow run and reservation authorized by the release
policy; an existing immutable tag may also require a new base version. Never
reset the release ledger, overwrite assets or retag to force a retry. Historical
byte promotion of an accepted RC keeps its reserved number and follows the
existing promotion policy.
Duplicate package names remain errors.

Update producers and collectors together with the release installer. Projects
using shared RC fuzzing must also pin a toolkit revision whose fuzz workflow emits
the attempt-scoped artifact name. Updating only the publisher is deliberately
insufficient. Previously published releases keep their original immutable evidence.

## One authored number

A consumer may declare a top-level `version_state`, which makes the tree carry one
authored release number in a single file and nothing publishable anywhere else:

```json
"version_state": {"file": "VERSION"},
"versioning": {
  "schema": 1,
  "files": [
    {"path": "pyproject.toml", "format": "toml", "field": "project.version", "value": "package"},
    {"path": "uv.lock", "format": "uv-lock", "package": "example", "value": "package"}
  ]
}
```

Every declared file then carries a placeholder instead of a release: a PEP 440
local version (`0.0.0+state`) for Python inputs, a semver prerelease
(`0.0.0-state`) for npm and Cargo manifests, and a zero base (`0.0.0`) for Apple
metadata that accepts only numeric components. A local version is not publishable:
PyPI must not accept local version identifiers.

### Apple project files

Xcode project metadata is two different types derived from the same authored
number. `MARKETING_VERSION`, `CFBundleShortVersionString` and an XcodeGen
`settings.base` mapping take the dotted base (`value: "base"`), while
`CURRENT_PROJECT_VERSION` and `CFBundleVersion` take the bounded numeric
projection of the allocated build number (`value: "apple-build"`). Counter
declarations carry `1` in the committed tree: the number is an allocation the
ledger owns, `stamp` rewrites it immediately before compilation, and `guard`
proves the packaged bundle instead. A counter is never derived from the base.

`pbxproj` edits require an exact 24-character configuration UUID in `package` and
change one numeric assignment inside that configuration only. Structure, quoting
and ordering are preserved byte for byte, and the editor refuses instead of
guessing when the UUID names no configuration, the key is absent, the key appears
more than once, or the value falls outside Apple's numeric limits. A project file
whose versions are generated from a checked-in XcodeGen `project.yml` declares the
YAML inputs (`format: "yaml"`, dotted `field`) instead of the generated project, so
the toolkit never edits generated output; the same refusals apply to a missing,
duplicated or flow-style YAML key.

`VERSION` is the only file a bump touches, and the preparation PR holds one line:

```bash
python3 scripts/release.py prepare-version --bump minor --pr
python3 scripts/version_state.py check
python3 scripts/version_state.py stamp --plan .release-plan.json
```

The release build stamps the frozen plan identity over the placeholders instead of
running the plan synchronizer, because the committed inputs are placeholders and
the plan synchronizer verifies committed base fields. The stamped run writes the
same `.release-inputs.json` evidence the synchronizer wrote, so receipts and
effective-input digests are unchanged. `version_state.py guard` fails closed on an
artifact or OCI label that still carries a placeholder, and publication refuses a
version carrying a local label. The `release-version-state` branch keeps the plan
ledger (channel, sequence, source SHA, build counter); it is not a second source
of the base number.

### Building the committed tree without a plan

A plan exists only inside a release run, but a validation build has to compile the
same tree, and some compilers refuse a placeholder outright: `inverter-desktop`
builds a Rust crate whose `src-tauri/build.rs` fails on `0.0.0-state`, so the tree
that is legitimate by policy was unbuildable outside a release. The sanctioned
answer is one command, not a per-repository script:

```bash
python3 scripts/version_state.py materialize
```

It writes the authored base over every proven placeholder and nothing else: the
committed placeholder shape is proved first, so it refuses a tree that already
carries a release and a second run in the same checkout reports rather than
quietly succeeding; a counter keeps its placeholder because only a frozen plan
allocates a build number; and it writes no `.release-inputs.json`, because a
local stamp is not a release receipt. It is a command rather than a documented
snippet so the rewrite lives where the placeholder rule lives — a repository that
needs a base for its build calls it and never re-derives which inputs to edit,
which is the one thing every consumer gets wrong on its own.

The two shapes stay separate: `materialize` carries the authored number a local
build may use and never allocates an identity, `stamp` writes the frozen plan a
release publishes. A build that must ship still stamps. A tree with no
`version_state` has nothing to materialise and the command refuses instead of
pretending to have done something.

### Test fixtures

A test that copies committed inputs into a scratch checkout and asks for the base
version reads the declared manifest, which a single-source tree fills with a
placeholder; it fails twenty minutes into a post-merge run with
`Committed base source must contain strict X.Y.Z` instead of at review. Fixtures
therefore call `scripts/version_fixture.py` instead of hand-rolling the copy. It
returns data and never writes; the fixture owns its scratch tree:

```python
import version_fixture

base = version_fixture.committed_base(root, policy)
inputs = version_fixture.input_bytes(root, policy)  # {path: bytes}
patched = version_fixture.materialized_inputs(root, policy, base)
```

`committed_base` returns the authored number when the policy declares
`version_state` and the declared manifest otherwise, so a fixture never has to
know which shape it is testing. `input_bytes` reads the authored file **and**
every declared input, which is the list fixtures get wrong when they enumerate
paths by hand. `materialized_inputs` returns the inputs rewritten with a real
base over placeholders, for fixtures that exercise the legacy reader or
synchronizer; it refuses a checkout that already carries a release number so a
fixture cannot quietly start from one, and counters keep their placeholder
because only a frozen plan allocates a build number. It returns data for a
scratch tree; a repository's own build stamp is `version_state.py materialize`,
which performs the same rewrite over the tree in place. The fixture helper is for
fixtures, not for a build step that needs the checkout edited.
