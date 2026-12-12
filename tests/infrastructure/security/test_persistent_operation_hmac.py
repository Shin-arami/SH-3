from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from infrastructure.security.integrity import (
    HMACSHA256IntegrityProvider,
    IntegrityContext,
    IntegrityMetadata,
)
from infrastructure.security.persistent_operation_store import (
    ReplayOperationIntegrityMode,
    ReplayOperationKey,
    ReplayOperationKind,
    ReplayOperationStatus,
    SQLiteReplayOperationStore,
)
from infrastructure.security.persistent_replay_runtime import (
    create_persistent_replay_stores,
)
from infrastructure.security.persistent_store import (
    PersistentEvidenceIntegrityError,
    ReplayClaimStatus,
    ReplayStageKey,
    SQLiteEvidenceStore,
    SQLiteReplayClaimStore,
    SQLiteReplayStageStore,
)

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


class _TestKeyProvider:
    def __init__(self) -> None:
        self.keys = {"operation-v1": b"o" * 32}

    def active_key_id(self, *, purpose: str) -> str:
        assert purpose == "persistent-replay"
        return "operation-v1"

    def sign_active(
        self,
        *,
        purpose: str,
        message: bytes,
    ) -> tuple[str, bytes]:
        assert purpose == "persistent-replay"
        return (
            "operation-v1",
            hmac.new(
                self.keys["operation-v1"],
                message,
                hashlib.sha256,
            ).digest(),
        )

    def verify(
        self,
        *,
        key_id: str,
        purpose: str,
        message: bytes,
        tag: bytes,
    ) -> bool:
        key = self.keys.get(key_id)

        if purpose != "persistent-replay" or key is None:
            return False

        expected = hmac.new(
            key,
            message,
            hashlib.sha256,
        ).digest()

        return hmac.compare_digest(expected, tag)


def _provider(
    keys: _TestKeyProvider,
) -> HMACSHA256IntegrityProvider:
    return HMACSHA256IntegrityProvider(keys)


def _setup(
    database: Path,
    keys: _TestKeyProvider,
) -> tuple[
    SQLiteReplayOperationStore,
    ReplayOperationKey,
    str,
    int,
]:
    SQLiteEvidenceStore(database)

    claims = SQLiteReplayClaimStore(database)
    stages = SQLiteReplayStageStore(database)

    claim = claims.claim(
        "operation-hmac-cycle",
        "sha256:operation-hmac-cycle",
        lease_seconds=120.0,
        now=NOW,
    )

    assert claim.status is ReplayClaimStatus.CLAIMED
    assert claim.owner_token is not None

    stage_key = ReplayStageKey.create(
        claim.cycle_id,
        claim.fingerprint,
        "optimizer.request",
        {"request_id": "operation-hmac"},
    )

    stages.begin(
        stage_key,
        claim.owner_token,
        claim.generation,
        now=NOW,
    )

    operations = SQLiteReplayOperationStore(
        database,
        integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_provider(keys),
    )

    key = ReplayOperationKey.create(
        idempotency_key="operation-hmac-action",
        tenant_id="tenant-operation-hmac",
        cycle_id=claim.cycle_id,
        cycle_fingerprint=claim.fingerprint,
        parent_stage_key=stage_key.idempotency_key,
        operation_kind=ReplayOperationKind.ACTION,
        operation_name="reduce_context_depth",
        ordinal=0,
        input_payload={"context_depth": 6},
    )

    operations.begin(
        key,
        claim.owner_token,
        claim.generation,
        now=NOW,
    )

    return (
        operations,
        key,
        claim.owner_token,
        claim.generation,
    )


def _complete(
    operations: SQLiteReplayOperationStore,
    key: ReplayOperationKey,
    owner: str,
    generation: int,
) -> None:
    result = {
        "success": True,
        "changed": True,
        "context_depth": 5,
    }

    completed = operations.complete(
        key,
        owner,
        generation,
        result,
        now=NOW + timedelta(seconds=1),
    )

    assert completed.status is ReplayOperationStatus.COMPLETED
    assert completed.result == result


def _plan_contracts(
    actions: tuple[str, ...],
) -> tuple[dict[str, str], ...]:
    return tuple(
        {
            "name": action,
            "contract_id": f"contract:{action}",
            "implementation_version": "1.0.0",
            "rollback_version": "1.0.0",
            "replay_policy": "reuse_result",
        }
        for action in actions
    )


def _create_action_plan(
    operations: SQLiteReplayOperationStore,
    key: ReplayOperationKey,
    owner: str,
    generation: int,
    *,
    actions: tuple[str, ...] = ("reduce_context_depth",),
    now: datetime | None = None,
) -> tuple[str, ...]:
    effective_now = (
        now
        if now is not None
        else NOW + timedelta(seconds=2)
    )

    return operations.get_or_create_action_plan(
        tenant_id=key.tenant_id,
        cycle_id=key.cycle_id,
        cycle_fingerprint=key.cycle_fingerprint,
        parent_stage_key=key.parent_stage_key,
        owner_token=owner,
        generation=generation,
        actions=actions,
        action_contracts=_plan_contracts(actions),
        now=effective_now,
    )


def test_action_plan_hmac_round_trip_and_verify_all(
    tmp_path: Path,
) -> None:
    database = tmp_path / "action-plan-hmac-round-trip.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _complete(operations, key, owner, generation)

    expected_actions = ("reduce_context_depth",)

    created = _create_action_plan(
        operations,
        key,
        owner,
        generation,
        actions=expected_actions,
        now=NOW + timedelta(seconds=2),
    )

    assert created == expected_actions

    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT actions_integrity_metadata "
            "FROM sh3_replay_operation_plans "
            "WHERE tenant_scope = ? AND parent_stage_key = ?",
            (key.tenant_scope, key.parent_stage_key),
        ).fetchone()

    assert row is not None
    assert isinstance(row[0], str)
    assert json.loads(row[0])["algorithm"] == "hmac-sha256"

    reopened = SQLiteReplayOperationStore(
        database,
        integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_provider(keys),
    )

    restored = _create_action_plan(
        reopened,
        key,
        owner,
        generation,
        actions=expected_actions,
        now=NOW + timedelta(seconds=3),
    )

    assert restored == expected_actions

    # Completed Operation 1件 + Action Plan 1件
    assert reopened.verify_all() == 2


def test_operation_hmac_round_trip_and_verify_all(
    tmp_path: Path,
) -> None:
    database = tmp_path / "operation-hmac.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _complete(operations, key, owner, generation)

    with sqlite3.connect(database) as connection:
        metadata_json = connection.execute(
            "SELECT result_integrity_metadata "
            "FROM sh3_replay_operations "
            "WHERE idempotency_key = ?",
            (key.idempotency_key,),
        ).fetchone()[0]

    assert isinstance(json.loads(metadata_json), dict)

    reopened = SQLiteReplayOperationStore(
        database,
        integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_provider(keys),
    )

    restored = reopened.get(key)

    assert restored is not None
    assert restored.status is ReplayOperationStatus.COMPLETED
    assert restored.result == {
        "success": True,
        "changed": True,
        "context_depth": 5,
    }
    assert reopened.verify_all() == 1

    replay = reopened.begin(
        key,
        owner,
        generation,
        now=NOW + timedelta(seconds=2),
    )

    assert replay.result == restored.result


def test_action_plan_hmac_detects_database_writer_recomputing_sha256(
    tmp_path: Path,
) -> None:
    database = tmp_path / "action-plan-hmac-tamper.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _create_action_plan(
        operations,
        key,
        owner,
        generation,
    )

    forged_contracts = list(
        _plan_contracts(("reduce_context_depth",))
    )
    forged_contracts[0]["implementation_version"] = "9.9.9"

    forged_json = json.dumps(
        {
            "version": 2,
            "actions": forged_contracts,
        },
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )

    forged_integrity = (
        "sha256:"
        + hashlib.sha256(
            forged_json.encode("utf-8")
        ).hexdigest()
    )

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operation_plans "
            "SET actions_json = ?, actions_integrity = ? "
            "WHERE tenant_scope = ? AND parent_stage_key = ?",
            (
                forged_json,
                forged_integrity,
                key.tenant_scope,
                key.parent_stage_key,
            ),
        )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC verification failed",
    ):
        operations.verify_all()


def test_operation_hmac_detects_database_writer_recomputing_sha256(
    tmp_path: Path,
) -> None:
    database = tmp_path / "operation-hmac-tamper.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _complete(operations, key, owner, generation)

    forged = '{"changed":false,"context_depth":1,"success":true}'
    digest = (
        "sha256:"
        + hashlib.sha256(forged.encode("utf-8")).hexdigest()
    )

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operations "
            "SET result_json = ?, result_integrity = ? "
            "WHERE idempotency_key = ?",
            (forged, digest, key.idempotency_key),
        )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC verification failed",
    ):
        operations.get(key)


def test_hmac_required_rejects_metadata_deletion(
    tmp_path: Path,
) -> None:
    database = tmp_path / "operation-hmac-metadata-deletion.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _complete(operations, key, owner, generation)

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operations "
            "SET result_integrity_metadata = NULL "
            "WHERE idempotency_key = ?",
            (key.idempotency_key,),
        )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC metadata is required",
    ):
        operations.get(key)


def test_legacy_mode_accepts_hmac_record_only_with_verifier(
    tmp_path: Path,
) -> None:
    database = tmp_path / "operation-hmac-legacy-verifier.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _complete(operations, key, owner, generation)

    legacy_without_provider = SQLiteReplayOperationStore(database)

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="no verifier configured",
    ):
        legacy_without_provider.get(key)

    legacy_with_provider = SQLiteReplayOperationStore(
        database,
        integrity_mode=ReplayOperationIntegrityMode.LEGACY_ONLY,
        integrity_provider=_provider(keys),
    )

    restored = legacy_with_provider.get(key)

    assert restored is not None
    assert restored.status is ReplayOperationStatus.COMPLETED


def test_hmac_required_rejects_missing_provider(
    tmp_path: Path,
) -> None:
    database = tmp_path / "operation-hmac-no-provider.sqlite3"

    SQLiteEvidenceStore(database)

    with pytest.raises(
        ValueError,
        match="requires an IntegrityProvider",
    ):
        SQLiteReplayOperationStore(
            database,
            integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        )


def test_operation_provider_failure_leaves_claimed_row_unchanged(
    tmp_path: Path,
) -> None:
    database = tmp_path / "operation-hmac-provider-failure.sqlite3"

    SQLiteEvidenceStore(database)
    claims = SQLiteReplayClaimStore(database)
    stages = SQLiteReplayStageStore(database)

    claim = claims.claim(
        "operation-hmac-failure-cycle",
        "sha256:operation-hmac-failure",
        lease_seconds=120.0,
        now=NOW,
    )

    assert claim.owner_token is not None

    stage_key = ReplayStageKey.create(
        claim.cycle_id,
        claim.fingerprint,
        "optimizer.request",
        {"input": 1},
    )

    stages.begin(
        stage_key,
        claim.owner_token,
        claim.generation,
        now=NOW,
    )

    class FailingProvider:
        def authenticate(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
        ) -> IntegrityMetadata:
            raise RuntimeError("signing unavailable")

        def verify(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
            metadata: IntegrityMetadata,
        ) -> bool:
            return False

    operations = SQLiteReplayOperationStore(
        database,
        integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        integrity_provider=FailingProvider(),
    )

    key = ReplayOperationKey.create(
        idempotency_key="operation-hmac-failure-action",
        tenant_id="tenant-operation-hmac",
        cycle_id=claim.cycle_id,
        cycle_fingerprint=claim.fingerprint,
        parent_stage_key=stage_key.idempotency_key,
        operation_kind=ReplayOperationKind.ACTION,
        operation_name="reduce_context_depth",
        ordinal=0,
        input_payload={"context_depth": 6},
    )

    operations.begin(
        key,
        claim.owner_token,
        claim.generation,
        now=NOW,
    )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="result authentication failed",
    ):
        operations.complete(
            key,
            claim.owner_token,
            claim.generation,
            {"success": True},
            now=NOW + timedelta(seconds=1),
        )

    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT state, result_json, result_integrity, "
            "result_integrity_metadata "
            "FROM sh3_replay_operations "
            "WHERE idempotency_key = ?",
            (key.idempotency_key,),
        ).fetchone()

    assert row == ("claimed", None, None, None)


def test_operation_provider_calls_are_outside_write_transactions(
    tmp_path: Path,
) -> None:
    database = tmp_path / "operation-hmac-no-lock.sqlite3"
    keys = _TestKeyProvider()
    delegate = _provider(keys)

    class LockCheckingProvider:
        calls = 0

        def _check_unlocked(self) -> None:
            self.calls += 1

            connection = sqlite3.connect(
                database,
                timeout=0.05,
                isolation_level=None,
            )

            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("ROLLBACK")
            finally:
                connection.close()

        def authenticate(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
        ) -> IntegrityMetadata:
            self._check_unlocked()
            return delegate.authenticate(context, payload)

        def verify(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
            metadata: IntegrityMetadata,
        ) -> bool:
            self._check_unlocked()
            return delegate.verify(context, payload, metadata)

    provider = LockCheckingProvider()

    SQLiteEvidenceStore(database)
    claims = SQLiteReplayClaimStore(database)
    stages = SQLiteReplayStageStore(database)

    claim = claims.claim(
        "operation-hmac-no-lock-cycle",
        "sha256:operation-hmac-no-lock",
        lease_seconds=120.0,
        now=NOW,
    )

    assert claim.owner_token is not None

    stage_key = ReplayStageKey.create(
        claim.cycle_id,
        claim.fingerprint,
        "optimizer.request",
        {"input": 1},
    )

    stages.begin(
        stage_key,
        claim.owner_token,
        claim.generation,
        now=NOW,
    )

    operations = SQLiteReplayOperationStore(
        database,
        integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        integrity_provider=provider,
    )

    key = ReplayOperationKey.create(
        idempotency_key="operation-hmac-no-lock-action",
        tenant_id="tenant-operation-hmac",
        cycle_id=claim.cycle_id,
        cycle_fingerprint=claim.fingerprint,
        parent_stage_key=stage_key.idempotency_key,
        operation_kind=ReplayOperationKind.ACTION,
        operation_name="reduce_context_depth",
        ordinal=0,
        input_payload={"context_depth": 6},
    )

    operations.begin(
        key,
        claim.owner_token,
        claim.generation,
        now=NOW,
    )

    _complete(
        operations,
        key,
        claim.owner_token,
        claim.generation,
    )

    assert operations.get(key) is not None
    assert operations.verify_all() == 1
    assert provider.calls >= 3


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("generation", 2),
        ("attempts", 2),
        ("updated_at", 999.0),
    ],
)
def test_operation_hmac_binds_mutable_execution_metadata(
    tmp_path: Path,
    column: str,
    value: object,
) -> None:
    database = tmp_path / f"operation-hmac-{column}.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _complete(operations, key, owner, generation)

    with sqlite3.connect(database) as connection:
        connection.execute(
            f"UPDATE sh3_replay_operations SET {column} = ? "
            "WHERE idempotency_key = ?",
            (value, key.idempotency_key),
        )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC verification failed",
    ):
        operations.get(key)


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("tenant_scope", "tenant-operation-hmac-substituted"),
        ("cycle_id", "operation-hmac-substituted-cycle"),
        ("cycle_fingerprint", "sha256:" + "f" * 64),
        ("parent_stage_key", "sha256:" + "e" * 64),
        ("operation_name", "substituted_operation"),
        ("ordinal", 7),
        ("input_fingerprint", "sha256:" + "d" * 64),
    ],
)
def test_operation_hmac_rejects_identity_field_substitution(
    tmp_path: Path,
    column: str,
    value: object,
) -> None:
    database = tmp_path / f"operation-hmac-identity-{column}.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _complete(operations, key, owner, generation)

    allowed_columns = {
        "tenant_scope",
        "cycle_id",
        "cycle_fingerprint",
        "parent_stage_key",
        "operation_name",
        "ordinal",
        "input_fingerprint",
    }
    assert column in allowed_columns

    with sqlite3.connect(database) as connection:
        connection.execute(
            f"UPDATE sh3_replay_operations SET {column} = ? "
            "WHERE idempotency_key = ?",
            (value, key.idempotency_key),
        )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC verification failed",
    ):
        operations.verify_all()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        (
            "tenant_scope",
            "tenant-operation-hmac-substituted",
        ),
        (
            "cycle_fingerprint",
            "sha256:" + "f" * 64,
        ),
    ],
)
def test_action_plan_hmac_rejects_identity_substitution(
    tmp_path: Path,
    column: str,
    value: str,
) -> None:
    database = tmp_path / f"action-plan-hmac-identity-{column}.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _create_action_plan(
        operations,
        key,
        owner,
        generation,
    )

    allowed_columns = {
        "tenant_scope",
        "cycle_fingerprint",
    }
    assert column in allowed_columns

    with sqlite3.connect(database) as connection:
        connection.execute(
            f"UPDATE sh3_replay_operation_plans "
            f"SET {column} = ? "
            "WHERE tenant_scope = ? AND parent_stage_key = ?",
            (
                value,
                key.tenant_scope,
                key.parent_stage_key,
            ),
        )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC verification failed",
    ):
        operations.verify_all()


def test_action_plan_hmac_rejects_parent_stage_substitution(
    tmp_path: Path,
) -> None:
    database = tmp_path / "action-plan-hmac-parent-stage.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _create_action_plan(
        operations,
        key,
        owner,
        generation,
    )

    alternate_stage_key = ReplayStageKey.create(
        key.cycle_id,
        key.cycle_fingerprint,
        "optimizer.alternate",
        {"request_id": "alternate-action-plan"},
    )

    stages = SQLiteReplayStageStore(database)

    stages.begin(
        alternate_stage_key,
        owner,
        generation,
        now=NOW + timedelta(seconds=2),
    )

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operation_plans "
            "SET parent_stage_key = ? "
            "WHERE tenant_scope = ? AND parent_stage_key = ?",
            (
                alternate_stage_key.idempotency_key,
                key.tenant_scope,
                key.parent_stage_key,
            ),
        )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC verification failed",
    ):
        operations.verify_all()


def test_action_plan_hmac_rejects_plan_version_substitution(
    tmp_path: Path,
) -> None:
    database = tmp_path / "action-plan-hmac-version.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _create_action_plan(
        operations,
        key,
        owner,
        generation,
    )

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operation_plans "
            "SET plan_version = 3 "
            "WHERE tenant_scope = ? AND parent_stage_key = ?",
            (key.tenant_scope, key.parent_stage_key),
        )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="plan is malformed",
    ):
        operations.verify_all()


@pytest.mark.parametrize(
    ("tampering", "expected_error"),
    [
        ("delete", "HMAC metadata is required"),
        ("malformed", "integrity metadata is malformed"),
        ("unknown_key", "HMAC verification failed"),
    ],
)
def test_action_plan_hmac_rejects_invalid_metadata(
    tmp_path: Path,
    tampering: str,
    expected_error: str,
) -> None:
    database = tmp_path / f"action-plan-hmac-metadata-{tampering}.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _create_action_plan(
        operations,
        key,
        owner,
        generation,
    )

    with sqlite3.connect(database) as connection:
        if tampering == "delete":
            connection.execute(
                "UPDATE sh3_replay_operation_plans "
                "SET actions_integrity_metadata = NULL "
                "WHERE tenant_scope = ? AND parent_stage_key = ?",
                (key.tenant_scope, key.parent_stage_key),
            )

        elif tampering == "malformed":
            connection.execute(
                "UPDATE sh3_replay_operation_plans "
                "SET actions_integrity_metadata = ? "
                "WHERE tenant_scope = ? AND parent_stage_key = ?",
                (
                    "{malformed",
                    key.tenant_scope,
                    key.parent_stage_key,
                ),
            )

        elif tampering == "unknown_key":
            row = connection.execute(
                "SELECT actions_integrity_metadata "
                "FROM sh3_replay_operation_plans "
                "WHERE tenant_scope = ? AND parent_stage_key = ?",
                (key.tenant_scope, key.parent_stage_key),
            ).fetchone()

            assert row is not None
            metadata = json.loads(row[0])
            metadata["key_id"] = "unknown-operation-plan-key"

            connection.execute(
                "UPDATE sh3_replay_operation_plans "
                "SET actions_integrity_metadata = ? "
                "WHERE tenant_scope = ? AND parent_stage_key = ?",
                (
                    json.dumps(
                        metadata,
                        ensure_ascii=False,
                        allow_nan=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    key.tenant_scope,
                    key.parent_stage_key,
                ),
            )

        else:
            raise AssertionError(f"unknown tampering mode: {tampering}")

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match=expected_error,
    ):
        operations.verify_all()


def test_action_plan_hmac_rejects_wrong_key(
    tmp_path: Path,
) -> None:
    database = tmp_path / "action-plan-hmac-wrong-key.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _create_action_plan(
        operations,
        key,
        owner,
        generation,
    )

    keys.keys["operation-v1"] = b"x" * 32

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC verification failed",
    ):
        operations.verify_all()


def test_action_plan_provider_failure_leaves_plan_absent(
    tmp_path: Path,
) -> None:
    database = tmp_path / "action-plan-hmac-provider-failure.sqlite3"
    keys = _TestKeyProvider()

    _, key, owner, generation = _setup(database, keys)

    class FailingProvider:
        def authenticate(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
        ) -> IntegrityMetadata:
            raise RuntimeError("signing unavailable")

        def verify(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
            metadata: IntegrityMetadata,
        ) -> bool:
            return False

    operations = SQLiteReplayOperationStore(
        database,
        integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        integrity_provider=FailingProvider(),
    )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="plan authentication failed",
    ):
        _create_action_plan(
            operations,
            key,
            owner,
            generation,
        )

    assert operations.count_plans() == 0


def test_action_plan_provider_calls_are_outside_write_transactions(
    tmp_path: Path,
) -> None:
    database = tmp_path / "action-plan-hmac-no-lock.sqlite3"
    keys = _TestKeyProvider()
    delegate = _provider(keys)

    class LockCheckingProvider:
        calls = 0

        def _check_unlocked(self) -> None:
            self.calls += 1

            connection = sqlite3.connect(
                database,
                timeout=0.1,
                isolation_level=None,
            )

            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("ROLLBACK")
            finally:
                connection.close()

        def authenticate(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
        ) -> IntegrityMetadata:
            self._check_unlocked()
            return delegate.authenticate(context, payload)

        def verify(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
            metadata: IntegrityMetadata,
        ) -> bool:
            self._check_unlocked()
            return delegate.verify(context, payload, metadata)

    provider = LockCheckingProvider()

    _, key, owner, generation = _setup(database, keys)

    operations = SQLiteReplayOperationStore(
        database,
        integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        integrity_provider=provider,
    )

    created = _create_action_plan(
        operations,
        key,
        owner,
        generation,
    )

    assert created == ("reduce_context_depth",)

    restored = _create_action_plan(
        operations,
        key,
        owner,
        generation,
        now=NOW + timedelta(seconds=1),
    )

    assert restored == created
    assert provider.calls >= 2


def test_action_plan_generation_takeover_preserves_content_hmac(
    tmp_path: Path,
) -> None:
    database = tmp_path / "action-plan-hmac-generation-takeover.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    initial_time = NOW + timedelta(seconds=1)

    _create_action_plan(
        operations,
        key,
        owner,
        generation,
        now=initial_time,
    )

    with sqlite3.connect(database) as connection:
        before = connection.execute(
            "SELECT generation, owner_token, updated_at, "
            "actions_integrity_metadata "
            "FROM sh3_replay_operation_plans "
            "WHERE tenant_scope = ? AND parent_stage_key = ?",
            (key.tenant_scope, key.parent_stage_key),
        ).fetchone()

    assert before is not None
    assert before[0] == generation
    assert before[1] == owner

    original_metadata = before[3]

    claims = SQLiteReplayClaimStore(database)
    stages = SQLiteReplayStageStore(database)

    release_time = NOW + timedelta(seconds=5)

    assert claims.release(
        key.cycle_id,
        owner,
        generation,
        now=release_time,
    )

    takeover_time = NOW + timedelta(seconds=10)

    next_claim = claims.claim(
        key.cycle_id,
        key.cycle_fingerprint,
        lease_seconds=120.0,
        now=takeover_time,
    )

    assert next_claim.status is ReplayClaimStatus.CLAIMED
    assert next_claim.owner_token is not None
    assert next_claim.generation == generation + 1

    stage_key = ReplayStageKey.create(
        key.cycle_id,
        key.cycle_fingerprint,
        "optimizer.request",
        {"request_id": "operation-hmac"},
    )

    assert stage_key.idempotency_key == key.parent_stage_key

    stages.begin(
        stage_key,
        next_claim.owner_token,
        next_claim.generation,
        now=takeover_time,
    )

    reused = _create_action_plan(
        operations,
        key,
        next_claim.owner_token,
        next_claim.generation,
        now=takeover_time + timedelta(seconds=1),
    )

    assert reused == ("reduce_context_depth",)

    with sqlite3.connect(database) as connection:
        after = connection.execute(
            "SELECT generation, owner_token, updated_at, "
            "actions_integrity_metadata "
            "FROM sh3_replay_operation_plans "
            "WHERE tenant_scope = ? AND parent_stage_key = ?",
            (key.tenant_scope, key.parent_stage_key),
        ).fetchone()

    assert after is not None
    assert after[0] == next_claim.generation
    assert after[1] == next_claim.owner_token
    assert after[2] != before[2]

    # Immutable Plan content HMAC must survive ownership takeover.
    assert after[3] == original_metadata

    # The Operation remains claimed and is not counted.
    # Only the authenticated Action Plan is counted.
    assert operations.verify_all() == 1


def test_action_plan_concurrent_creation_is_idempotent(
    tmp_path: Path,
) -> None:
    database = tmp_path / "action-plan-hmac-concurrent.sqlite3"
    keys = _TestKeyProvider()
    delegate = _provider(keys)
    barrier = Barrier(2)

    class SynchronizingProvider:
        def __init__(self) -> None:
            self.authentication_calls = 0

        def authenticate(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
        ) -> IntegrityMetadata:
            self.authentication_calls += 1
            barrier.wait(timeout=10.0)
            return delegate.authenticate(context, payload)

        def verify(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
            metadata: IntegrityMetadata,
        ) -> bool:
            return delegate.verify(context, payload, metadata)

    provider = SynchronizingProvider()

    _, key, owner, generation = _setup(database, keys)

    operations = SQLiteReplayOperationStore(
        database,
        integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        integrity_provider=provider,
    )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = (
            executor.submit(
                _create_action_plan,
                operations,
                key,
                owner,
                generation,
                now=NOW + timedelta(seconds=1),
            ),
            executor.submit(
                _create_action_plan,
                operations,
                key,
                owner,
                generation,
                now=NOW + timedelta(seconds=1),
            ),
        )

        results = tuple(
            future.result(timeout=15.0)
            for future in futures
        )

    assert provider.authentication_calls == 2
    assert results == (
        ("reduce_context_depth",),
        ("reduce_context_depth",),
    )

    assert operations.count_plans() == 1
    assert operations.verify_all() == 1


def test_runtime_startup_verifies_action_plan_hmac(
    tmp_path: Path,
) -> None:
    database = tmp_path / "action-plan-hmac-runtime.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _complete(operations, key, owner, generation)

    _create_action_plan(
        operations,
        key,
        owner,
        generation,
        now=NOW + timedelta(seconds=2),
    )

    stores = create_persistent_replay_stores(
        database,
        operation_integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        operation_integrity_provider=_provider(keys),
    )

    assert stores.replay_operation_store is not None
    assert stores.replay_operation_store.verify_all() == 2

    forged_contracts = list(
        _plan_contracts(("reduce_context_depth",))
    )
    forged_contracts[0]["implementation_version"] = "8.8.8"

    forged_json = json.dumps(
        {
            "version": 2,
            "actions": forged_contracts,
        },
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )

    forged_integrity = (
        "sha256:"
        + hashlib.sha256(
            forged_json.encode("utf-8")
        ).hexdigest()
    )

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operation_plans "
            "SET actions_json = ?, actions_integrity = ? "
            "WHERE tenant_scope = ? AND parent_stage_key = ?",
            (
                forged_json,
                forged_integrity,
                key.tenant_scope,
                key.parent_stage_key,
            ),
        )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC verification failed",
    ):
        create_persistent_replay_stores(
            database,
            operation_integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
            operation_integrity_provider=_provider(keys),
        )


def test_action_plan_legacy_only_accepts_unsigned_plan(
    tmp_path: Path,
) -> None:
    database = tmp_path / "action-plan-hmac-legacy.sqlite3"
    keys = _TestKeyProvider()

    _, key, owner, generation = _setup(database, keys)

    legacy_store = SQLiteReplayOperationStore(
        database,
        integrity_mode=ReplayOperationIntegrityMode.LEGACY_ONLY,
    )

    created = _create_action_plan(
        legacy_store,
        key,
        owner,
        generation,
    )

    assert created == ("reduce_context_depth",)

    with sqlite3.connect(database) as connection:
        metadata = connection.execute(
            "SELECT actions_integrity_metadata "
            "FROM sh3_replay_operation_plans "
            "WHERE tenant_scope = ? AND parent_stage_key = ?",
            (key.tenant_scope, key.parent_stage_key),
        ).fetchone()

    assert metadata == (None,)

    assert legacy_store.verify_all() == 1

    hmac_required_store = SQLiteReplayOperationStore(
        database,
        integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_provider(keys),
    )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC metadata is required",
    ):
        hmac_required_store.verify_all()


def test_operation_hmac_rejects_operation_kind_substitution(
    tmp_path: Path,
) -> None:
    database = tmp_path / "operation-hmac-kind-substitution.sqlite3"
    keys = _TestKeyProvider()

    operations, action_key, owner, generation = _setup(database, keys)

    _complete(operations, action_key, owner, generation)

    alternate_action_key = ReplayOperationKey.create(
        idempotency_key="operation-hmac-kind-alternate-action",
        tenant_id=action_key.tenant_id,
        cycle_id=action_key.cycle_id,
        cycle_fingerprint=action_key.cycle_fingerprint,
        parent_stage_key=action_key.parent_stage_key,
        operation_kind=ReplayOperationKind.ACTION,
        operation_name=action_key.operation_name,
        ordinal=action_key.ordinal,
        input_payload={"context_depth": 4},
    )

    operations.begin(
        alternate_action_key,
        owner,
        generation,
        now=NOW + timedelta(seconds=2),
    )

    alternate_action = operations.complete(
        alternate_action_key,
        owner,
        generation,
        {
            "success": True,
            "changed": True,
            "context_depth": 4,
        },
        now=NOW + timedelta(seconds=3),
    )

    assert alternate_action.status is ReplayOperationStatus.COMPLETED

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operations "
            "SET operation_kind = ?, parent_operation_key = ? "
            "WHERE idempotency_key = ?",
            (
                ReplayOperationKind.ROLLBACK.value,
                alternate_action_key.idempotency_key,
                action_key.idempotency_key,
            ),
        )

    substituted_key = ReplayOperationKey.create(
        idempotency_key=action_key.idempotency_key,
        tenant_id=action_key.tenant_id,
        cycle_id=action_key.cycle_id,
        cycle_fingerprint=action_key.cycle_fingerprint,
        parent_stage_key=action_key.parent_stage_key,
        operation_kind=ReplayOperationKind.ROLLBACK,
        operation_name=action_key.operation_name,
        ordinal=action_key.ordinal,
        parent_operation_key=alternate_action_key.idempotency_key,
        input_payload={"context_depth": 6},
    )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC verification failed",
    ):
        operations.get(substituted_key)


def test_operation_concurrent_duplicate_completion_is_idempotent(
    tmp_path: Path,
) -> None:
    database = tmp_path / "operation-hmac-concurrent-completion.sqlite3"
    keys = _TestKeyProvider()
    delegate = _provider(keys)
    barrier = Barrier(2)

    class SynchronizingProvider:
        def __init__(self) -> None:
            self.authentication_calls = 0

        def authenticate(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
        ) -> IntegrityMetadata:
            self.authentication_calls += 1
            barrier.wait(timeout=10.0)

            return delegate.authenticate(context, payload)

        def verify(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
            metadata: IntegrityMetadata,
        ) -> bool:
            return delegate.verify(context, payload, metadata)

    provider = SynchronizingProvider()

    operations, key, owner, generation = _setup(database, keys)

    operations = SQLiteReplayOperationStore(
        database,
        integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        integrity_provider=provider,
    )

    result = {
        "success": True,
        "changed": True,
        "context_depth": 5,
    }

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = (
            executor.submit(
                operations.complete,
                key,
                owner,
                generation,
                result,
                now=NOW + timedelta(seconds=1),
            ),
            executor.submit(
                operations.complete,
                key,
                owner,
                generation,
                result,
                now=NOW + timedelta(seconds=1),
            ),
        )

        completed = tuple(
            future.result(timeout=15.0)
            for future in futures
        )

    assert provider.authentication_calls == 2

    for execution in completed:
        assert execution.status is ReplayOperationStatus.COMPLETED
        assert execution.result == result

    restored = operations.get(key)

    assert restored is not None
    assert restored.status is ReplayOperationStatus.COMPLETED
    assert restored.result == result
    assert operations.verify_all() == 1


def test_rollback_operation_hmac_rejects_parent_action_transplant(
    tmp_path: Path,
) -> None:
    database = tmp_path / "operation-hmac-rollback-parent-transplant.sqlite3"
    keys = _TestKeyProvider()

    operations, action_key, owner, generation = _setup(database, keys)

    _complete(operations, action_key, owner, generation)

    alternate_action_key = ReplayOperationKey.create(
        idempotency_key="operation-hmac-alternate-parent-action",
        tenant_id=action_key.tenant_id,
        cycle_id=action_key.cycle_id,
        cycle_fingerprint=action_key.cycle_fingerprint,
        parent_stage_key=action_key.parent_stage_key,
        operation_kind=ReplayOperationKind.ACTION,
        operation_name=action_key.operation_name,
        ordinal=action_key.ordinal,
        input_payload={"context_depth": 4},
    )

    operations.begin(
        alternate_action_key,
        owner,
        generation,
        now=NOW + timedelta(seconds=2),
    )

    alternate_action = operations.complete(
        alternate_action_key,
        owner,
        generation,
        {
            "success": True,
            "changed": True,
            "context_depth": 4,
        },
        now=NOW + timedelta(seconds=3),
    )

    assert alternate_action.status is ReplayOperationStatus.COMPLETED

    rollback_input = {
        "restore": {
            "context_depth": 6,
        },
    }

    rollback_key = ReplayOperationKey.create(
        idempotency_key="operation-hmac-rollback",
        tenant_id=action_key.tenant_id,
        cycle_id=action_key.cycle_id,
        cycle_fingerprint=action_key.cycle_fingerprint,
        parent_stage_key=action_key.parent_stage_key,
        operation_kind=ReplayOperationKind.ROLLBACK,
        operation_name=action_key.operation_name,
        ordinal=action_key.ordinal,
        parent_operation_key=action_key.idempotency_key,
        input_payload=rollback_input,
    )

    operations.begin(
        rollback_key,
        owner,
        generation,
        now=NOW + timedelta(seconds=4),
    )

    rollback = operations.complete(
        rollback_key,
        owner,
        generation,
        {
            "success": True,
            "rolled_back": True,
            "context_depth": 6,
        },
        now=NOW + timedelta(seconds=5),
    )

    assert rollback.status is ReplayOperationStatus.COMPLETED

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operations "
            "SET parent_operation_key = ? "
            "WHERE idempotency_key = ?",
            (
                alternate_action_key.idempotency_key,
                rollback_key.idempotency_key,
            ),
        )

    transplanted_rollback_key = ReplayOperationKey.create(
        idempotency_key=rollback_key.idempotency_key,
        tenant_id=rollback_key.tenant_id,
        cycle_id=rollback_key.cycle_id,
        cycle_fingerprint=rollback_key.cycle_fingerprint,
        parent_stage_key=rollback_key.parent_stage_key,
        operation_kind=ReplayOperationKind.ROLLBACK,
        operation_name=rollback_key.operation_name,
        ordinal=rollback_key.ordinal,
        parent_operation_key=alternate_action_key.idempotency_key,
        input_payload=rollback_input,
    )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC verification failed",
    ):
        operations.get(transplanted_rollback_key)


def test_runtime_startup_verifies_operation_hmac(
    tmp_path: Path,
) -> None:
    database = tmp_path / "operation-hmac-runtime.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)
    _complete(operations, key, owner, generation)

    stores = create_persistent_replay_stores(
        database,
        operation_integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
        operation_integrity_provider=_provider(keys),
    )

    assert stores.replay_operation_store is not None
    assert stores.replay_operation_store.verify_all() == 1

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operations "
            "SET result_integrity_metadata = NULL "
            "WHERE idempotency_key = ?",
            (key.idempotency_key,),
        )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC metadata is required",
    ):
        create_persistent_replay_stores(
            database,
            operation_integrity_mode=ReplayOperationIntegrityMode.HMAC_REQUIRED,
            operation_integrity_provider=_provider(keys),
        )


def test_operation_begin_rejects_tampered_completed_result(
    tmp_path: Path,
) -> None:
    database = tmp_path / "operation-hmac-begin-tamper.sqlite3"
    keys = _TestKeyProvider()

    operations, key, owner, generation = _setup(database, keys)

    _complete(operations, key, owner, generation)

    forged = '{"changed":false,"context_depth":1,"success":true}'
    digest = (
        "sha256:"
        + hashlib.sha256(forged.encode("utf-8")).hexdigest()
    )

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operations "
            "SET result_json = ?, result_integrity = ? "
            "WHERE idempotency_key = ?",
            (forged, digest, key.idempotency_key),
        )

    with pytest.raises(
        PersistentEvidenceIntegrityError,
        match="HMAC verification failed",
    ):
        operations.begin(
            key,
            owner,
            generation,
            now=NOW + timedelta(seconds=2),
        )
