# Compact stable distribution manifests

Compact stable metadata is an explicit per-repository opt-in for byte promotion.
Set the current driver's top-level `.release-policy.json` field to:

```json
"stable_distribution": "rc-payloads-v1"
```

An absent field preserves the existing full-manifest copy behavior. Unknown,
null or boolean values fail validation. The accepted historical RC policy does
not need this field. This option does not rebuild or restamp packages, change
the accepted source tag, allocate a replacement build number, or relax gates.
Final-build releases and existing schema-1 releases retain their existing paths.

This compact profile currently rejects full-inventory signing (`sign_releases`
or an enforced full release-signature mode). That signature binds the complete
inventory, including receipts omitted from compact shipping; it must not be
silently reinterpreted. Ordinary updater/package `.sig` files are payloads and
remain byte-for-byte. This restriction does not disable or weaken those checks.

An opted-in stable byte promotion emits a new schema-2 manifest with
`kind: "rc-payloads-v1"`. It lists each shipped payload's exact size and SHA-256
and binds the complete schema-1 RC manifest by its raw digest, repository, RC tag,
source, run and attempt. Only declared, verified build/validation receipts and
the declared exact fuzz report are omitted from the stable distribution. Runtime
JSON, updater feeds, TV metadata, checksums and signatures remain unchanged. No
extension filter, arbitrary exclusion list or manifest-supplied download URL is
accepted. The new stable manifest is metadata, not a copied RC manifest or an
independent promotion signature.

A file named `fuzz-report.json` remains a shipped payload when the RC does not
declare fuzz validation. Its name alone does not make it disposable evidence.
Declared fuzz validation must include its authenticated receipt, profile and
report; an incomplete declaration is rejected.

Promotion still downloads and validates the entire RC, including omitted files,
before selecting shipped payloads. Receipt, embedded metadata and signature
checks use complete RC staging. Stable readers resolve the authenticated RC and
recompute the deterministic projection before accepting the exact stable
inventory. Old schema-1 stable releases remain supported and are not rewritten.

Keep the referenced RC release, manifest and all evidence assets available while
a stable release depends on them. The existing immutable Actions evidence must
also remain available and unexpired; a public RC manifest alone does not replace
that check. Missing, altered or expired evidence fails closed. Retention tooling
must not delete referenced RCs. No retention policy or release deletion is
changed by this feature.

## Consumer adoption

The complete renderer installs this helper for every versioned consumer. The
toolkit no longer ships a per-consumer migration delta: the last reviewed
consumer carries the full render, and `--vendored-check` compares every consumer
with its own full render. A consumer that records `versioning.toolkit_revision`
is compared only from that revision.
