# P3-2G G-D1 — Integrity Core Contract

- **Status:** Initial integrity core implementation; persistent-store integration not started
- **Finding:** G-04
- **Selected design:** Option B — externally keyed HMAC-SHA-256
- **Target branch:** `v2.2-development`
- **Implementation baseline:** `b8bb7ec0dbc87bbac903de45214c40c3d64e4240`

## 1. Scope

G-D1 adds a standalone authenticated-envelope and canonicalization contract under
`infrastructure/security/integrity.py`. It does not modify Evidence, Stage,
Operation, Action Plan, Claim, Lease, or Ownership persistence paths.

No SQLite schema, database rows, legacy `sha256:` values, runtime readiness,
production key material, or deployment configuration is changed. No key is
generated, provisioned, stored, rotated, or revoked by this change.

## 2. Public contracts

- `IntegrityContext` binds the purpose, record kind, stable record ID, and optional
tenant, cycle, and parent IDs.
- `IntegrityMetadata` is immutable and contains only the algorithm identifier,
format version, canonicalization version, public key ID, and lowercase hexadecimal
authentication tag. It never contains key material.
- `IntegrityProvider` defines the high-level `authenticate` and `verify` boundary.
- `HMACKeyProvider` defines `active_key_id`, `sign_active`, and `verify` operations.
- `HMACSHA256IntegrityProvider` constructs and validates authenticated envelopes
while delegating key custody and keyed operations to the injected provider.

The injected provider must enforce workload identity and purpose authorization.
It must sign only with its active key, while permitting retained historical keys
for verification only. The key ID is queried before signing, included in the
signed envelope, and checked against the ID returned by `sign_active`. A rotation
race or malformed provider result fails closed. Provider exceptions propagate;
there is no unkeyed SHA-256 fallback. Key IDs are immutable identifiers for
specific key versions and must never be reassigned to different key material;
rotation creates a new key ID while retained prior IDs continue to reference the
original verification key. Provider verification must compare tags in constant
time, using ``hmac.compare_digest`` for an in-process HMAC implementation.

A local/in-memory provider used by tests is test-only and is not a production key
provider. A production adapter must be separately designed and reviewed for the
selected secret store, HSM, or KMS, including authorization, timeouts, availability,
and recovery behavior.

## 3. Canonicalization format version 1

The authenticated bytes are compact UTF-8 JSON encoding of this fixed-position
envelope:

1. Domain separator: `SH3:PERSISTENT-REPLAY:INTEGRITY`
2. Algorithm: `hmac-sha256`
3. Integrity format version: `1`
4. Canonicalization version: `1`
5. Typed node for purpose
6. Typed node for record kind
7. Typed node for record ID
8. Typed node for tenant ID or null
9. Typed node for cycle ID or null
10. Typed node for parent ID or null
11. Typed node for key ID
12. Typed node for semantic payload

Each payload value uses a tagged node, so semantically different Python types do
not collapse into the same JSON scalar:

| Value | Canonical node |
|---|---|
| `None` | `["null"]` |
| `bool` | `["bool", true/false]` |
| `int` | `["int", decimal-string]` |
| finite `float` | `["float64", Python-float-hex-string]` |
| `str` | `["string", exact-string]` |
| timezone-aware `datetime` | `["datetime-utc", UTC-ISO-8601-with-microseconds-and-Z]` |
| mapping | `["object", [[key, node], ...]]` |
| list | `["array", [node, ...]]` |

Mapping keys must be strings and are ordered by their UTF-8 byte sequence. Strings
are preserved as supplied without Unicode normalization. Invalid UTF-8 strings,
non-string mapping keys, duplicate mapping keys, non-finite floats, naive
datetimes, tuples, sets, bytes, enums, and arbitrary objects are rejected rather
than coerced. JSON parsing through `parse_integrity_json` rejects duplicate object
keys and non-standard/non-finite numeric constants.

Datetime values must be timezone-aware and are converted to UTC with fixed
microsecond precision. Finite floating-point values use `float.hex()` to preserve
the exact binary64 value, including negative zero. Integers use decimal strings.
The tagged tree is serialized with `ensure_ascii=False`, `separators=(",", ":")`,
and `allow_nan=False`, then encoded as strict UTF-8.

The test suite contains a fixed golden vector for the exact version-1 byte
representation. Any change to this encoding requires a new canonicalization
version and new compatibility vectors; never silently change version 1.

## 4. Authentication and verification semantics

`authenticate(context, payload)` obtains the provider's current active key ID,
canonicalizes all bound identity and semantic fields, asks the provider to sign
with the active key, and returns the public metadata. The returned signing key ID
must equal the previously selected active key ID, otherwise authentication is
rejected.

`verify(context, payload, metadata)` reconstructs the exact signed envelope using
the metadata key ID, then asks the provider to verify it. Unknown or unavailable
keys must result in rejection or a provider exception. Provider outages do not
permit legacy fallback. The underlying HMAC provider must compare tags using
`hmac.compare_digest`.

## 5. Tests and guarantees

Tests cover round-trip signing/verification, payload modification, recomputed
unkeyed-digest tampering, record/tenant/cycle/parent/purpose substitution, key-ID
substitution, key rotation with historical verification, unknown keys, provider
failure, active-key rotation races, strict canonicalization, duplicate JSON keys,
and the fixed canonicalization golden vector.

This layer is designed to authenticate the exact envelope against a database-only
writer who cannot obtain HMAC keys or invoke authorized signing operations. It does
not detect deletion, truncation, replay of a previously valid record, or rollback
to an older valid database snapshot. Those require a separate external monotonic
checkpoint or independently protected append-only trust anchor.

No claim of end-to-end persistent replay authenticity is made until the HMAC
provider is integrated into every in-scope persistence path and the applicable
schema, migration, backup/restore, readiness, and operational controls are
implemented and tested.
