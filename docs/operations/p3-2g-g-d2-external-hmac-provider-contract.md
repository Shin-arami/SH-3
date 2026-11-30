# P3-2G G-D2 — External HMAC Key Provider Adapter Contract

- **Finding:** G-04
- **Status:** SDK-neutral adapter boundary; deployment-specific service client and persistence integration are not included
- **Target branch:** `v2.2-development`
- **Prerequisite:** G-D1 merged in PR #5 at `735ea953102a24d7aad526b7aa84034f9f90ee99`

## 1. Scope and non-goals

G-D2 supplies `ExternalHMACKeyProvider`, an infrastructure-layer adapter implementing the existing `HMACKeyProvider` contract through an injected `ExternalHMACKeyService` client. The service client is an SDK-neutral protocol; a cloud KMS, HSM, or secret-manager SDK implementation is intentionally not selected here.

The adapter:

- Applies an exact, immutable local allowlist of approved integrity purposes.
- Validates key identifiers, HMAC tag lengths, message types, and strict boolean verification results.
- Forwards a finite per-request timeout to every backend operation.
- Propagates service errors without retry, local-key fallback, or unkeyed digest fallback.
- Does not accept or persist raw key material, API tokens, or workload credentials.

The adapter does **not** authenticate the workload, provision or rotate keys, implement remote transport, enforce server-side authorization, or make the existing SQLite records HMAC-authenticated. The external service must enforce workload identity and purpose restrictions independently. A local allowlist is defense in depth, not a trust boundary against a compromised SH-3 process.

No persistence store, schema, Runtime readiness policy, legacy record, or database row is changed by G-D2. G-04 remains open.

## 2. Backend protocol

`ExternalHMACKeyService` exposes three synchronous operations:

- `active_key_id(purpose, timeout_seconds) -> str`
- `sign_active(purpose, message, timeout_seconds) -> tuple[str, bytes]`
- `verify(key_id, purpose, message, tag, timeout_seconds) -> bool`

The service client must be thread-safe. It must use the process's workload identity (or an approved platform-native identity mechanism), enforce purpose-level authorization server-side, and keep key material in the external boundary. It must never return raw key bytes to SH-3.

Key IDs are immutable identifiers for key versions. Rotation creates a new ID; old IDs remain verification-only for the approved retention window. Unknown, revoked, retired, or invalid key IDs return `False` for verification. An authorization failure, timeout, or service outage raises a typed `HMACKeyServiceError` subclass. The service must compare tags in constant time.

## 3. Purpose and request policy

`ExternalHMACKeyProvider` construction requires a non-empty collection of exact purpose strings. Wildcard purpose authorization is rejected. The adapter copies the collection into a `frozenset`; later caller mutation cannot expand it. A purpose not in the set is rejected before the remote client is called.

`request_timeout_seconds` must be a finite positive number and is forwarded to each backend operation. The timeout is per remote request: `HMACSHA256IntegrityProvider.authenticate()` currently performs an active-key lookup followed by a sign request, so its total remote latency can approach two request timeouts plus local processing. The adapter cannot preempt a misbehaving synchronous backend; the deployment-specific client must configure and honor a real transport/RPC deadline. No automatic retry is performed.

Do not invoke remote key operations while holding a SQLite `BEGIN IMMEDIATE` transaction. Persistence integration must calculate authentication metadata before entering the write transaction, then preserve the existing owner/generation compare-and-set at commit time.

## 4. Failure semantics

- Disallowed purpose, malformed key ID, wrong message type, or malformed tag: reject locally before network access.
- Malformed signing response or non-boolean verification response: raise `IntegrityProviderError`.
- Tag mismatch or unknown/revoked/retired verification key: return `False`; caller must reject the record.
- Workload/purpose authorization failure: raise `HMACKeyServiceAuthorizationError`.
- Remote timeout: raise `HMACKeyServiceTimeoutError`.
- Service outage/unreachable endpoint: raise `HMACKeyServiceUnavailableError`.
- Any other backend error: propagate it; callers must fail closed.

There is no fallback to local test keys, a cached unapproved key, or the legacy `sha256:` digest. A provider outage is an integrity/readiness failure in authenticated mode, not permission to downgrade.

## 5. Key custody and deployment gate

Before a concrete backend can be called production-ready, the deployment owner must select the platform and document:

1. Workload identity source and server-side authorization policy for signing and verification.
2. Allowed purpose values and separation from unrelated application signing operations.
3. HMAC-SHA-256 key generation with at least 256 bits of cryptographically random material, storage, backup, rotation, revocation, and destruction controls.
4. Immutable key-version identifiers and retained-key verification lifetime covering records, backups, and restore windows.
5. Transport authentication, TLS policy, finite connect/read/RPC deadlines, service quotas, concurrency limits, and operational monitoring.
6. Recovery behavior for unavailable service, denied identity, lost/revoked keys, and regional/provider outage.
7. Proof that service calls are outside SQLite write-lock windows and that concurrency does not bypass owner/generation fencing.

No production key is created or provisioned by this contract. No KMS account, service identity, IAM role, secret, or remote resource is modified.

## 6. Required adapter tests

The test-only backend must verify:

- HMAC round-trip through `HMACSHA256IntegrityProvider`.
- Exact timeout forwarding for active-key lookup, sign, and verify.
- Disallowed purpose is rejected before any backend call.
- Allowlist is defensively copied and wildcard/empty configuration is rejected.
- Non-finite, zero, negative, and boolean timeout values are rejected.
- Invalid key IDs, non-bytes messages, malformed tags, malformed signing output, and non-boolean verification output fail closed.
- Unknown key IDs return `False`; retained old key IDs verify after rotation while new signatures use the active ID.
- Authorization, timeout, and unavailable errors propagate without retries or fallback.

The fake backend is test-only and uses Python's standard-library `hmac`/`hashlib`; it is not a production provider or evidence of external key custody.

## 7. Exit criteria and continuation

G-D2's SDK-neutral adapter boundary is complete only after Ruff, Mypy, focused tests, full pytest, and CI/Security checks pass on the feature branch. A successful G-D2 merge closes neither G-04 nor the deployment key-custody requirement.

The next deployment-specific stage must implement the selected external service client, prove workload authorization and actual transport deadlines, and test key-version lifecycle. Only after that should a separate persistence-integration stage add authenticated envelopes to Evidence, Stage, Operation, Action Plan, and Claim/Lease/Ownership records. Schema changes require an explicit ordered migration, verified backup, transactional DDL, and restore/rollback evidence. A separate external trust anchor is required for any completeness/freshness or snapshot-rollback claim.
