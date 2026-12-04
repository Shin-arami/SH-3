# P3-2G G-D3B — Stage Execution HMAC Integration

- **Finding:** G-04
- **Target branch:** `v2.2-development`
- **Feature branch:** `feat/p3-2g-g-d3b-stage-hmac-integration`
- **Baseline:** `4240040d9c72fe69451714e2d119b9d96f4732b1`
- **Scope:** completed rows in `sh3_replay_stage_executions` only
- **Status:** merged in PR #9 on 2026-12-03; merge commit `f0f5e1912a9ce3916122aff830cf9f69d87e2d1d`; production key provisioning and production database migration remain unauthorized

## 1. Schema v3 and migration

Schema v3 adds nullable `result_integrity_metadata TEXT` to
`sh3_replay_stage_executions`. Existing `result_json`, `result_integrity`, stage
identity, generation, attempts, and timestamps are not rewritten or re-signed.
`PRAGMA user_version` remains untouched. Fresh provisioning applies v1, v2,
then v3. Existing v0/v1/v2 databases remain unavailable to store constructors
until explicit backup-first migration (0→1→2→3, 1→2→3, or 2→3).

## 2. Authentication contract

The integrity context uses purpose `persistent-replay`, record kind
`stage-execution`, record ID `idempotency_key`, and the modeled `cycle_id`.
The authenticated payload binds contract version, idempotency key, cycle ID and
fingerprint, stage name, input fingerprint, completed state, generation,
attempts, exact canonical `result_json`, exact legacy `result_integrity`, and
`updated_at`. The transient `owner_token` is not signed; it is required to be
NULL for completed rows and parent claim generation/lease fencing remains
transactionally enforced.

The legacy `sha256:` digest remains a compatibility checksum, not an HMAC.
HMAC metadata is stored separately and strictly parsed/canonicalized.

## 3. Explicit mode and no downgrade

`ReplayStageIntegrityMode.LEGACY_ONLY` is the default and rejects metadata rows
because no verifier is configured. `HMAC_REQUIRED` requires an injected
`IntegrityProvider`, signs every newly completed Stage row, and rejects any
completed row whose metadata is missing. Claimed rows never carry result data
or HMAC metadata. Evidence and Stage policies/providers are independent.

## 4. Transaction boundary

Stage result signing is performed before `BEGIN IMMEDIATE`. Completion uses a
read snapshot, signs outside SQLite, then starts a write transaction to recheck
parent ownership and the exact claimed-row generation/attempt snapshot before
atomically writing the completed result, legacy digest, timestamp, and HMAC
metadata. Reads, completed-result reuse, duplicate completion, and `verify_all`
close SQLite connections before invoking the external provider. Structural
`check_database()` validates metadata shape and legacy digest only; Runtime
performs `replay_stage_store.verify_all()` after structural readiness.

## 5. Merged verification evidence

Local verification on final feature commit `cbf2dfe5ea2bc20c9500ba1739e2550fc56b6b41`:

- Focused Stage HMAC tests: 14 passed.
- Ruff: all checks passed.
- Mypy: no issues in 431 source files.
- Full pytest: 1,503 passed.
- `git diff --check`: no whitespace errors; only Git LF-to-CRLF informational warnings.

GitHub Actions on the PR head: SH-3 CI #28 and SH-3 Security #43 succeeded.
GitHub Actions on merge commit `f0f5e1912a9ce3916122aff830cf9f69d87e2d1d`: SH-3 CI #29 and SH-3 Security #44 succeeded.
PR #9 was merged into `v2.2-development`; the local branch was fast-forwarded to the merge commit with a clean worktree.

## 6. Non-goals

No Operation, Action Plan, Claim, Lease, Ownership, or rollback HMAC is added.
No real production key, KMS/HSM integration, workload identity, historical
re-signing, or production database migration is authorized. HMAC does not prove
freshness/completeness and does not detect deletion, truncation, replay of a
valid snapshot, or rollback. G-04 remains OPEN; Production Readiness remains
NOT APPROVED.
