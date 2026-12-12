from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum, unique
from os import PathLike
from types import MappingProxyType
from typing import Any

from infrastructure.security.integrity import (
    IntegrityContext,
    IntegrityMetadata,
    IntegrityProvider,
    parse_integrity_json,
)
from infrastructure.security.persistent_store import (
    PersistentEvidenceIntegrityError,
    ReplayClaimError,
    ReplayClaimOwnershipError,
    SQLiteReplayClaimStore,
    _canonical_json,
    _SQLiteDatabase,
    _text,
)
from infrastructure.security.replay_operation_integrity import (
    ReplayOperationIntegrityMode,
)

__all__ = [
    "ReplayOperationBusyError",
    "ReplayOperationConflictError",
    "ReplayOperationExecution",
    "ReplayOperationIntegrityMode",
    "ReplayOperationKey",
    "ReplayOperationKind",
    "ReplayOperationParentError",
    "ReplayOperationStatus",
    "SQLiteReplayOperationStore",
]


@unique
class ReplayOperationKind(StrEnum):
    ACTION = "action"
    ROLLBACK = "rollback"


@unique
class ReplayOperationStatus(StrEnum):
    CLAIMED = "claimed"
    COMPLETED = "completed"


class ReplayOperationBusyError(ReplayClaimError):
    """Raised when an operation is already claimed by the active generation."""


class ReplayOperationConflictError(ReplayClaimError):
    """Raised when an operation key is reused with different identity or result."""


class ReplayOperationParentError(ReplayClaimError):
    """Raised when an operation's parent stage or action is missing or invalid."""


def _operation_result_integrity(result_json: str) -> str:
    digest = hashlib.sha256(result_json.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _valid_sha256_fingerprint(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 71 or not value.startswith("sha256:"):
        return False
    digest = value[7:]
    return all(character in "0123456789abcdef" for character in digest)


@dataclass(frozen=True, slots=True)
class ReplayOperationKey:
    """Stable, tenant-scoped identity for one optimizer Action or Rollback.

    ``idempotency_key`` is supplied by the caller so P3-1's deterministic
    Action and Rollback key derivation remains authoritative. The input
    fingerprint is stored separately, allowing a reused key with different
    semantic input to be rejected rather than silently becoming a new key.
    ``parent_stage_key`` identifies the optimizer stage in the existing replay
    stage ledger. Rollbacks additionally identify their Action operation.
    """

    idempotency_key: str
    tenant_id: str | None
    cycle_id: str
    cycle_fingerprint: str
    parent_stage_key: str
    operation_kind: ReplayOperationKind
    operation_name: str
    ordinal: int
    input_fingerprint: str
    parent_operation_key: str | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("idempotency_key", self.idempotency_key),
            ("cycle_id", self.cycle_id),
            ("cycle_fingerprint", self.cycle_fingerprint),
            ("parent_stage_key", self.parent_stage_key),
            ("operation_name", self.operation_name),
        ):
            _text(name, value)
        if self.tenant_id is not None:
            _text("tenant_id", self.tenant_id)
        if not isinstance(self.operation_kind, ReplayOperationKind):
            raise TypeError("operation_kind must be ReplayOperationKind")
        if (
            isinstance(self.ordinal, bool)
            or not isinstance(self.ordinal, int)
            or self.ordinal < 0
        ):
            raise ValueError("ordinal must be a non-negative integer")
        if not _valid_sha256_fingerprint(self.input_fingerprint):
            raise ValueError("input_fingerprint must be a sha256 fingerprint")
        if self.operation_kind is ReplayOperationKind.ACTION:
            if self.parent_operation_key is not None:
                raise ValueError("Action operations must not have a parent operation key")
        else:
            _text("parent_operation_key", self.parent_operation_key)

    @property
    def tenant_scope(self) -> str:
        """Return the non-null SQLite namespace; empty text denotes global scope."""
        return self.tenant_id if self.tenant_id is not None else ""

    @classmethod
    def create(
        cls,
        *,
        idempotency_key: str,
        tenant_id: str | None,
        cycle_id: str,
        cycle_fingerprint: str,
        parent_stage_key: str,
        operation_kind: ReplayOperationKind,
        operation_name: str,
        ordinal: int,
        input_payload: Mapping[str, Any],
        parent_operation_key: str | None = None,
    ) -> ReplayOperationKey:
        if not isinstance(input_payload, Mapping):
            raise TypeError("input_payload must be a mapping")
        encoded = _canonical_json(input_payload)
        fingerprint = "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        return cls(
            idempotency_key=idempotency_key,
            tenant_id=tenant_id,
            cycle_id=cycle_id,
            cycle_fingerprint=cycle_fingerprint,
            parent_stage_key=parent_stage_key,
            operation_kind=operation_kind,
            operation_name=operation_name,
            ordinal=ordinal,
            input_fingerprint=fingerprint,
            parent_operation_key=parent_operation_key,
        )


@dataclass(frozen=True, slots=True)
class ReplayOperationExecution:
    key: ReplayOperationKey
    status: ReplayOperationStatus
    generation: int
    attempts: int
    owner_token: str | None
    result: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.key, ReplayOperationKey):
            raise TypeError("key must be ReplayOperationKey")
        if not isinstance(self.status, ReplayOperationStatus):
            raise TypeError("status must be ReplayOperationStatus")
        for name, value in (("generation", self.generation), ("attempts", self.attempts)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.status is ReplayOperationStatus.CLAIMED:
            _text("owner_token", self.owner_token)
            if self.result is not None:
                raise ValueError("claimed operation must not contain a result")
        else:
            if self.owner_token is not None:
                raise ValueError("completed operation must not retain an owner token")
            if not isinstance(self.result, Mapping):
                raise TypeError("completed operation result must be a mapping")
            object.__setattr__(self, "result", MappingProxyType(dict(self.result)))


def _decode_replay_operation_result(
    result_json: str,
    expected_integrity: str,
) -> Mapping[str, Any]:
    try:
        raw = json.loads(result_json)
        if not isinstance(raw, Mapping):
            raise TypeError("operation result must be a JSON object")
        canonical = _canonical_json(raw)
        if canonical != result_json:
            raise ValueError("operation result is not canonical JSON")
        if _operation_result_integrity(canonical) != expected_integrity:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation result integrity failed"
            )
        return MappingProxyType(dict(raw))
    except PersistentEvidenceIntegrityError:
        raise
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PersistentEvidenceIntegrityError(
            "persisted replay operation result is malformed"
        ) from exc


_ACTION_CONTRACT_FIELDS = (
    "name",
    "contract_id",
    "implementation_version",
    "rollback_version",
    "replay_policy",
)


def _normalize_action_contracts(
    actions: tuple[str, ...],
    action_contracts: tuple[Mapping[str, str], ...] | list[Mapping[str, str]],
) -> tuple[dict[str, str], ...]:
    if not isinstance(action_contracts, (tuple, list)):
        raise TypeError("action_contracts must be a list or tuple")
    if len(actions) != len(action_contracts):
        raise ValueError("action names and Action contracts must have equal lengths")
    normalized: list[dict[str, str]] = []
    for index, raw_contract in enumerate(action_contracts):
        if not isinstance(raw_contract, Mapping):
            raise TypeError(f"action_contracts[{index}] must be a mapping")
        if set(raw_contract) != set(_ACTION_CONTRACT_FIELDS):
            raise ValueError(f"action_contracts[{index}] has an invalid field set")
        contract = {
            field_name: _text(field_name, raw_contract[field_name])
            for field_name in _ACTION_CONTRACT_FIELDS
        }
        if contract["name"] != actions[index]:
            raise ValueError("Action contract name does not match the ordered Action plan")
        if contract["replay_policy"] not in {"reuse_result", "require_local_state"}:
            raise ValueError("Action contract replay_policy is unsupported")
        normalized.append(contract)
    return tuple(normalized)


def _decode_replay_operation_plan(
    actions_json: str,
    expected_integrity: str,
) -> tuple[dict[str, str], ...]:
    try:
        raw = json.loads(actions_json)
        if not isinstance(raw, Mapping):
            raise TypeError("operation plan must be a JSON object")
        canonical = _canonical_json(raw)
        if canonical != actions_json:
            raise ValueError("operation plan is not canonical JSON")
        if _operation_result_integrity(canonical) != expected_integrity:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation plan integrity failed"
            )
        version = raw.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version != 2:
            raise ValueError(
                "unsupported optimizer Action plan version; version 1 has no "
                "implementation compatibility metadata and requires explicit reconciliation"
            )
        actions = raw.get("actions")
        if not isinstance(actions, list):
            raise TypeError("operation plan actions must be a JSON array")
        action_names: list[str] = []
        for index, action in enumerate(actions):
            if not isinstance(action, Mapping):
                raise TypeError(f"operation plan action {index} must be an object")
            action_names.append(_text("name", action.get("name")))
        return _normalize_action_contracts(tuple(action_names), actions)
    except PersistentEvidenceIntegrityError:
        raise
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PersistentEvidenceIntegrityError(
            "persisted replay operation plan is malformed"
        ) from exc


class SQLiteReplayOperationStore(_SQLiteDatabase):
    """Durable tenant-scoped Action/Rollback ledger sharing the replay database.

    Every mutation is protected by ``BEGIN IMMEDIATE`` and the active parent
    Replay Claim. Operation generations are fenced by the parent claim
    generation; completed outcomes are reusable by later generations.
    """

    __slots__ = ("_integrity_mode", "_integrity_provider")

    def __init__(
        self,
        database_path: str | PathLike[str],
        *,
        timeout_seconds: float = 5.0,
        integrity_mode: ReplayOperationIntegrityMode = (
            ReplayOperationIntegrityMode.LEGACY_ONLY
        ),
        integrity_provider: IntegrityProvider | None = None,
    ) -> None:
        if not isinstance(integrity_mode, ReplayOperationIntegrityMode):
            raise TypeError(
                "integrity_mode must be ReplayOperationIntegrityMode"
            )

        if integrity_provider is not None and (
            not callable(getattr(integrity_provider, "authenticate", None))
            or not callable(getattr(integrity_provider, "verify", None))
        ):
            raise TypeError(
                "integrity_provider must implement authenticate and verify"
            )

        if (
            integrity_mode is ReplayOperationIntegrityMode.HMAC_REQUIRED
            and integrity_provider is None
        ):
            raise ValueError(
                "HMAC_REQUIRED Operation integrity requires an IntegrityProvider"
            )

        self._integrity_mode = integrity_mode
        self._integrity_provider = integrity_provider

        super().__init__(
            database_path,
            timeout_seconds=timeout_seconds,
        )

        with self._connection() as connection:
            required_tables = {
                "sh3_replay_claims",
                "sh3_replay_stage_executions",
            }

            present_tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }

            missing = required_tables - present_tables

            if missing:
                raise ValueError(
                    "SQLiteReplayOperationStore requires existing replay tables: "
                    + ", ".join(sorted(missing))
                )

            connection.execute("PRAGMA journal_mode = WAL")

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS sh3_replay_operations (
                    tenant_scope TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    cycle_id TEXT NOT NULL,
                    cycle_fingerprint TEXT NOT NULL,
                    parent_stage_key TEXT NOT NULL,
                    operation_kind TEXT NOT NULL
                        CHECK (operation_kind IN ('action', 'rollback')),
                    operation_name TEXT NOT NULL,
                    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
                    parent_operation_key TEXT,
                    input_fingerprint TEXT NOT NULL,
                    state TEXT NOT NULL
                        CHECK (state IN ('claimed', 'completed')),
                    generation INTEGER NOT NULL CHECK (generation >= 1),
                    attempts INTEGER NOT NULL CHECK (attempts >= 1),
                    owner_token TEXT,
                    result_json TEXT,
                    result_integrity TEXT,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (tenant_scope, idempotency_key),
                    FOREIGN KEY (cycle_id)
                        REFERENCES sh3_replay_claims(cycle_id),
                    FOREIGN KEY (parent_stage_key)
                        REFERENCES sh3_replay_stage_executions(idempotency_key),
                    FOREIGN KEY (tenant_scope, parent_operation_key)
                        REFERENCES sh3_replay_operations(
                            tenant_scope,
                            idempotency_key
                        ),
                    CHECK (
                        (operation_kind = 'action' AND parent_operation_key IS NULL)
                        OR
                        (operation_kind = 'rollback' AND parent_operation_key IS NOT NULL)
                    ),
                    CHECK (
                        (
                            state = 'claimed'
                            AND owner_token IS NOT NULL
                            AND result_json IS NULL
                            AND result_integrity IS NULL
                        )
                        OR
                        (
                            state = 'completed'
                            AND owner_token IS NULL
                            AND result_json IS NOT NULL
                            AND result_integrity IS NOT NULL
                        )
                    )
                )
                """
            )

            connection.execute(
                "CREATE INDEX IF NOT EXISTS sh3_replay_operations_cycle_state_idx "
                "ON sh3_replay_operations(cycle_id, state)"
            )

            connection.execute(
                "CREATE INDEX IF NOT EXISTS sh3_replay_operations_parent_stage_idx "
                "ON sh3_replay_operations("
                "parent_stage_key, operation_kind, ordinal)"
            )

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS sh3_replay_operation_plans (
                    tenant_scope TEXT NOT NULL,
                    parent_stage_key TEXT NOT NULL,
                    cycle_id TEXT NOT NULL,
                    cycle_fingerprint TEXT NOT NULL,
                    plan_version INTEGER NOT NULL CHECK (plan_version >= 1),
                    actions_json TEXT NOT NULL,
                    actions_integrity TEXT NOT NULL,
                    generation INTEGER NOT NULL CHECK (generation >= 1),
                    owner_token TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (tenant_scope, parent_stage_key),
                    FOREIGN KEY (cycle_id)
                        REFERENCES sh3_replay_claims(cycle_id),
                    FOREIGN KEY (parent_stage_key)
                        REFERENCES sh3_replay_stage_executions(idempotency_key)
                )
                """
            )

    @staticmethod
    def _validate_parent_owner(
        connection: sqlite3.Connection,
        key: ReplayOperationKey,
        owner_token: str,
        generation: int,
        current_time: float,
    ) -> None:
        row = connection.execute(
            "SELECT fingerprint, state, generation, owner_token, lease_expires_at "
            "FROM sh3_replay_claims WHERE cycle_id = ?",
            (key.cycle_id,),
        ).fetchone()
        if row is None:
            raise ReplayClaimOwnershipError(
                f"replay claim is missing for {key.cycle_id}"
            )
        fingerprint, state, stored_generation, stored_owner, lease = row
        if fingerprint != key.cycle_fingerprint:
            raise ReplayOperationConflictError(
                f"replay fingerprint conflicts for {key.cycle_id}"
            )
        if (
            state != "claimed"
            or stored_generation != generation
            or stored_owner != owner_token
        ):
            raise ReplayClaimOwnershipError(
                f"replay claim ownership was lost for {key.cycle_id}"
            )
        if lease is None or float(lease) <= current_time:
            raise ReplayClaimOwnershipError(
                f"replay claim lease expired for {key.cycle_id}"
            )

    @staticmethod
    def _validate_parent_stage(
        connection: sqlite3.Connection,
        key: ReplayOperationKey,
    ) -> tuple[str, int, str | None]:
        row = connection.execute(
            "SELECT cycle_id, cycle_fingerprint, state, generation, owner_token "
            "FROM sh3_replay_stage_executions WHERE idempotency_key = ?",
            (key.parent_stage_key,),
        ).fetchone()
        if row is None:
            raise ReplayOperationParentError(
                f"parent replay stage is missing: {key.parent_stage_key}"
            )
        if row[0] != key.cycle_id or row[1] != key.cycle_fingerprint:
            raise ReplayOperationConflictError(
                "operation does not match its parent replay stage"
            )
        if (
            row[2] not in {"claimed", "completed"}
            or isinstance(row[3], bool)
            or not isinstance(row[3], int)
            or row[3] < 1
        ):
            raise PersistentEvidenceIntegrityError(
                "persisted parent replay stage state is invalid"
            )
        stage_owner = row[4]
        if row[2] == ReplayOperationStatus.CLAIMED.value:
            if not isinstance(stage_owner, str) or not stage_owner.strip():
                raise PersistentEvidenceIntegrityError(
                    "claimed parent replay stage has no owner token"
                )
        elif stage_owner is not None:
            raise PersistentEvidenceIntegrityError(
                "completed parent replay stage retains an owner token"
            )
        return str(row[2]), int(row[3]), stage_owner

    @staticmethod
    def _validate_parent_operation(
        connection: sqlite3.Connection,
        key: ReplayOperationKey,
    ) -> None:
        if key.operation_kind is ReplayOperationKind.ACTION:
            return
        row = connection.execute(
            "SELECT operation_kind, operation_name, ordinal, cycle_id, "
            "cycle_fingerprint, parent_stage_key, state "
            "FROM sh3_replay_operations "
            "WHERE tenant_scope = ? AND idempotency_key = ?",
            (key.tenant_scope, key.parent_operation_key),
        ).fetchone()
        if row is None:
            raise ReplayOperationParentError(
                f"parent Action operation is missing: {key.parent_operation_key}"
            )
        if (
            row[0] != ReplayOperationKind.ACTION.value
            or row[1] != key.operation_name
            or row[2] != key.ordinal
            or row[3] != key.cycle_id
            or row[4] != key.cycle_fingerprint
            or row[5] != key.parent_stage_key
        ):
            raise ReplayOperationConflictError(
                "Rollback operation does not match its parent Action"
            )
        if row[6] != ReplayOperationStatus.COMPLETED.value:
            raise ReplayOperationParentError(
                "Rollback operation requires a completed parent Action"
            )

    @staticmethod
    def _execution_from_row(
        key: ReplayOperationKey,
        row: tuple[Any, ...],
    ) -> ReplayOperationExecution:
        (
            tenant_scope,
            idempotency_key,
            cycle_id,
            cycle_fingerprint,
            parent_stage_key,
            operation_kind,
            operation_name,
            ordinal,
            parent_operation_key,
            input_fingerprint,
            state,
            generation,
            attempts,
            owner_token,
            result_json,
            result_integrity,
            updated_at,
            result_integrity_metadata,
        ) = row

        try:
            stored_key = ReplayOperationKey(
                idempotency_key=idempotency_key,
                tenant_id=tenant_scope or None,
                cycle_id=cycle_id,
                cycle_fingerprint=cycle_fingerprint,
                parent_stage_key=parent_stage_key,
                operation_kind=ReplayOperationKind(operation_kind),
                operation_name=operation_name,
                ordinal=ordinal,
                input_fingerprint=input_fingerprint,
                parent_operation_key=parent_operation_key,
            )
        except (TypeError, ValueError) as exc:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation identity is malformed"
            ) from exc

        if stored_key != key:
            raise ReplayOperationConflictError(
                f"replay operation identity conflicts for {key.idempotency_key}"
            )

        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 1
            or isinstance(attempts, bool)
            or not isinstance(attempts, int)
            or attempts < 1
        ):
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation ownership metadata is invalid"
            )

        if (
            isinstance(updated_at, bool)
            or not isinstance(updated_at, (int, float))
            or not math.isfinite(float(updated_at))
        ):
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation timestamp is invalid"
            )

        if state == ReplayOperationStatus.CLAIMED.value:
            if (
                not isinstance(owner_token, str)
                or not owner_token.strip()
                or result_json is not None
                or result_integrity is not None
                or result_integrity_metadata is not None
            ):
                raise PersistentEvidenceIntegrityError(
                    "persisted claimed replay operation is inconsistent"
                )

            return ReplayOperationExecution(
                key=key,
                status=ReplayOperationStatus.CLAIMED,
                generation=generation,
                attempts=attempts,
                owner_token=owner_token,
            )

        if state == ReplayOperationStatus.COMPLETED.value:
            if (
                owner_token is not None
                or not isinstance(result_json, str)
                or not isinstance(result_integrity, str)
            ):
                raise PersistentEvidenceIntegrityError(
                    "persisted completed replay operation is inconsistent"
                )

            result = _decode_replay_operation_result(
                result_json,
                result_integrity,
            )

            return ReplayOperationExecution(
                key=key,
                status=ReplayOperationStatus.COMPLETED,
                generation=generation,
                attempts=attempts,
                owner_token=None,
                result=result,
            )

        raise PersistentEvidenceIntegrityError(
            f"unknown replay operation state: {state}"
        )

    @staticmethod
    def _select_operation(
        connection: sqlite3.Connection,
        key: ReplayOperationKey,
    ) -> tuple[Any, ...] | None:
        row = connection.execute(
            "SELECT tenant_scope, idempotency_key, cycle_id, cycle_fingerprint, "
            "parent_stage_key, operation_kind, operation_name, ordinal, "
            "parent_operation_key, input_fingerprint, state, generation, "
            "attempts, owner_token, result_json, result_integrity, "
            "updated_at, result_integrity_metadata "
            "FROM sh3_replay_operations "
            "WHERE tenant_scope = ? AND idempotency_key = ?",
            (key.tenant_scope, key.idempotency_key),
        ).fetchone()

        return None if row is None else tuple(row)

    @staticmethod
    def _integrity_context(
        key: ReplayOperationKey,
    ) -> IntegrityContext:
        return IntegrityContext(
            purpose="persistent-replay",
            record_kind="operation-execution",
            record_id=key.idempotency_key,
            tenant_id=key.tenant_id,
            cycle_id=key.cycle_id,
            parent_id=key.parent_stage_key,
        )

    @staticmethod
    def _integrity_payload(
        key: ReplayOperationKey,
        *,
        generation: int,
        attempts: int,
        result_json: str,
        result_integrity: str,
        updated_at: float,
    ) -> dict[str, object]:
        return {
            "contract_version": 1,
            "tenant_scope": key.tenant_scope,
            "idempotency_key": key.idempotency_key,
            "cycle_id": key.cycle_id,
            "cycle_fingerprint": key.cycle_fingerprint,
            "parent_stage_key": key.parent_stage_key,
            "operation_kind": key.operation_kind.value,
            "operation_name": key.operation_name,
            "ordinal": key.ordinal,
            "parent_operation_key": key.parent_operation_key,
            "input_fingerprint": key.input_fingerprint,
            "state": ReplayOperationStatus.COMPLETED.value,
            "generation": generation,
            "attempts": attempts,
            "result_json": result_json,
            "result_integrity": result_integrity,
            "updated_at": updated_at,
        }

    def _authenticate_result(
        self,
        key: ReplayOperationKey,
        *,
        generation: int,
        attempts: int,
        result_json: str,
        result_integrity: str,
        updated_at: float,
    ) -> str | None:
        if self._integrity_mode is ReplayOperationIntegrityMode.LEGACY_ONLY:
            return None

        provider = self._integrity_provider
        if provider is None:
            raise PersistentEvidenceIntegrityError(
                "Operation HMAC authentication has no provider configured"
            )

        payload = self._integrity_payload(
            key,
            generation=generation,
            attempts=attempts,
            result_json=result_json,
            result_integrity=result_integrity,
            updated_at=updated_at,
        )

        try:
            metadata = provider.authenticate(
                self._integrity_context(key),
                payload,
            )

            if not isinstance(metadata, IntegrityMetadata):
                raise TypeError(
                    "provider returned invalid IntegrityMetadata"
                )

            return json.dumps(
                metadata.to_dict(),
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except Exception as exc:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation result authentication failed"
            ) from exc

    def _verify_operation_integrity(
        self,
        key: ReplayOperationKey,
        row: tuple[Any, ...],
    ) -> None:
        metadata_json = row[17]

        if metadata_json is None:
            if (
                self._integrity_mode
                is ReplayOperationIntegrityMode.HMAC_REQUIRED
            ):
                raise PersistentEvidenceIntegrityError(
                    "persisted replay operation HMAC metadata is required"
                )
            return

        if not isinstance(metadata_json, str):
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation integrity metadata is malformed"
            )

        try:
            parsed = parse_integrity_json(metadata_json)

            if not isinstance(parsed, Mapping):
                raise TypeError(
                    "integrity metadata must be a JSON object"
                )

            canonical = json.dumps(
                parsed,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )

            if canonical != metadata_json:
                raise ValueError(
                    "integrity metadata is not canonical JSON"
                )

            metadata = IntegrityMetadata.from_dict(parsed)

        except Exception as exc:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation integrity metadata is malformed"
            ) from exc

        provider = self._integrity_provider
        if provider is None:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation HMAC metadata has no verifier configured"
            )

        payload = self._integrity_payload(
            key,
            generation=int(row[11]),
            attempts=int(row[12]),
            result_json=str(row[14]),
            result_integrity=str(row[15]),
            updated_at=float(row[16]),
        )

        try:
            verified = provider.verify(
                self._integrity_context(key),
                payload,
                metadata,
            )
        except Exception as exc:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation HMAC verification failed"
            ) from exc

        if verified is not True:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation HMAC verification failed"
            )

    @staticmethod
    def _select_action_plan(
        connection: sqlite3.Connection,
        *,
        tenant_scope: str,
        parent_stage_key: str,
    ) -> tuple[Any, ...] | None:
        row = connection.execute(
            "SELECT tenant_scope, parent_stage_key, cycle_id, "
            "cycle_fingerprint, plan_version, actions_json, "
            "actions_integrity, generation, owner_token, updated_at, "
            "actions_integrity_metadata "
            "FROM sh3_replay_operation_plans "
            "WHERE tenant_scope = ? AND parent_stage_key = ?",
            (tenant_scope, parent_stage_key),
        ).fetchone()

        return None if row is None else tuple(row)

    @staticmethod
    def _action_plan_integrity_context(
        *,
        tenant_id: str | None,
        cycle_id: str,
        parent_stage_key: str,
    ) -> IntegrityContext:
        return IntegrityContext(
            purpose="persistent-replay",
            record_kind="operation-plan",
            record_id=parent_stage_key,
            tenant_id=tenant_id,
            cycle_id=cycle_id,
            parent_id=parent_stage_key,
        )

    @staticmethod
    def _action_plan_integrity_payload(
        *,
        tenant_scope: str,
        parent_stage_key: str,
        cycle_id: str,
        cycle_fingerprint: str,
        plan_version: int,
        actions_json: str,
        actions_integrity: str,
    ) -> dict[str, object]:
        return {
            "contract_version": 1,
            "tenant_scope": tenant_scope,
            "parent_stage_key": parent_stage_key,
            "cycle_id": cycle_id,
            "cycle_fingerprint": cycle_fingerprint,
            "plan_version": plan_version,
            "actions_json": actions_json,
            "actions_integrity": actions_integrity,
        }

    def _authenticate_action_plan(
        self,
        *,
        tenant_scope: str,
        parent_stage_key: str,
        cycle_id: str,
        cycle_fingerprint: str,
        plan_version: int,
        actions_json: str,
        actions_integrity: str,
    ) -> str | None:
        if self._integrity_mode is ReplayOperationIntegrityMode.LEGACY_ONLY:
            return None

        provider = self._integrity_provider
        if provider is None:
            raise PersistentEvidenceIntegrityError(
                "Action Plan HMAC authentication has no provider configured"
            )

        tenant_id = tenant_scope or None

        context = self._action_plan_integrity_context(
            tenant_id=tenant_id,
            cycle_id=cycle_id,
            parent_stage_key=parent_stage_key,
        )
        payload = self._action_plan_integrity_payload(
            tenant_scope=tenant_scope,
            parent_stage_key=parent_stage_key,
            cycle_id=cycle_id,
            cycle_fingerprint=cycle_fingerprint,
            plan_version=plan_version,
            actions_json=actions_json,
            actions_integrity=actions_integrity,
        )

        try:
            metadata = provider.authenticate(context, payload)

            if not isinstance(metadata, IntegrityMetadata):
                raise TypeError(
                    "provider returned invalid IntegrityMetadata"
                )

            return json.dumps(
                metadata.to_dict(),
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except Exception as exc:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation plan authentication failed"
            ) from exc

    def _verify_action_plan_integrity(
        self,
        row: tuple[Any, ...],
    ) -> None:
        if len(row) != 11:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation plan row is malformed"
            )

        (
            tenant_scope,
            parent_stage_key,
            cycle_id,
            cycle_fingerprint,
            plan_version,
            actions_json,
            actions_integrity,
            generation,
            owner_token,
            updated_at,
            metadata_json,
        ) = row

        try:
            if not isinstance(tenant_scope, str):
                raise ValueError("tenant scope must be text")

            _text("parent_stage_key", parent_stage_key)
            _text("cycle_id", cycle_id)
            _text("cycle_fingerprint", cycle_fingerprint)
            _text("owner_token", owner_token)

            if (
                isinstance(plan_version, bool)
                or not isinstance(plan_version, int)
                or plan_version != 2
            ):
                raise ValueError("operation plan version is invalid")

            if (
                not isinstance(actions_json, str)
                or not isinstance(actions_integrity, str)
            ):
                raise ValueError("operation plan content is invalid")

            if (
                isinstance(generation, bool)
                or not isinstance(generation, int)
                or generation < 1
            ):
                raise ValueError("operation plan generation is invalid")

            if (
                isinstance(updated_at, bool)
                or not isinstance(updated_at, (int, float))
                or not math.isfinite(float(updated_at))
            ):
                raise ValueError("operation plan timestamp is invalid")

            _decode_replay_operation_plan(
                actions_json,
                actions_integrity,
            )

        except PersistentEvidenceIntegrityError:
            raise
        except Exception as exc:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation plan is malformed"
            ) from exc

        if metadata_json is None:
            if self._integrity_mode is ReplayOperationIntegrityMode.HMAC_REQUIRED:
                raise PersistentEvidenceIntegrityError(
                    "persisted replay operation plan HMAC metadata is required"
                )
            return

        if not isinstance(metadata_json, str):
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation plan integrity metadata is malformed"
            )

        try:
            parsed = parse_integrity_json(metadata_json)

            if not isinstance(parsed, Mapping):
                raise TypeError(
                    "integrity metadata must be a JSON object"
                )

            canonical = json.dumps(
                parsed,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )

            if canonical != metadata_json:
                raise ValueError(
                    "integrity metadata is not canonical JSON"
                )

            metadata = IntegrityMetadata.from_dict(parsed)

        except Exception as exc:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation plan integrity metadata is malformed"
            ) from exc

        provider = self._integrity_provider
        if provider is None:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation plan HMAC metadata "
                "has no verifier configured"
            )

        context = self._action_plan_integrity_context(
            tenant_id=tenant_scope or None,
            cycle_id=cycle_id,
            parent_stage_key=parent_stage_key,
        )
        payload = self._action_plan_integrity_payload(
            tenant_scope=tenant_scope,
            parent_stage_key=parent_stage_key,
            cycle_id=cycle_id,
            cycle_fingerprint=cycle_fingerprint,
            plan_version=plan_version,
            actions_json=actions_json,
            actions_integrity=actions_integrity,
        )

        try:
            verified = provider.verify(
                context,
                payload,
                metadata,
            )
        except Exception as exc:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation plan HMAC verification failed"
            ) from exc

        if verified is not True:
            raise PersistentEvidenceIntegrityError(
                "persisted replay operation plan HMAC verification failed"
            )

    @staticmethod
    def _validate_action_plan_parent(
        connection: sqlite3.Connection,
        *,
        cycle_id: str,
        cycle_fingerprint: str,
        parent_stage_key: str,
        owner_token: str,
        generation: int,
        current_time: float,
    ) -> None:
        claim = connection.execute(
            "SELECT fingerprint, state, generation, owner_token, "
            "lease_expires_at "
            "FROM sh3_replay_claims WHERE cycle_id = ?",
            (cycle_id,),
        ).fetchone()

        if claim is None:
            raise ReplayClaimOwnershipError(
                f"replay claim is missing for {cycle_id}"
            )

        if claim[0] != cycle_fingerprint:
            raise ReplayOperationConflictError(
                f"replay fingerprint conflicts for {cycle_id}"
            )

        if (
            claim[1] != "claimed"
            or claim[2] != generation
            or claim[3] != owner_token
            or claim[4] is None
            or float(claim[4]) <= current_time
        ):
            raise ReplayClaimOwnershipError(
                f"replay claim ownership was lost for {cycle_id}"
            )

        stage = connection.execute(
            "SELECT cycle_id, cycle_fingerprint, state, generation, "
            "owner_token "
            "FROM sh3_replay_stage_executions "
            "WHERE idempotency_key = ?",
            (parent_stage_key,),
        ).fetchone()

        if (
            stage is None
            or stage[0] != cycle_id
            or stage[1] != cycle_fingerprint
            or stage[2] != ReplayOperationStatus.CLAIMED.value
            or stage[3] != generation
            or stage[4] != owner_token
        ):
            raise ReplayClaimOwnershipError(
                "optimizer action plan requires the active parent "
                "Stage owner and generation"
            )

    def _revalidate_completed_snapshot(
        self,
        key: ReplayOperationKey,
        owner_token: str,
        generation: int,
        current_time: float,
        snapshot: tuple[Any, ...],
    ) -> ReplayOperationExecution:
        with self._connection() as connection:
            self._begin(connection)

            try:
                self._validate_parent_owner(
                    connection,
                    key,
                    owner_token,
                    generation,
                    current_time,
                )

                (
                    parent_stage_state,
                    parent_stage_generation,
                    parent_stage_owner,
                ) = self._validate_parent_stage(connection, key)

                self._validate_parent_operation(connection, key)

                if (
                    parent_stage_state
                    == ReplayOperationStatus.CLAIMED.value
                    and (
                        parent_stage_generation != generation
                        or parent_stage_owner != owner_token
                    )
                ):
                    raise ReplayClaimOwnershipError(
                        "completed operation reuse requires the active parent Stage owner"
                    )

                current = self._select_operation(connection, key)

                if current is None or current != snapshot:
                    raise ReplayClaimOwnershipError(
                        "replay operation changed during integrity verification: "
                        f"{key.idempotency_key}"
                    )

                execution = self._execution_from_row(key, current)

                if execution.status is not ReplayOperationStatus.COMPLETED:
                    raise ReplayClaimOwnershipError(
                        "replay operation is no longer completed: "
                        f"{key.idempotency_key}"
                    )

                self._commit(connection)
                return execution

            except Exception:
                self._rollback(connection)
                raise

    def verify_all(self) -> int:
        """Verify every persisted Operation result and Action Plan.

        All SQLite rows are materialized and the read connection is closed
        before any external integrity provider is invoked.

        Claimed Operations remain unsigned until completion. Completed
        Operations and every Action Plan are checked according to the
        configured legacy/HMAC policy.
        """
        with self._connection() as connection:
            operation_rows = tuple(
                tuple(row)
                for row in connection.execute(
                    "SELECT tenant_scope, idempotency_key, cycle_id, "
                    "cycle_fingerprint, parent_stage_key, operation_kind, "
                    "operation_name, ordinal, parent_operation_key, "
                    "input_fingerprint, state, generation, attempts, "
                    "owner_token, result_json, result_integrity, "
                    "updated_at, result_integrity_metadata "
                    "FROM sh3_replay_operations "
                    "ORDER BY tenant_scope, idempotency_key"
                ).fetchall()
            )

            action_plan_rows = tuple(
                tuple(row)
                for row in connection.execute(
                    "SELECT tenant_scope, parent_stage_key, cycle_id, "
                    "cycle_fingerprint, plan_version, actions_json, "
                    "actions_integrity, generation, owner_token, updated_at, "
                    "actions_integrity_metadata "
                    "FROM sh3_replay_operation_plans "
                    "ORDER BY tenant_scope, parent_stage_key"
                ).fetchall()
            )

        verified = 0

        for row in operation_rows:
            try:
                key = ReplayOperationKey(
                    idempotency_key=row[1],
                    tenant_id=row[0] or None,
                    cycle_id=row[2],
                    cycle_fingerprint=row[3],
                    parent_stage_key=row[4],
                    operation_kind=ReplayOperationKind(row[5]),
                    operation_name=row[6],
                    ordinal=row[7],
                    parent_operation_key=row[8],
                    input_fingerprint=row[9],
                )
            except (TypeError, ValueError) as exc:
                raise PersistentEvidenceIntegrityError(
                    "persisted replay operation identity is malformed"
                ) from exc

            execution = self._execution_from_row(key, row)

            if execution.status is ReplayOperationStatus.COMPLETED:
                self._verify_operation_integrity(key, row)
                verified += 1

        for row in action_plan_rows:
            self._verify_action_plan_integrity(row)
            verified += 1

        return verified

    def get(self, key: ReplayOperationKey) -> ReplayOperationExecution | None:
        """Return an Operation execution after validating persisted integrity."""
        if not isinstance(key, ReplayOperationKey):
            raise TypeError("key must be ReplayOperationKey")

        with self._connection() as connection:
            row = self._select_operation(connection, key)

        if row is None:
            return None

        execution = self._execution_from_row(key, row)

        if execution.status is ReplayOperationStatus.COMPLETED:
            self._verify_operation_integrity(key, row)

        return execution

    def begin(
        self,
        key: ReplayOperationKey,
        owner_token: str,
        generation: int,
        *,
        now: datetime | None = None,
    ) -> ReplayOperationExecution:
        if not isinstance(key, ReplayOperationKey):
            raise TypeError("key must be ReplayOperationKey")

        _text("owner_token", owner_token)

        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 1
        ):
            raise ValueError("generation must be a positive integer")

        current_time = SQLiteReplayClaimStore._now_timestamp(now)
        completed_snapshot: tuple[Any, ...] | None = None

        with self._connection() as connection:
            self._begin(connection)

            try:
                self._validate_parent_owner(
                    connection,
                    key,
                    owner_token,
                    generation,
                    current_time,
                )

                (
                    parent_stage_state,
                    parent_stage_generation,
                    parent_stage_owner,
                ) = self._validate_parent_stage(connection, key)

                self._validate_parent_operation(connection, key)

                row = self._select_operation(connection, key)

                if parent_stage_state == ReplayOperationStatus.COMPLETED.value:
                    if row is None:
                        raise ReplayOperationParentError(
                            "completed parent replay stage has no persisted operation"
                        )

                    completed = self._execution_from_row(key, row)

                    if completed.status is not ReplayOperationStatus.COMPLETED:
                        raise ReplayOperationParentError(
                            "completed parent replay stage contains an unfinished operation"
                        )

                    completed_snapshot = row
                    self._commit(connection)

                else:
                    if (
                        parent_stage_state
                        != ReplayOperationStatus.CLAIMED.value
                        or parent_stage_generation != generation
                        or parent_stage_owner != owner_token
                    ):
                        raise ReplayClaimOwnershipError(
                            "operation execution requires the active parent stage owner and generation"
                        )

                    if row is None:
                        connection.execute(
                            "INSERT INTO sh3_replay_operations "
                            "(tenant_scope, idempotency_key, cycle_id, "
                            "cycle_fingerprint, parent_stage_key, operation_kind, "
                            "operation_name, ordinal, parent_operation_key, "
                            "input_fingerprint, state, generation, attempts, "
                            "owner_token, result_json, result_integrity, updated_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                            "'claimed', ?, 1, ?, NULL, NULL, ?)",
                            (
                                key.tenant_scope,
                                key.idempotency_key,
                                key.cycle_id,
                                key.cycle_fingerprint,
                                key.parent_stage_key,
                                key.operation_kind.value,
                                key.operation_name,
                                key.ordinal,
                                key.parent_operation_key,
                                key.input_fingerprint,
                                generation,
                                owner_token,
                                current_time,
                            ),
                        )

                        self._commit(connection)

                        return ReplayOperationExecution(
                            key=key,
                            status=ReplayOperationStatus.CLAIMED,
                            generation=generation,
                            attempts=1,
                            owner_token=owner_token,
                        )

                    execution = self._execution_from_row(key, row)

                    if execution.status is ReplayOperationStatus.COMPLETED:
                        completed_snapshot = row
                        self._commit(connection)

                    elif (
                        execution.generation == generation
                        and execution.owner_token == owner_token
                    ):
                        raise ReplayOperationBusyError(
                            f"replay operation is already claimed: {key.idempotency_key}"
                        )

                    elif execution.generation >= generation:
                        raise ReplayClaimOwnershipError(
                            "replay operation generation is newer or conflicts: "
                            f"{key.idempotency_key}"
                        )

                    else:
                        next_attempts = execution.attempts + 1

                        cursor = connection.execute(
                            "UPDATE sh3_replay_operations "
                            "SET generation = ?, attempts = ?, "
                            "owner_token = ?, updated_at = ? "
                            "WHERE tenant_scope = ? AND idempotency_key = ? "
                            "AND state = 'claimed' "
                            "AND generation = ? AND owner_token = ?",
                            (
                                generation,
                                next_attempts,
                                owner_token,
                                current_time,
                                key.tenant_scope,
                                key.idempotency_key,
                                execution.generation,
                                execution.owner_token,
                            ),
                        )

                        if cursor.rowcount != 1:
                            raise ReplayClaimOwnershipError(
                                "replay operation takeover was lost: "
                                f"{key.idempotency_key}"
                            )

                        self._commit(connection)

                        return ReplayOperationExecution(
                            key=key,
                            status=ReplayOperationStatus.CLAIMED,
                            generation=generation,
                            attempts=next_attempts,
                            owner_token=owner_token,
                        )

            except Exception:
                self._rollback(connection)
                raise

        if completed_snapshot is None:
            raise PersistentEvidenceIntegrityError(
                "completed replay operation snapshot was not captured"
            )

        # Verify the completed result only after the SQLite connection closes.
        self._execution_from_row(key, completed_snapshot)
        self._verify_operation_integrity(key, completed_snapshot)

        # Revalidate ownership and the full operation snapshot after verification.
        revalidation_time = SQLiteReplayClaimStore._now_timestamp(now)

        return self._revalidate_completed_snapshot(
            key,
            owner_token,
            generation,
            revalidation_time,
            completed_snapshot,
        )

    def complete(
        self,
        key: ReplayOperationKey,
        owner_token: str,
        generation: int,
        result: Mapping[str, Any],
        *,
        now: datetime | None = None,
    ) -> ReplayOperationExecution:
        if not isinstance(key, ReplayOperationKey):
            raise TypeError("key must be ReplayOperationKey")

        _text("owner_token", owner_token)

        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 1
        ):
            raise ValueError("generation must be a positive integer")

        if not isinstance(result, Mapping):
            raise TypeError("result must be a mapping")

        result_json = _canonical_json(result)
        result_integrity = _operation_result_integrity(result_json)
        current_time = SQLiteReplayClaimStore._now_timestamp(now)

        snapshot: tuple[Any, ...] | None = None
        already_completed = False
        execution: ReplayOperationExecution

        # Phase 1: Read and validate a stable snapshot.
        # This is a deferred read transaction, not a write transaction.
        with self._connection() as connection:
            connection.execute("BEGIN")

            try:
                self._validate_parent_owner(
                    connection,
                    key,
                    owner_token,
                    generation,
                    current_time,
                )

                (
                    parent_stage_state,
                    parent_stage_generation,
                    parent_stage_owner,
                ) = self._validate_parent_stage(connection, key)

                self._validate_parent_operation(connection, key)

                row = self._select_operation(connection, key)

                if row is None:
                    raise ReplayClaimOwnershipError(
                        "replay operation claim is missing: "
                        f"{key.idempotency_key}"
                    )

                execution = self._execution_from_row(key, row)

                if parent_stage_state == ReplayOperationStatus.COMPLETED.value:
                    if execution.status is not ReplayOperationStatus.COMPLETED:
                        raise ReplayOperationParentError(
                            "completed parent replay stage contains an unfinished operation"
                        )

                elif (
                    parent_stage_state != ReplayOperationStatus.CLAIMED.value
                    or parent_stage_generation != generation
                    or parent_stage_owner != owner_token
                ):
                    raise ReplayClaimOwnershipError(
                        "operation completion requires the active parent stage owner and generation"
                    )

                if execution.status is ReplayOperationStatus.COMPLETED:
                    snapshot = row
                    already_completed = True

                else:
                    if (
                        execution.generation != generation
                        or execution.owner_token != owner_token
                    ):
                        raise ReplayClaimOwnershipError(
                            "replay operation ownership was lost: "
                            f"{key.idempotency_key}"
                        )

                    snapshot = row

                connection.execute("COMMIT")

            except Exception:
                self._rollback(connection)
                raise

        if snapshot is None:
            raise PersistentEvidenceIntegrityError(
                "replay operation snapshot was not captured"
            )

        # Phase 2: An idempotent retry verifies the stored HMAC outside SQLite.
        if already_completed:
            self._verify_operation_integrity(key, snapshot)

            if (
                snapshot[14] != result_json
                or snapshot[15] != result_integrity
            ):
                raise ReplayOperationConflictError(
                    "completed replay operation result conflicts: "
                    f"{key.idempotency_key}"
                )

            revalidation_time = SQLiteReplayClaimStore._now_timestamp(now)

            return self._revalidate_completed_snapshot(
                key,
                owner_token,
                generation,
                revalidation_time,
                snapshot,
            )

        # Phase 3: Authenticate outside every SQLite transaction.
        # The exact timestamp signed here is the timestamp persisted below.
        metadata_json = self._authenticate_result(
            key,
            generation=execution.generation,
            attempts=execution.attempts,
            result_json=result_json,
            result_integrity=result_integrity,
            updated_at=current_time,
        )
        validation_time = SQLiteReplayClaimStore._now_timestamp(now)

        # Phase 4: Revalidate and atomically publish the completed result.
        raced_snapshot: tuple[Any, ...] | None = None

        with self._connection() as connection:
            self._begin(connection)

            try:
                self._validate_parent_owner(
                    connection,
                    key,
                    owner_token,
                    generation,
                    validation_time,
                )

                (
                    parent_stage_state,
                    parent_stage_generation,
                    parent_stage_owner,
                ) = self._validate_parent_stage(connection, key)

                self._validate_parent_operation(connection, key)

                current = self._select_operation(connection, key)

                if current != snapshot:
                    if (
                        current is not None
                        and current[10] == ReplayOperationStatus.COMPLETED.value
                    ):
                        if (
                            current[14] != result_json
                            or current[15] != result_integrity
                        ):
                            raise ReplayOperationConflictError(
                                "completed replay operation result conflicts: "
                                f"{key.idempotency_key}"
                            )

                        # Another worker completed the same result first.
                        # Verify its metadata after closing this transaction.
                        raced_snapshot = current
                        self._commit(connection)

                    else:
                        raise ReplayClaimOwnershipError(
                            "replay operation changed before completion: "
                            f"{key.idempotency_key}"
                        )

                else:
                    if (
                        parent_stage_state != ReplayOperationStatus.CLAIMED.value
                        or parent_stage_generation != generation
                        or parent_stage_owner != owner_token
                    ):
                        raise ReplayClaimOwnershipError(
                            "operation completion requires the active parent stage owner and generation"
                        )

                    cursor = connection.execute(
                        "UPDATE sh3_replay_operations "
                        "SET state = 'completed', "
                        "owner_token = NULL, "
                        "result_json = ?, "
                        "result_integrity = ?, "
                        "updated_at = ?, "
                        "result_integrity_metadata = ? "
                        "WHERE tenant_scope = ? "
                        "AND idempotency_key = ? "
                        "AND state = 'claimed' "
                        "AND generation = ? "
                        "AND attempts = ? "
                        "AND owner_token = ? "
                        "AND updated_at = ?",
                        (
                            result_json,
                            result_integrity,
                            current_time,
                            metadata_json,
                            key.tenant_scope,
                            key.idempotency_key,
                            generation,
                            execution.attempts,
                            owner_token,
                            snapshot[16],
                        ),
                    )

                    if cursor.rowcount != 1:
                        raise ReplayClaimOwnershipError(
                            "replay operation completion was fenced: "
                            f"{key.idempotency_key}"
                        )

                    self._commit(connection)

            except Exception:
                self._rollback(connection)
                raise

        # Phase 5: Concurrent duplicate completion.
        # Never verify the other worker's metadata while holding SQLite locks.
        if raced_snapshot is not None:
            self._verify_operation_integrity(key, raced_snapshot)

            revalidation_time = SQLiteReplayClaimStore._now_timestamp(now)

            return self._revalidate_completed_snapshot(
                key,
                owner_token,
                generation,
                revalidation_time,
                raced_snapshot,
            )

        return ReplayOperationExecution(
            key=key,
            status=ReplayOperationStatus.COMPLETED,
            generation=generation,
            attempts=execution.attempts,
            owner_token=None,
            result=result,
        )

    def get_or_create_action_plan(
        self,
        *,
        tenant_id: str | None,
        cycle_id: str,
        cycle_fingerprint: str,
        parent_stage_key: str,
        owner_token: str,
        generation: int,
        actions: tuple[str, ...] | list[str],
        action_contracts: tuple[Mapping[str, str], ...] | list[Mapping[str, str]],
        registered_action_contracts: Mapping[str, Mapping[str, str]] | None = None,
        now: datetime | None = None,
    ) -> tuple[str, ...]:
        """Persist or reuse an authenticated immutable Action Plan.

        The immutable plan content is authenticated outside SQLite write
        transactions. Claim and Stage ownership, plus the complete persisted
        Plan snapshot, are revalidated transactionally before insert, takeover,
        or return. Generation, owner_token, and updated_at remain mutable
        ownership fields and are deliberately excluded from the HMAC payload.
        """
        if tenant_id is not None:
            _text("tenant_id", tenant_id)

        _text("cycle_id", cycle_id)
        _text("cycle_fingerprint", cycle_fingerprint)
        _text("parent_stage_key", parent_stage_key)
        _text("owner_token", owner_token)

        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 1
        ):
            raise ValueError("generation must be a positive integer")

        if not isinstance(actions, (tuple, list)):
            raise TypeError("actions must be a list or tuple")

        normalized_actions = tuple(
            _text("action", item)
            for item in actions
        )

        normalized_contracts = _normalize_action_contracts(
            normalized_actions,
            action_contracts,
        )

        normalized_registered_contracts: dict[str, dict[str, str]]

        if registered_action_contracts is None:
            normalized_registered_contracts = {
                contract["name"]: contract
                for contract in normalized_contracts
            }
        else:
            if not isinstance(registered_action_contracts, Mapping):
                raise TypeError(
                    "registered_action_contracts must be a mapping"
                )

            normalized_registered_contracts = {}

            for raw_name, raw_contract in registered_action_contracts.items():
                registered_name = _text(
                    "registered_action",
                    raw_name,
                )
                normalized_registered_contracts[registered_name] = (
                    _normalize_action_contracts(
                        (registered_name,),
                        (raw_contract,),
                    )[0]
                )

        encoded = _canonical_json(
            {
                "version": 2,
                "actions": list(normalized_contracts),
            }
        )

        integrity = _operation_result_integrity(encoded)
        tenant_scope = tenant_id if tenant_id is not None else ""
        current_time = SQLiteReplayClaimStore._now_timestamp(now)

        for _attempt in range(8):
            # Phase 1: capture a consistent read snapshot. BEGIN is deferred;
            # no SQLite write lock is held while the Provider is called.
            with self._connection() as connection:
                connection.execute("BEGIN")

                try:
                    self._validate_action_plan_parent(
                        connection,
                        cycle_id=cycle_id,
                        cycle_fingerprint=cycle_fingerprint,
                        parent_stage_key=parent_stage_key,
                        owner_token=owner_token,
                        generation=generation,
                        current_time=current_time,
                    )

                    snapshot = self._select_action_plan(
                        connection,
                        tenant_scope=tenant_scope,
                        parent_stage_key=parent_stage_key,
                    )

                    connection.execute("COMMIT")

                except Exception:
                    self._rollback(connection)
                    raise

            if snapshot is None:
                # New Plan: authenticate immutable content before entering
                # BEGIN IMMEDIATE. LEGACY_ONLY deliberately returns None.
                metadata_json = self._authenticate_action_plan(
                    tenant_scope=tenant_scope,
                    parent_stage_key=parent_stage_key,
                    cycle_id=cycle_id,
                    cycle_fingerprint=cycle_fingerprint,
                    plan_version=2,
                    actions_json=encoded,
                    actions_integrity=integrity,
                )

                result = normalized_actions
                stored_generation: int | None = None
                stored_owner: str | None = None

            else:
                # Existing Plan: validate SHA-256 and HMAC after the read
                # connection has been closed.
                self._verify_action_plan_integrity(snapshot)

                if (
                    snapshot[0] != tenant_scope
                    or snapshot[1] != parent_stage_key
                    or snapshot[2] != cycle_id
                    or snapshot[3] != cycle_fingerprint
                    or isinstance(snapshot[4], bool)
                    or not isinstance(snapshot[4], int)
                    or snapshot[4] != 2
                ):
                    raise ReplayOperationConflictError(
                        "optimizer action plan identity or version conflicts"
                    )

                stored_contracts = _decode_replay_operation_plan(
                    snapshot[5],
                    snapshot[6],
                )

                for stored_contract in stored_contracts:
                    registered_contract = normalized_registered_contracts.get(
                        stored_contract["name"]
                    )

                    if registered_contract is None:
                        raise ReplayOperationConflictError(
                            "persisted optimizer Action is no longer registered: "
                            + stored_contract["name"]
                        )

                    if registered_contract != stored_contract:
                        raise ReplayOperationConflictError(
                            "persisted optimizer Action plan is incompatible "
                            "with the registered Action contracts"
                        )

                result = tuple(
                    contract["name"]
                    for contract in stored_contracts
                )

                stored_generation = snapshot[7]
                stored_owner = snapshot[8]

                if (
                    isinstance(stored_generation, bool)
                    or not isinstance(stored_generation, int)
                    or stored_generation < 1
                ):
                    raise PersistentEvidenceIntegrityError(
                        "persisted optimizer action plan generation is invalid"
                    )

                if not isinstance(stored_owner, str) or not stored_owner.strip():
                    raise PersistentEvidenceIntegrityError(
                        "persisted optimizer action plan owner is invalid"
                    )

                if stored_generation > generation:
                    raise ReplayClaimOwnershipError(
                        "optimizer action plan is owned by a newer generation"
                    )

                if (
                    stored_generation == generation
                    and stored_owner != owner_token
                ):
                    raise ReplayClaimOwnershipError(
                        "optimizer action plan is owned by another worker"
                    )

                metadata_json = snapshot[10]

            # Phase 2: revalidate the owner and exact Plan snapshot under
            # BEGIN IMMEDIATE. No Provider method is called in this block.
            retry = False

            with self._connection() as connection:
                self._begin(connection)

                try:
                    self._validate_action_plan_parent(
                        connection,
                        cycle_id=cycle_id,
                        cycle_fingerprint=cycle_fingerprint,
                        parent_stage_key=parent_stage_key,
                        owner_token=owner_token,
                        generation=generation,
                        current_time=current_time,
                    )

                    current = self._select_action_plan(
                        connection,
                        tenant_scope=tenant_scope,
                        parent_stage_key=parent_stage_key,
                    )

                    if current != snapshot:
                        # Another worker changed or created the Plan while
                        # Provider I/O was running. Retry from a fresh snapshot.
                        self._rollback(connection)
                        retry = True

                    elif snapshot is None:
                        connection.execute(
                            "INSERT INTO sh3_replay_operation_plans "
                            "(tenant_scope, parent_stage_key, cycle_id, "
                            "cycle_fingerprint, plan_version, actions_json, "
                            "actions_integrity, generation, owner_token, "
                            "updated_at, actions_integrity_metadata) "
                            "VALUES (?, ?, ?, ?, 2, ?, ?, ?, ?, ?, ?)",
                            (
                                tenant_scope,
                                parent_stage_key,
                                cycle_id,
                                cycle_fingerprint,
                                encoded,
                                integrity,
                                generation,
                                owner_token,
                                current_time,
                                metadata_json,
                            ),
                        )

                        self._commit(connection)
                        return result

                    else:
                        assert stored_generation is not None
                        assert stored_owner is not None

                        if stored_generation < generation:
                            cursor = connection.execute(
                                "UPDATE sh3_replay_operation_plans "
                                "SET generation = ?, owner_token = ?, "
                                "updated_at = ? "
                                "WHERE tenant_scope = ? "
                                "AND parent_stage_key = ? "
                                "AND generation = ? "
                                "AND owner_token = ?",
                                (
                                    generation,
                                    owner_token,
                                    current_time,
                                    tenant_scope,
                                    parent_stage_key,
                                    stored_generation,
                                    stored_owner,
                                ),
                            )

                            if cursor.rowcount != 1:
                                raise ReplayClaimOwnershipError(
                                    "optimizer action plan ownership takeover "
                                    "was lost"
                                )

                        # Existing HMAC metadata is intentionally preserved.
                        # Only mutable ownership fields can change.
                        self._commit(connection)
                        return result

                except Exception:
                    self._rollback(connection)
                    raise

            if retry:
                continue

        raise ReplayClaimOwnershipError(
            "optimizer action plan changed repeatedly during "
            "integrity verification"
        )

    def count_plans(self, *, cycle_id: str | None = None) -> int:
        if cycle_id is not None:
            _text("cycle_id", cycle_id)
        with self._connection() as connection:
            if cycle_id is None:
                row = connection.execute(
                    "SELECT COUNT(*) FROM sh3_replay_operation_plans"
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT COUNT(*) FROM sh3_replay_operation_plans WHERE cycle_id = ?",
                    (cycle_id,),
                ).fetchone()
        return int(row[0])

    def count(self, *, cycle_id: str | None = None) -> int:
        if cycle_id is not None:
            _text("cycle_id", cycle_id)
        with self._connection() as connection:
            if cycle_id is None:
                row = connection.execute(
                    "SELECT COUNT(*) FROM sh3_replay_operations"
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT COUNT(*) FROM sh3_replay_operations WHERE cycle_id = ?",
                    (cycle_id,),
                ).fetchone()
        return int(row[0])
