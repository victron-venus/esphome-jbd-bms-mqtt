# Qualified GitHub CLI for release operations

Generated release jobs install official GitHub CLI **2.106.0**, built with **Go 1.27.5**,
before prepare, candidate publication, stable promotion and final publication.
`.github/gh/release.json` pins both archive and extracted executable SHA-256 for
native Linux/macOS amd64/arm64. The checksums were checked against the official
[release](https://github.com/cli/cli/releases/tag/v2.106.0) and all four binaries
were inspected with `go version -m`. Source commit:
`529111a21612ff1e29dc45e567a157df24e0e243`. The upstream MIT notice is retained in
`.github/gh/LICENSE`; `gh licenses` lists the binary's dependency notices.

The installer requires Go 1.27.5 to run a small standard-library-only HTTPS
downloader under `GODEBUG=fips140=on`. It rejects HTTP, HTTPS downgrade redirects,
more than ten redirects, oversized responses and errors. No operator credential
is sent to the download endpoint. The installer checks the archive, reads exactly
one regular executable member without extracting paths, checks its hash and
version, and atomically replaces the selected output only after validation.
`--check` needs no Go compiler: the exact binary hash identifies the inspected
Go build and requires the same FIPS runtime setting. Unsupported platforms fail.

The downloader compiler is pinned separately from the retained CLI executable.
That compiler is Go 1.27.5, which includes the standard-library fix for
GO-2026-6859. The official CLI binaries above embed Go 1.27.4, so they do not
inherit that fix; changing the bootstrap compiler does not change or requalify
them.

The downloader makes at most three top-level GET attempts for HTTP 429, 500,
502, 503 or 504. One 60-second deadline covers all attempts, redirects, response
bodies and retry waits. Failed responses close before the next attempt. The
minimum waits are one and two seconds; a valid `Retry-After` can increase a wait
only if it fits the remaining deadline. Malformed or excessive values fail.
Transport, TLS, response-body, size, other HTTP status and later checksum or
version failures are not retried. Publication writes keep their separate
single-attempt policy.

The release process supervisor supports Linux with Python 3.12 or newer and
macOS with Python 3.13 or newer. macOS Python 3.12 does not expose the
`waitid(WNOWAIT)` capability needed to retain process-group identity during
cleanup. Unsupported operating-system/runtime combinations fail closed before
starting a process. The supervisor starts a fixed internal wrapper as the
process-group leader and sends the target argv over a private bounded pipe, not
the wrapper command line. It captures stdout and stderr under one aggregate
byte limit. The wrapper stays alive after reporting the target exit status; the
parent signals the group before draining inherited output pipes and reaping the
wrapper, so a reused PID is never used as a process-group ID. Timeout,
cancellation and output-limit cleanup use the same ordering. On ordinary target
exit, the wrapper waits for and reaps the target before reporting its status. On
timeout, cancellation or output-limit cleanup, the parent kills the still-live
wrapper's owned process group; the target may consequently be reparented to
init/launchd instead of being waitpid-reaped by the wrapper. Successful group
signaling means the kernel accepted SIGKILL for at least one eligible member
of the owned process group while the wrapper pinned its identity; it does not
prove every group member exited. Bounded wrapper reap and pipe EOF bound the
local call, not every descendant's lifetime. Processes that deliberately move
into another group/session, cannot be signaled, or remain uninterruptible
require an outer process/container cleanup boundary. A systemd
`KillMode=control-group` boundary exists only when this helper runs inside that
unit; otherwise the caller must provide an equivalent. A signal-permission
failure or other unverified group-signal error fails closed and is not proof
that descendants stopped. Windows browser checks do not invoke this helper.
The caller's command timeout starts after `Popen` returns, so time spent inside
the operating system's process-creation call is outside that deadline.

`--archive FILE --output PATH` installs an already downloaded archive without
network access or a Go compiler. The same size, archive hash, native executable
hash, FIPS runtime setting, version and atomic replacement checks still apply;
an invalid archive never falls back to downloading. Private runner image builds
use this mode after a bounded, unauthenticated HTTPS download. This does not
change the online installer's Go-based FIPS transport profile.

For local release helper use, select Go 1.27.5 on PATH, then:

```sh
export GODEBUG=fips140=on
python3 scripts/install_release_gh.py --output .release-tools/gh
export PATH="$PWD/.release-tools:$PATH"
export GH_HOST=github.com
python3 scripts/install_release_gh.py --check "$(command -v gh)"
python3 scripts/release.py doctor
```

Keep normal maintainer authentication in place. Do not use arbitrary extensions,
custom hosts, insecure TLS options, aliases or a replacement `gh` in this profile.
CI selects a dedicated CLI configuration directory and the existing explicit
GitHub token; permissions and publication approvals do not change. Build tools
and GitHub Actions have their own pins and are not described as part of this
runtime qualification.

The actual executable is tested against synthetic HTTPS endpoints under TLS 1.2
and 1.3. Ordinary-mode controls prove the fixtures work; FIPS mode accepts the
strong chain and rejects 1024-bit RSA at the leaf, intermediate and root before
HTTP. The test uses only temporary trust and synthetic tokens. It neither changes
the OS trust store nor connects to a real authenticated service.

## Read recovery

The release client makes at most three total GET attempts for recognized
connection loss, timeouts and HTTP 500/502/503/504. Each metadata
attempt is limited to 30 seconds; buffered release-asset and Actions ZIP reads
are limited to 120 seconds. Existing jitter adds at most six seconds overall.
A failed response is discarded before retrying. Authentication, authorization,
certificate errors, missing resources, rate limits and malformed successful
responses fail closed. HTTP status remains authoritative for resource absence;
error prose cannot authorize publication.

Leave `GH_DEBUG` unset for normal release automation. With `GH_DEBUG=api`, the
CLI can include a sanitized `Authorization` request header in stderr. The
conservative authorization-diagnostic veto can then prevent a retry even for
HTTP 503. Keep that veto intact; API debug traces are for diagnosis, not normal
automated read recovery.

POST, PATCH and PUT writes are never replayed. An upload POST may be retried once
only after an explicit HTTP 500/502/503/504 and a complete exact-release inventory
proves that asset absent; timeouts and other outcomes never authorize a retry.
Any matching asset still needs exact identity and byte verification. See the
[release workflow upload-recovery rule](release-workflow.md#stable-promotion).

Large streamed downloads retain their separate 900-second limit, expected
size/hash, cumulative byte budget and free-space floor. Recognized transient GET
connection or server failures may retry the whole asset up to three times;
transfer timeouts remain terminal. Discarded bytes stay charged to the same
budget. Recovery does not relax source, manifest, signature, provenance or
payload validation.

## Scoped dependency assessment for 2.103.0 — 2026-10-22

This covers `gh api`, `gh repo view`, `gh workflow run`, `gh run list` and
`gh release upload` in the checked-in release helpers. The four official CLI
artifacts report Go 1.27.3, including the certificate distrust fix for
[GO-2026-6809](https://pkg.go.dev/vuln/GO-2026-6809). This does not mean all CLI
commands or dependencies are free of advisories.

Binary scanning still reports one upstream finding:
[GO-2026-5932](https://pkg.go.dev/vuln/GO-2026-5932), concerning unmaintained
`golang.org/x/crypto/openpgp`, with no fixed version. An import scan of the exact
upstream source found no direct OpenPGP imports. Its inspected
`go list -deps ./cmd/gh` graph contains 1,107 packages and no OpenPGP package;
source-mode `govulncheck` 1.8.0 with Go 1.27.3 on Linux and Darwin, each on
AMD64 and ARM64, reports no reachable or imported package vulnerabilities and
one module-only record. The scanned `go.mod` and `go.sum` match the exact
upstream commit. The wildcard binary report
therefore does not establish a linked or reachable OpenPGP path in that source
graph. The binary scanner result is still recorded, not reported as a clean
binary scan. See the
[tracked assessment](https://github.com/victron-venus/venus-os-ci-toolkit/issues/245).
Existing FIPS transport requirements, checksum validation and synthetic TLS-chain tests remain mandatory.

Reassess after an upstream release, a command change or a new advisory. This is
a scoped assessment of the stated binaries and release operations, not an
indefinite exception or a blanket clean scan.

## 2.106.0 pin verification — 2026-11-28

The 2.106.0 pin was verified without a new scoped `govulncheck` run: all four
official artifacts match the archive and executable SHA-256 values in
`.github/gh/release.json`, `go version -m` reports `go1.27.5` and module
`v2.106.0` for each, and the binaries import `golang.org/x/net` 0.62.0, which
closes CVE-2026-78661. The 2026-10-22 assessment above remains the record for
2.103.0 and is not a claim about 2.106.0; reassess the scoped dependency graph
for the current pin before treating its OpenPGP conclusion as current.
