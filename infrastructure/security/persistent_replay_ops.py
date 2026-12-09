from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path

from foundation.utils.hash import short_id
from infrastructure.security import EvidenceRecord
from infrastructure.security.integrity import (
    IntegrityMetadata,
    parse_integrity_json,
)
from infrastructure.security.persistent_operation_store import (
    ReplayOperationKey,
    ReplayOperationKind,
    ReplayOperationStatus,
    _decode_replay_operation_plan,
    _decode_replay_operation_result,
)
from infrastructure.security.persistent_schema import (
    CURRENT_SCHEMA_VERSION,
    PersistentSchemaError,
    read_schema_version,
    validate_schema_v1_objects,
    validate_schema_v2_objects,
    validate_schema_v3_objects,
    validate_schema_v4_objects,
)
from infrastructure.security.persistent_store import ReplayStageKey

__all__ = [
    "DatabaseReadinessReport",
    "PendingEvidenceReconciliation",
    "PersistentReplayReadinessError",
    "backup_database",
    "check_database",
    "main",
    "restore_database",
]

_EVIDENCE_TABLE = "sh3_evidence_records"
_CLAIM_TABLE = "sh3_replay_claims"
_EVIDENCE_COLUMNS_V1 = {"evidence_id", "record_json", "integrity", "created_at"}
_EVIDENCE_COLUMNS_V2 = _EVIDENCE_COLUMNS_V1 | {"integrity_metadata"}
_CLAIM_COLUMNS = {
    "cycle_id",
    "fingerprint",
    "state",
    "generation",
    "attempts",
    "owner_token",
    "lease_expires_at",
    "evidence_id",
    "updated_at",
}
_CLAIM_STATES = {"claimed", "completed", "released"}
_STAGE_TABLE = "sh3_replay_stage_executions"
_STAGE_COLUMNS = {
    "idempotency_key",
    "cycle_id",
    "cycle_fingerprint",
    "stage_name",
    "input_fingerprint",
    "state",
    "generation",
    "attempts",
    "owner_token",
    "result_json",
    "result_integrity",
    "updated_at",
}
_STAGE_COLUMNS_V3 = _STAGE_COLUMNS | {"result_integrity_metadata"}
_OPERATION_PLAN_TABLE = "sh3_replay_operation_plans"
_OPERATION_PLAN_COLUMNS = {
    "tenant_scope",
    "parent_stage_key",
    "cycle_id",
    "cycle_fingerprint",
    "plan_version",
    "actions_json",
    "actions_integrity",
    "generation",
    "owner_token",
    "updated_at",
}
_OPERATION_TABLE = "sh3_replay_operations"
_OPERATION_COLUMNS = {
    "tenant_scope",
    "idempotency_key",
    "cycle_id",
    "cycle_fingerprint",
    "parent_stage_key",
    "operation_kind",
    "operation_name",
    "ordinal",
    "parent_operation_key",
    "input_fingerprint",
    "state",
    "generation",
    "attempts",
    "owner_token",
    "result_json",
    "result_integrity",
    "updated_at",
}
_DEFAULT_TIMEOUT_SECONDS = 5.0
_EXIT_PENDING_RECONCILIATION_POLICY_GATE = 2
_EXIT_EXPIRED_CLAIM_POLICY_GATE = 3


class PersistentReplayReadinessError(RuntimeError):
    """Raised when a persistent replay database fails an operational check."""


@dataclass(frozen=True, slots=True)
class PendingEvidenceReconciliation:
    """Minimal read-only details for a terminal-evidence/claim finalize gap."""

    cycle_id: str = field(repr=False)
    claim_state: str
    generation: int
    attempts: int
    evidence_id: str
    lease_expires_at: float | None
    lease_expired: bool | None

    def __post_init__(self) -> None:
        if not isinstance(self.cycle_id, str) or not self.cycle_id.strip():
            raise ValueError("cycle_id must not be empty")
        if not isinstance(self.claim_state, str) or self.claim_state not in {
            "claimed",
            "released",
        }:
            raise ValueError("claim_state must be claimed or released")
        if (
            isinstance(self.generation, bool)
            or not isinstance(self.generation, int)
            or self.generation < 1
        ):
            raise ValueError("generation must be a positive integer")
        if (
            isinstance(self.attempts, bool)
            or not isinstance(self.attempts, int)
            or self.attempts < 0
        ):
            raise ValueError("attempts must be a non-negative integer")
        if not isinstance(self.evidence_id, str) or not self.evidence_id.strip():
            raise ValueError("evidence_id must not be empty")
        if self.claim_state == "claimed":
            lease_expiry = self.lease_expires_at
            if (
                isinstance(lease_expiry, bool)
                or not isinstance(lease_expiry, (int, float))
                or not math.isfinite(float(lease_expiry))
                or not isinstance(self.lease_expired, bool)
            ):
                raise ValueError("claimed detail requires lease information")
            object.__setattr__(self, "lease_expires_at", float(lease_expiry))
        elif self.lease_expires_at is not None or self.lease_expired is not None:
            raise ValueError("released detail cannot contain lease information")


@dataclass(frozen=True, slots=True)
class DatabaseReadinessReport:
    database_path: Path
    sqlite_version: str
    journal_mode: str
    evidence_count: int
    replay_claim_count: int
    expired_claim_count: int
    pending_evidence_reconciliation_count: int = 0
    pending_evidence_reconciliations: tuple[PendingEvidenceReconciliation, ...] = field(default=(), repr=False)
    replay_stage_execution_count: int = 0
    replay_operation_execution_count: int = 0
    replay_operation_plan_count: int = 0
    schema_version: int = 0


def _timeout(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("timeout_seconds must be a real number")
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout_seconds must be finite and greater than zero")
    return float(value)


def _existing_database(path_value: str | os.PathLike[str]) -> Path:
    path = Path(path_value).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"SQLite database file does not exist: {path}")
    return path


@contextmanager
def _readonly_connection(
    path: Path,
    *,
    timeout_seconds: float,
) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(
        f"{path.as_uri()}?mode=ro",
        uri=True,
        timeout=timeout_seconds,
        isolation_level=None,
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {int(timeout_seconds * 1000)}")
        yield connection
    finally:
        active_exception = sys.exc_info()[1]
        try:
            connection.close()
        except Exception as exc:
            if active_exception is not None:
                active_exception.add_note(
                    "read-only source connection cleanup failed; "
                    f"{type(exc).__name__}: {exc}"
                )
            else:
                raise


def _require_columns(
    connection: sqlite3.Connection,
    table: str,
    required: set[str],
    *,
    primary_key: str,
    not_null: set[str],
) -> None:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    actual = {str(row["name"]): row for row in rows}
    if not required.issubset(actual):
        missing = ", ".join(sorted(required - set(actual)))
        raise PersistentReplayReadinessError(
            f"database schema is missing required columns in {table}: {missing}"
        )

    primary_keys = tuple(
        str(row["name"])
        for row in sorted(rows, key=lambda item: int(item["pk"]))
        if int(row["pk"]) > 0
    )
    if primary_keys != (primary_key,):
        raise PersistentReplayReadinessError(
            f"database table {table} must use {primary_key} as its sole primary key"
        )

    nullable = sorted(
        column
        for column in not_null
        if not bool(actual[column]["notnull"])
    )
    if nullable:
        raise PersistentReplayReadinessError(
            f"database schema requires NOT NULL columns in {table}: "
            + ", ".join(nullable)
        )



def _require_replay_claim_state_schema(connection: sqlite3.Connection) -> None:
    table_row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (_CLAIM_TABLE,),
    ).fetchone()
    table_sql = "" if table_row is None or table_row[0] is None else str(table_row[0])
    normalized_sql = "".join(table_sql.lower().split())
    required_check = "statetextnotnullcheck(statein('claimed','completed','released'))"
    if required_check not in normalized_sql:
        raise PersistentReplayReadinessError(
            "database table sh3_replay_claims does not enforce the required replay claim states"
        )

    index_rows = connection.execute(
        "PRAGMA index_list(sh3_replay_claims)"
    ).fetchall()
    index_row = next(
        (
            row
            for row in index_rows
            if str(row["name"]) == "sh3_replay_claims_state_idx"
        ),
        None,
    )
    if index_row is None:
        raise PersistentReplayReadinessError(
            "database is missing required index sh3_replay_claims_state_idx"
        )
    if bool(index_row["unique"]) or bool(index_row["partial"]):
        raise PersistentReplayReadinessError(
            "index sh3_replay_claims_state_idx must be non-unique and non-partial"
        )

    index_columns = tuple(
        str(row["name"])
        for row in connection.execute(
            "PRAGMA index_info(sh3_replay_claims_state_idx)"
        ).fetchall()
    )
    if index_columns != ("state", "lease_expires_at"):
        raise PersistentReplayReadinessError(
            "index sh3_replay_claims_state_idx must use ordered columns "
            "(state, lease_expires_at)"
        )


def _required_text(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value

def _validate_terminal_evidence_link(
    cycle_id: str,
    evidence_id: str,
    evidence_links: Mapping[str, tuple[str, str, object, str, object]],
    *,
    claim_state: str,
) -> None:
    evidence_link = evidence_links.get(evidence_id)
    if evidence_link is None:
        raise PersistentReplayReadinessError(
            f"{claim_state} replay claim references missing evidence: {cycle_id}"
        )
    (
        evidence_kind,
        evidence_source,
        evidence_cycle_id,
        evidence_subject_id,
        evidence_result_id,
    ) = evidence_link
    if (
        evidence_kind != "learning.closed_loop"
        or evidence_source != "kernel.learning_feedback_loop"
    ):
        raise PersistentReplayReadinessError(
            f"{claim_state} replay claim does not reference terminal "
            f"closed-loop evidence: {cycle_id}"
        )
    if evidence_cycle_id != cycle_id:
        raise PersistentReplayReadinessError(
            f"{claim_state} replay claim evidence cycle identity "
            f"mismatch: {cycle_id}"
        )
    if evidence_id != short_id(cycle_id, prefix="learning-closed-loop:"):
        raise PersistentReplayReadinessError(
            f"{claim_state} replay claim evidence identifier is not "
            f"canonical for cycle: {cycle_id}"
        )
    if (
        not isinstance(evidence_result_id, str)
        or not evidence_result_id.strip()
        or evidence_subject_id != evidence_result_id
    ):
        raise PersistentReplayReadinessError(
            f"{claim_state} replay claim evidence result identity "
            f"mismatch: {cycle_id}"
        )


def _validate_claim(row: sqlite3.Row, now: float) -> bool:
    cycle_id = row["cycle_id"]
    fingerprint = row["fingerprint"]
    state = row["state"]
    generation = row["generation"]
    attempts = row["attempts"]
    owner_token = row["owner_token"]
    lease_expires_at = row["lease_expires_at"]
    evidence_id = row["evidence_id"]

    if not isinstance(cycle_id, str) or not cycle_id.strip():
        raise PersistentReplayReadinessError("replay claim has an empty cycle_id")
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        raise PersistentReplayReadinessError(
            f"replay claim has an empty fingerprint: {cycle_id}"
        )
    if state not in _CLAIM_STATES:
        raise PersistentReplayReadinessError(
            f"replay claim has an unknown state: {cycle_id}"
        )
    if not isinstance(generation, int) or generation < 1:
        raise PersistentReplayReadinessError(
            f"replay claim has an invalid generation: {cycle_id}"
        )
    if not isinstance(attempts, int) or attempts < 0:
        raise PersistentReplayReadinessError(
            f"replay claim has an invalid attempt count: {cycle_id}"
        )

    if state == "claimed":
        if not isinstance(owner_token, str) or not owner_token.strip():
            raise PersistentReplayReadinessError(
                f"claimed replay has no owner token: {cycle_id}"
            )
        if (
            not isinstance(lease_expires_at, (int, float))
            or isinstance(lease_expires_at, bool)
            or not math.isfinite(float(lease_expires_at))
        ):
            raise PersistentReplayReadinessError(
                f"claimed replay has an invalid lease expiry: {cycle_id}"
            )
        if evidence_id is not None:
            raise PersistentReplayReadinessError(
                f"claimed replay unexpectedly references terminal evidence: {cycle_id}"
            )
        return float(lease_expires_at) <= now

    if owner_token is not None or lease_expires_at is not None:
        raise PersistentReplayReadinessError(
            f"non-claimed replay retains active lease ownership: {cycle_id}"
        )
    if state == "completed" and (
        not isinstance(evidence_id, str) or not evidence_id.strip()
    ):
        raise PersistentReplayReadinessError(
            f"completed replay has no terminal evidence identifier: {cycle_id}"
        )
    if state == "released" and evidence_id is not None:
        raise PersistentReplayReadinessError(
            f"released replay unexpectedly references terminal evidence: {cycle_id}"
        )
    return False


def _require_replay_stage_parent_foreign_key(
    connection: sqlite3.Connection,
) -> None:
    rows = connection.execute(
        "PRAGMA foreign_key_list(sh3_replay_stage_executions)"
    ).fetchall()

    matching = [
        row
        for row in rows
        if str(row["table"]) == _CLAIM_TABLE
        and str(row["from"]) == "cycle_id"
        and str(row["to"]) == "cycle_id"
    ]

    if len(matching) != 1:
        raise PersistentReplayReadinessError(
            "stage execution table must define exactly one "
            "cycle_id foreign key to sh3_replay_claims(cycle_id)"
        )


def _require_replay_stage_state_schema(
    connection: sqlite3.Connection,
) -> None:
    table_row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (_STAGE_TABLE,),
    ).fetchone()
    table_sql = "" if table_row is None or table_row[0] is None else str(table_row[0])
    normalized_sql = "".join(table_sql.lower().split())
    required_check = "statetextnotnullcheck(statein('claimed','completed'))"
    if required_check not in normalized_sql:
        raise PersistentReplayReadinessError(
            "database table sh3_replay_stage_executions does not enforce "
            "the required stage states"
        )

    index_rows = connection.execute(
        "PRAGMA index_list(sh3_replay_stage_executions)"
    ).fetchall()
    index_row = next(
        (
            row
            for row in index_rows
            if str(row["name"]) == "sh3_replay_stage_cycle_state_idx"
        ),
        None,
    )
    if index_row is None:
        raise PersistentReplayReadinessError(
            "database is missing required index "
            "sh3_replay_stage_cycle_state_idx"
        )
    if bool(index_row["unique"]) or bool(index_row["partial"]):
        raise PersistentReplayReadinessError(
            "stage cycle/state index must be non-unique and non-partial"
        )

    index_columns = tuple(
        str(row["name"])
        for row in connection.execute(
            "PRAGMA index_info(sh3_replay_stage_cycle_state_idx)"
        ).fetchall()
    )
    if index_columns != ("cycle_id", "state"):
        raise PersistentReplayReadinessError(
            "stage cycle/state index must use ordered columns "
            "(cycle_id, state)"
        )


def _validate_replay_stage_rows(
    connection: sqlite3.Connection,
    *,
    schema_version: int,
) -> int:
    has_metadata = schema_version >= 3
    selected = (
        "idempotency_key, cycle_id, cycle_fingerprint, stage_name, "
        "input_fingerprint, state, generation, attempts, owner_token, "
        "result_json, result_integrity, updated_at"
        + (", result_integrity_metadata" if has_metadata else "")
    )
    rows = connection.execute(
        f"SELECT {selected} FROM sh3_replay_stage_executions ORDER BY idempotency_key"
    ).fetchall()
    count = 0
    for row in rows:
        try:
            idempotency_key = _required_text("idempotency_key", row["idempotency_key"])
            cycle_id = _required_text("cycle_id", row["cycle_id"])
            cycle_fingerprint = _required_text(
                "cycle_fingerprint", row["cycle_fingerprint"]
            )
            stage_name = _required_text("stage_name", row["stage_name"])
            input_fingerprint = _required_text(
                "input_fingerprint", row["input_fingerprint"]
            )
            state = _required_text("state", row["state"])
            generation = row["generation"]
            attempts = row["attempts"]
            updated_at = row["updated_at"]
            metadata_json = row["result_integrity_metadata"] if has_metadata else None
            if (
                isinstance(generation, bool)
                or not isinstance(generation, int)
                or generation < 1
                or isinstance(attempts, bool)
                or not isinstance(attempts, int)
                or attempts < 1
            ):
                raise ValueError("stage generation or attempts is invalid")
            if (
                isinstance(updated_at, bool)
                or not isinstance(updated_at, (int, float))
                or not math.isfinite(float(updated_at))
            ):
                raise ValueError("stage updated_at is invalid")
            expected_key = ReplayStageKey.from_fingerprints(
                cycle_id, cycle_fingerprint, stage_name, input_fingerprint
            )
            if expected_key.idempotency_key != idempotency_key:
                raise ValueError("stage idempotency key does not match identity")
            parent = connection.execute(
                "SELECT fingerprint, generation FROM sh3_replay_claims "
                "WHERE cycle_id = ?",
                (cycle_id,),
            ).fetchone()
            if parent is None or parent["fingerprint"] != cycle_fingerprint:
                raise ValueError("stage row does not match its parent replay claim")
            if generation > int(parent["generation"]):
                raise ValueError("stage generation is newer than its parent claim")
            owner_token = row["owner_token"]
            result_json = row["result_json"]
            result_integrity = row["result_integrity"]
            if state == "claimed":
                if (
                    not isinstance(owner_token, str) or not owner_token.strip()
                    or result_json is not None or result_integrity is not None
                    or metadata_json is not None
                ):
                    raise ValueError(
                        "claimed stage ownership/result/metadata fields conflict"
                    )
            elif state == "completed":
                if (
                    owner_token is not None
                    or not isinstance(result_json, str)
                    or not isinstance(result_integrity, str)
                ):
                    raise ValueError("completed stage ownership/result fields conflict")
                parsed = json.loads(result_json)
                if not isinstance(parsed, Mapping):
                    raise ValueError("completed stage result is not a JSON object")
                canonical = json.dumps(
                    parsed, ensure_ascii=False, allow_nan=False,
                    sort_keys=True, separators=(",", ":"),
                )
                if canonical != result_json:
                    raise ValueError("completed stage result is not canonical JSON")
                digest = (
                    "sha256:" + hashlib.sha256(result_json.encode("utf-8")).hexdigest()
                )
                if digest != result_integrity:
                    raise ValueError("completed stage result integrity mismatch")
                if metadata_json is not None:
                    metadata = parse_integrity_json(metadata_json)
                    if not isinstance(metadata, Mapping):
                        raise ValueError("Stage integrity metadata is not an object")
                    parsed_metadata = IntegrityMetadata.from_dict(metadata)
                    canonical_metadata = json.dumps(
                        parsed_metadata.to_dict(), ensure_ascii=False, allow_nan=False,
                        sort_keys=True, separators=(",", ":"),
                    )
                    if canonical_metadata != metadata_json:
                        raise ValueError(
                            "Stage integrity metadata is not canonical JSON"
                        )
            else:
                raise ValueError(f"unknown stage state: {state}")
        except PersistentReplayReadinessError:
            raise
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise PersistentReplayReadinessError(
                "replay stage execution failed application integrity verification"
            ) from exc
        count += 1
    return count


def _require_replay_operation_schema(connection: sqlite3.Connection) -> None:
    table_sql_row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (_OPERATION_TABLE,),
    ).fetchone()
    table_sql = (
        "" if table_sql_row is None or table_sql_row[0] is None else str(table_sql_row[0])
    )
    normalized_sql = "".join(table_sql.lower().split())
    required_checks = (
        "operation_kindtextnotnullcheck(operation_kindin('action','rollback'))",
        "statetextnotnullcheck(statein('claimed','completed'))",
        "ordinalintegernotnullcheck(ordinal>=0)",
        "generationintegernotnullcheck(generation>=1)",
        "attemptsintegernotnullcheck(attempts>=1)",
        "ordinalintegernotnullcheck(ordinal>=0)",
        "generationintegernotnullcheck(generation>=1)",
        "attemptsintegernotnullcheck(attempts>=1)",
        "check((operation_kind='action'andparent_operation_keyisnull)or"
        "(operation_kind='rollback'andparent_operation_keyisnotnull))",
        "check((state='claimed'andowner_tokenisnotnullandresult_jsonisnulland"
        "result_integrityisnull)or(state='completed'andowner_tokenisnulland"
        "result_jsonisnotnullandresult_integrityisnotnull))",
    )
    if any(required not in normalized_sql for required in required_checks):
        raise PersistentReplayReadinessError(
            "database table sh3_replay_operations does not enforce the required operation checks"
        )

    rows = connection.execute(f"PRAGMA table_info({_OPERATION_TABLE})").fetchall()
    actual = {str(row["name"]): row for row in rows}
    if not _OPERATION_COLUMNS.issubset(actual):
        missing = ", ".join(sorted(_OPERATION_COLUMNS - set(actual)))
        raise PersistentReplayReadinessError(
            f"database schema is missing required columns in {_OPERATION_TABLE}: {missing}"
        )
    primary_keys = tuple(
        str(row["name"])
        for row in sorted(rows, key=lambda item: int(item["pk"]))
        if int(row["pk"]) > 0
    )
    if primary_keys != ("tenant_scope", "idempotency_key"):
        raise PersistentReplayReadinessError(
            "database table sh3_replay_operations must use "
            "(tenant_scope, idempotency_key) as its composite primary key"
        )
    required_not_null = {
        "tenant_scope",
        "idempotency_key",
        "cycle_id",
        "cycle_fingerprint",
        "parent_stage_key",
        "operation_kind",
        "operation_name",
        "ordinal",
        "input_fingerprint",
        "state",
        "generation",
        "attempts",
        "updated_at",
    }
    nullable = sorted(
        name for name in required_not_null if not bool(actual[name]["notnull"])
    )
    if nullable:
        raise PersistentReplayReadinessError(
            "database schema requires NOT NULL columns in sh3_replay_operations: "
            + ", ".join(nullable)
        )

    for index_name, expected_columns in (
        ("sh3_replay_operations_cycle_state_idx", ("cycle_id", "state")),
        (
            "sh3_replay_operations_parent_stage_idx",
            ("parent_stage_key", "operation_kind", "ordinal"),
        ),
    ):
        index_rows = connection.execute(
            f"PRAGMA index_list({_OPERATION_TABLE})"
        ).fetchall()
        index_row = next(
            (row for row in index_rows if str(row["name"]) == index_name),
            None,
        )
        if index_row is None:
            raise PersistentReplayReadinessError(
                f"database is missing required index {index_name}"
            )
        if bool(index_row["unique"]) or bool(index_row["partial"]):
            raise PersistentReplayReadinessError(
                f"index {index_name} must be non-unique and non-partial"
            )
        columns = tuple(
            str(row["name"])
            for row in connection.execute(
                f"PRAGMA index_info({index_name})"
            ).fetchall()
        )
        if columns != expected_columns:
            raise PersistentReplayReadinessError(
                f"index {index_name} must use ordered columns {expected_columns}"
            )


def _require_replay_operation_plan_schema(
    connection: sqlite3.Connection,
) -> None:
    table_row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (_OPERATION_PLAN_TABLE,),
    ).fetchone()
    table_sql = "" if table_row is None or table_row[0] is None else str(table_row[0])
    normalized_sql = "".join(table_sql.lower().split())
    required_checks = (
        "plan_versionintegernotnullcheck(plan_version>=1)",
        "generationintegernotnullcheck(generation>=1)",
    )
    if any(required not in normalized_sql for required in required_checks):
        raise PersistentReplayReadinessError(
            "database table sh3_replay_operation_plans does not enforce required version/generation checks"
        )

    rows = connection.execute(
        f"PRAGMA table_info({_OPERATION_PLAN_TABLE})"
    ).fetchall()
    actual = {str(row["name"]): row for row in rows}
    if not _OPERATION_PLAN_COLUMNS.issubset(actual):
        missing = ", ".join(sorted(_OPERATION_PLAN_COLUMNS - set(actual)))
        raise PersistentReplayReadinessError(
            f"database schema is missing required columns in {_OPERATION_PLAN_TABLE}: {missing}"
        )
    primary_keys = tuple(
        str(row["name"])
        for row in sorted(rows, key=lambda item: int(item["pk"]))
        if int(row["pk"]) > 0
    )
    if primary_keys != ("tenant_scope", "parent_stage_key"):
        raise PersistentReplayReadinessError(
            "database table sh3_replay_operation_plans must use "
            "(tenant_scope, parent_stage_key) as its composite primary key"
        )
    nullable = sorted(
        name
        for name in _OPERATION_PLAN_COLUMNS
        if not bool(actual[name]["notnull"])
    )
    if nullable:
        raise PersistentReplayReadinessError(
            "database schema requires NOT NULL columns in sh3_replay_operation_plans: "
            + ", ".join(nullable)
        )


def _require_replay_operation_plan_parent_foreign_keys(
    connection: sqlite3.Connection,
) -> None:
    rows = connection.execute(
        f"PRAGMA foreign_key_list({_OPERATION_PLAN_TABLE})"
    ).fetchall()
    claim_links = [
        row
        for row in rows
        if str(row["table"]) == _CLAIM_TABLE
        and str(row["from"]) == "cycle_id"
        and str(row["to"]) == "cycle_id"
    ]
    stage_links = [
        row
        for row in rows
        if str(row["table"]) == _STAGE_TABLE
        and str(row["from"]) == "parent_stage_key"
        and str(row["to"]) == "idempotency_key"
    ]
    if len(claim_links) != 1 or len(stage_links) != 1:
        raise PersistentReplayReadinessError(
            "operation plan table must reference its replay claim and parent stage"
        )


def _validate_integrity_metadata_json(
    metadata_json: object,
    *,
    record_kind: str,
) -> None:
    if metadata_json is None:
        return
    if not isinstance(metadata_json, str):
        raise ValueError(f"{record_kind} integrity metadata must be text")
    metadata = parse_integrity_json(metadata_json)
    if not isinstance(metadata, Mapping):
        raise ValueError(f"{record_kind} integrity metadata must be an object")
    parsed_metadata = IntegrityMetadata.from_dict(metadata)
    canonical_metadata = json.dumps(
        parsed_metadata.to_dict(),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if canonical_metadata != metadata_json:
        raise ValueError(f"{record_kind} integrity metadata is not canonical JSON")


def _validate_replay_operation_plan_rows(
    connection: sqlite3.Connection,
    *,
    schema_version: int,
) -> int:
    has_integrity_metadata = schema_version >= 4
    selected = (
        "tenant_scope, parent_stage_key, cycle_id, cycle_fingerprint, "
        "plan_version, actions_json, actions_integrity, generation, owner_token, updated_at"
        + (", actions_integrity_metadata" if has_integrity_metadata else "")
    )
    rows = connection.execute(
        f"SELECT {selected} FROM sh3_replay_operation_plans "
        "ORDER BY tenant_scope, parent_stage_key"
    ).fetchall()
    count = 0
    for row in rows:
        try:
            metadata_json = (
                row["actions_integrity_metadata"]
                if has_integrity_metadata
                else None
            )
            if not isinstance(row[0], str):
                raise ValueError("operation plan tenant scope is invalid")
            for name, value in (
                ("parent_stage_key", row[1]),
                ("cycle_id", row[2]),
                ("cycle_fingerprint", row[3]),
                ("owner_token", row[8]),
            ):
                _required_text(name, value)
            if (
                isinstance(row[4], bool)
                or not isinstance(row[4], int)
                or row[4] != 2
            ):
                raise ValueError("operation plan version is unsupported")
            if (
                isinstance(row[7], bool)
                or not isinstance(row[7], int)
                or row[7] < 1
            ):
                raise ValueError("operation plan generation is invalid")
            if (
                isinstance(row[9], bool)
                or not isinstance(row[9], (int, float))
                or not math.isfinite(float(row[9]))
            ):
                raise ValueError("operation plan update timestamp is invalid")
            _decode_replay_operation_plan(row[5], row[6])
            _validate_integrity_metadata_json(
                metadata_json,
                record_kind="replay operation plan",
            )
            parent_claim = connection.execute(
                "SELECT fingerprint, state, generation, owner_token "
                "FROM sh3_replay_claims WHERE cycle_id = ?",
                (row[2],),
            ).fetchone()
            if (
                parent_claim is None
                or parent_claim["fingerprint"] != row[3]
                or row[7] > int(parent_claim["generation"])
                or (
                    parent_claim["state"] == "claimed"
                    and row[7] == int(parent_claim["generation"])
                    and row[8] != parent_claim["owner_token"]
                )
            ):
                raise ValueError("operation plan does not match its parent replay claim")
            parent_stage = connection.execute(
                "SELECT cycle_id, cycle_fingerprint, state, generation, owner_token "
                "FROM sh3_replay_stage_executions WHERE idempotency_key = ?",
                (row[1],),
            ).fetchone()
            if (
                parent_stage is None
                or parent_stage["cycle_id"] != row[2]
                or parent_stage["cycle_fingerprint"] != row[3]
                or row[7] > int(parent_stage["generation"])
                or (
                    parent_stage["state"] == ReplayOperationStatus.CLAIMED.value
                    and row[7] == int(parent_stage["generation"])
                    and row[8] != parent_stage["owner_token"]
                )
            ):
                raise ValueError("operation plan does not match its parent replay stage")
        except Exception as exc:
            raise PersistentReplayReadinessError(
                "replay operation plan identity, integrity, or ownership verification failed"
            ) from exc
        count += 1
    return count


def _require_replay_operation_parent_foreign_keys(
    connection: sqlite3.Connection,
) -> None:
    rows = connection.execute(
        f"PRAGMA foreign_key_list({_OPERATION_TABLE})"
    ).fetchall()
    claim_links = [
        row
        for row in rows
        if str(row["table"]) == _CLAIM_TABLE
        and str(row["from"]) == "cycle_id"
        and str(row["to"]) == "cycle_id"
    ]
    stage_links = [
        row
        for row in rows
        if str(row["table"]) == _STAGE_TABLE
        and str(row["from"]) == "parent_stage_key"
        and str(row["to"]) == "idempotency_key"
    ]
    self_links = {
        (str(row["from"]), str(row["to"]))
        for row in rows
        if str(row["table"]) == _OPERATION_TABLE
    }
    if len(claim_links) != 1 or len(stage_links) != 1 or self_links != {
        ("tenant_scope", "tenant_scope"),
        ("parent_operation_key", "idempotency_key"),
    }:
        raise PersistentReplayReadinessError(
            "operation table must reference its replay claim, parent stage, "
            "and tenant-scoped parent Action"
        )


def _validate_replay_operation_rows(
    connection: sqlite3.Connection,
    *,
    schema_version: int,
) -> int:
    has_integrity_metadata = schema_version >= 4
    selected = (
        "tenant_scope, idempotency_key, cycle_id, cycle_fingerprint, "
        "parent_stage_key, operation_kind, operation_name, ordinal, "
        "parent_operation_key, input_fingerprint, state, generation, attempts, "
        "owner_token, result_json, result_integrity, updated_at"
        + (", result_integrity_metadata" if has_integrity_metadata else "")
    )
    rows = connection.execute(
        f"SELECT {selected} FROM sh3_replay_operations "
        "ORDER BY tenant_scope, idempotency_key"
    ).fetchall()
    count = 0
    for row in rows:
        try:
            metadata_json = (
                row["result_integrity_metadata"]
                if has_integrity_metadata
                else None
            )
            tenant_scope = row["tenant_scope"]
            if not isinstance(tenant_scope, str):
                raise ValueError("operation tenant scope is invalid")
            if isinstance(row["ordinal"], bool) or not isinstance(row["ordinal"], int):
                raise ValueError("operation ordinal is invalid")
            key = ReplayOperationKey(
                idempotency_key=_required_text("idempotency_key", row["idempotency_key"]),
                tenant_id=tenant_scope or None,
                cycle_id=_required_text("cycle_id", row["cycle_id"]),
                cycle_fingerprint=_required_text(
                    "cycle_fingerprint", row["cycle_fingerprint"]
                ),
                parent_stage_key=_required_text(
                    "parent_stage_key", row["parent_stage_key"]
                ),
                operation_kind=ReplayOperationKind(
                    _required_text("operation_kind", row["operation_kind"])
                ),
                operation_name=_required_text(
                    "operation_name", row["operation_name"]
                ),
                ordinal=row["ordinal"],
                input_fingerprint=_required_text(
                    "input_fingerprint", row["input_fingerprint"]
                ),
                parent_operation_key=(
                    None
                    if row["parent_operation_key"] is None
                    else _required_text(
                        "parent_operation_key", row["parent_operation_key"]
                    )
                ),
            )
            state = _required_text("state", row["state"])
            generation = row["generation"]
            attempts = row["attempts"]
            updated_at = row["updated_at"]
            if (
                isinstance(generation, bool)
                or not isinstance(generation, int)
                or generation < 1
                or isinstance(attempts, bool)
                or not isinstance(attempts, int)
                or attempts < 1
            ):
                raise ValueError("operation generation or attempts are invalid")
            if (
                isinstance(updated_at, bool)
                or not isinstance(updated_at, (int, float))
                or not math.isfinite(float(updated_at))
            ):
                raise ValueError("operation updated_at is invalid")
            parent_claim = connection.execute(
                "SELECT fingerprint, state, generation, owner_token "
                "FROM sh3_replay_claims WHERE cycle_id = ?",
                (key.cycle_id,),
            ).fetchone()
            if (
                parent_claim is None
                or parent_claim["fingerprint"] != key.cycle_fingerprint
                or generation > int(parent_claim["generation"])
                or (
                    state == ReplayOperationStatus.CLAIMED.value
                    and parent_claim["state"] == "completed"
                )
                or (
                    state == ReplayOperationStatus.CLAIMED.value
                    and parent_claim["state"] == "claimed"
                    and generation == int(parent_claim["generation"])
                    and row["owner_token"] != parent_claim["owner_token"]
                )
            ):
                raise ValueError("operation row does not match its parent replay claim")
            parent_stage = connection.execute(
                "SELECT cycle_id, cycle_fingerprint, state, generation, owner_token "
                "FROM sh3_replay_stage_executions WHERE idempotency_key = ?",
                (key.parent_stage_key,),
            ).fetchone()
            if (
                parent_stage is None
                or parent_stage["cycle_id"] != key.cycle_id
                or parent_stage["cycle_fingerprint"] != key.cycle_fingerprint
                or generation > int(parent_stage["generation"])
                or (
                    state == ReplayOperationStatus.CLAIMED.value
                    and parent_stage["state"] == ReplayOperationStatus.COMPLETED.value
                )
                or (
                    state == ReplayOperationStatus.CLAIMED.value
                    and generation == int(parent_stage["generation"])
                    and row["owner_token"] != parent_stage["owner_token"]
                )
            ):
                raise ValueError("operation row does not match its parent stage")

            if key.operation_kind is ReplayOperationKind.ROLLBACK:
                parent_operation = connection.execute(
                    "SELECT operation_kind, operation_name, ordinal, cycle_id, "
                    "cycle_fingerprint, parent_stage_key, state "
                    "FROM sh3_replay_operations "
                    "WHERE tenant_scope = ? AND idempotency_key = ?",
                    (key.tenant_scope, key.parent_operation_key),
                ).fetchone()
                if (
                    parent_operation is None
                    or parent_operation["operation_kind"] != "action"
                    or parent_operation["operation_name"] != key.operation_name
                    or parent_operation["ordinal"] != key.ordinal
                    or parent_operation["cycle_id"] != key.cycle_id
                    or parent_operation["cycle_fingerprint"] != key.cycle_fingerprint
                    or parent_operation["parent_stage_key"] != key.parent_stage_key
                    or parent_operation["state"] != "completed"
                ):
                    raise ValueError("Rollback row has no matching completed parent Action")

            owner_token = row["owner_token"]
            result_json = row["result_json"]
            result_integrity = row["result_integrity"]
            if state == ReplayOperationStatus.CLAIMED.value:
                if (
                    not isinstance(owner_token, str)
                    or not owner_token.strip()
                    or result_json is not None
                    or result_integrity is not None
                    or metadata_json is not None
                ):
                    raise ValueError("claimed operation state or integrity metadata is inconsistent")
            elif state == ReplayOperationStatus.COMPLETED.value:
                if (
                    owner_token is not None
                    or not isinstance(result_json, str)
                    or not isinstance(result_integrity, str)
                ):
                    raise ValueError("completed operation state is inconsistent")
                _decode_replay_operation_result(result_json, result_integrity)
                _validate_integrity_metadata_json(
                    metadata_json,
                    record_kind="replay operation result",
                )
            else:
                raise ValueError("operation state is unknown")
        except Exception as exc:
            raise PersistentReplayReadinessError(
                "replay operation result or row identity/ownership verification failed"
            ) from exc
        count += 1
    return count


def check_database(
    database_path: str | os.PathLike[str],
    *,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    _connection: sqlite3.Connection | None = None,
    _allow_unversioned_schema: bool = False,
    _allow_legacy_schema: bool = False,
) -> DatabaseReadinessReport:
    """Run structural SQLite and legacy Evidence digest checks, not HMAC verification."""
    timeout = _timeout(timeout_seconds)
    path = _existing_database(database_path)
    try:
        connection_context = (
            _readonly_connection(path, timeout_seconds=timeout)
            if _connection is None
            else nullcontext(_connection)
        )
        with connection_context as connection:
            connection.execute("BEGIN")
            try:
                try:
                    schema_version = read_schema_version(connection)
                except PersistentSchemaError as exc:
                    raise PersistentReplayReadinessError(
                        f"database schema metadata is invalid: {exc}"
                    ) from exc
                legacy_allowed = (
                    (_allow_unversioned_schema and schema_version == 0)
                    or (_allow_legacy_schema and schema_version in {0, 1, 2, 3})
                )
                if schema_version != CURRENT_SCHEMA_VERSION and not legacy_allowed:
                    raise PersistentReplayReadinessError(
                        f"database schema version {schema_version} requires explicit "
                        "migration or is unsupported"
                    )
                integrity_rows = tuple(
                    str(row[0]) for row in connection.execute("PRAGMA integrity_check")
                )
                if integrity_rows != ("ok",):
                    raise PersistentReplayReadinessError(
                        "SQLite integrity_check failed: "
                        + "; ".join(integrity_rows[:5])
                    )
                foreign_key_errors = connection.execute(
                    "PRAGMA foreign_key_check"
                ).fetchall()
                if foreign_key_errors:
                    raise PersistentReplayReadinessError(
                        "SQLite foreign_key_check found "
                        f"{len(foreign_key_errors)} violation(s)"
                    )

                tables = {
                    str(row[0])
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                required_tables = (
                    {_EVIDENCE_TABLE, _CLAIM_TABLE}
                    if schema_version == 0
                    else {
                        _EVIDENCE_TABLE,
                        _CLAIM_TABLE,
                        _STAGE_TABLE,
                        _OPERATION_TABLE,
                        _OPERATION_PLAN_TABLE,
                    }
                )
                missing_tables = required_tables - tables
                if missing_tables:
                    raise PersistentReplayReadinessError(
                        "database is missing SH-3 table(s): "
                        + ", ".join(sorted(missing_tables))
                    )
                evidence_columns = (
                    _EVIDENCE_COLUMNS_V2 if schema_version >= 2 else _EVIDENCE_COLUMNS_V1
                )
                _require_columns(
                    connection,
                    _EVIDENCE_TABLE,
                    evidence_columns,
                    primary_key="evidence_id",
                    not_null=_EVIDENCE_COLUMNS_V1,
                )
                try:
                    if schema_version == 4:
                        validate_schema_v4_objects(
                            connection,
                            validate_indexes=False,
                        )
                    elif schema_version == 3:
                        validate_schema_v3_objects(
                            connection,
                            validate_indexes=False,
                        )
                    elif schema_version == 2:
                        validate_schema_v2_objects(
                            connection,
                            validate_indexes=False,
                        )
                    elif schema_version == 1:
                        validate_schema_v1_objects(
                            connection,
                            validate_indexes=False,
                        )
                except PersistentSchemaError as exc:
                    raise PersistentReplayReadinessError(
                        f"schema version {schema_version} validation failed: {exc}"
                    ) from exc
                _require_columns(
                    connection,
                    _CLAIM_TABLE,
                    _CLAIM_COLUMNS,
                    primary_key="cycle_id",
                    not_null={
                        "cycle_id",
                        "fingerprint",
                        "state",
                        "generation",
                        "attempts",
                        "updated_at",
                    },
                )
                _require_replay_claim_state_schema(connection)

                evidence_links: dict[str, tuple[str, str, object, str, object]] = {}
                evidence_count = 0
                evidence_rows = connection.execute(
                    "SELECT evidence_id, record_json, integrity "
                    "FROM sh3_evidence_records ORDER BY rowid"
                )
                for row in evidence_rows:
                    try:
                        raw = json.loads(str(row["record_json"]))
                        if not isinstance(raw, Mapping):
                            raise TypeError("stored evidence must be a JSON object")
                        row_integrity = row["integrity"]
                        if raw.get("integrity") != row_integrity:
                            raise ValueError(
                                "row and document integrity metadata differ"
                            )
                        payload = raw.get("payload")
                        if not isinstance(payload, Mapping):
                            raise TypeError(
                                "stored evidence payload must be a JSON object"
                            )
                        record = EvidenceRecord.create(
                            evidence_id=_required_text(
                                "evidence_id", raw.get("evidence_id")
                            ),
                            kind=_required_text("kind", raw.get("kind")),
                            source=_required_text("source", raw.get("source")),
                            subject_id=_required_text(
                                "subject_id", raw.get("subject_id")
                            ),
                            version=_required_text("version", raw.get("version")),
                            trace_id=raw.get("trace_id"),
                            collected_at=_required_text(
                                "collected_at", raw.get("collected_at")
                            ),
                            payload=payload,
                        )
                        if record.integrity != row_integrity or not record.verify():
                            raise ValueError(
                                "stored evidence integrity digest is invalid"
                            )
                    except (KeyError, TypeError, ValueError) as exc:
                        raise PersistentReplayReadinessError(
                            "evidence row "
                            f"{evidence_count + 1} failed application "
                            "integrity verification"
                        ) from exc
                    if record.evidence_id != row["evidence_id"]:
                        raise PersistentReplayReadinessError(
                            f"evidence row {evidence_count + 1} key does not "
                            "match its record"
                        )
                    evidence_links[record.evidence_id] = (
                        record.kind,
                        record.source,
                        record.payload.get("cycle_id"),
                        record.subject_id,
                        record.payload.get("result_id"),
                    )
                    evidence_count += 1

                now = time.time()
                replay_claim_count = 0
                replay_stage_execution_count = 0
                replay_operation_execution_count = 0
                replay_operation_plan_count = 0
                expired_claim_count = 0
                pending_evidence_reconciliation_count = 0
                pending_evidence_reconciliations: list[PendingEvidenceReconciliation] = []
                claim_rows = connection.execute(
                    "SELECT cycle_id, fingerprint, state, generation, attempts, "
                    "owner_token, lease_expires_at, evidence_id "
                    "FROM sh3_replay_claims ORDER BY cycle_id"
                )
                for row in claim_rows:
                    claim_is_expired = _validate_claim(row, now)
                    if claim_is_expired:
                        expired_claim_count += 1
                    cycle_id = str(row["cycle_id"])
                    state = str(row["state"])
                    if state == "completed":
                        _validate_terminal_evidence_link(
                            cycle_id,
                            str(row["evidence_id"]),
                            evidence_links,
                            claim_state="completed",
                        )
                    else:
                        # Evidence and claim completion use separate transactions.
                        # A canonical record here may be a live finalize window or
                        # a crash that the next run can reconcile safely.
                        candidate_evidence_id = short_id(
                            cycle_id, prefix="learning-closed-loop:"
                        )
                        if candidate_evidence_id in evidence_links:
                            _validate_terminal_evidence_link(
                                cycle_id,
                                candidate_evidence_id,
                                evidence_links,
                                claim_state="pending",
                            )
                            raw_lease = row["lease_expires_at"]
                            if state == "claimed":
                                lease_expires_at = float(raw_lease)
                                lease_expired: bool | None = lease_expires_at <= now
                            else:
                                lease_expires_at = None
                                lease_expired = None
                            pending_evidence_reconciliations.append(
                                PendingEvidenceReconciliation(
                                    cycle_id=cycle_id,
                                    claim_state=state,
                                    generation=int(row["generation"]),
                                    attempts=int(row["attempts"]),
                                    evidence_id=candidate_evidence_id,
                                    lease_expires_at=lease_expires_at,
                                    lease_expired=lease_expired,
                                )
                            )
                            pending_evidence_reconciliation_count += 1
                    replay_claim_count += 1

                if _STAGE_TABLE in tables:
                    _require_columns(
                        connection,
                        _STAGE_TABLE,
                        _STAGE_COLUMNS_V3 if schema_version >= 3 else _STAGE_COLUMNS,
                        primary_key="idempotency_key",
                        not_null={
                            "idempotency_key",
                            "cycle_id",
                            "cycle_fingerprint",
                            "stage_name",
                            "input_fingerprint",
                            "state",
                            "generation",
                            "attempts",
                            "updated_at",
                        },
                    )
                    _require_replay_stage_state_schema(connection)
                    _require_replay_stage_parent_foreign_key(connection)
                    replay_stage_execution_count = _validate_replay_stage_rows(
                        connection, schema_version=schema_version
                    )
                if _OPERATION_TABLE in tables:
                    _require_replay_operation_schema(connection)
                    _require_replay_operation_parent_foreign_keys(connection)
                    replay_operation_execution_count = (
                        _validate_replay_operation_rows(
                            connection,
                            schema_version=schema_version,
                        )
                    )
                if _OPERATION_PLAN_TABLE in tables:
                    _require_replay_operation_plan_schema(connection)
                    _require_replay_operation_plan_parent_foreign_keys(connection)
                    replay_operation_plan_count = (
                        _validate_replay_operation_plan_rows(
                            connection,
                            schema_version=schema_version,
                        )
                    )
                journal_row = connection.execute("PRAGMA journal_mode").fetchone()
                journal_mode = str(journal_row[0]).lower() if journal_row else "unknown"
            finally:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
    except PersistentReplayReadinessError:
        raise
    except sqlite3.Error as exc:
        raise PersistentReplayReadinessError(
            f"SQLite inspection failed for {path.name}: {exc}"
        ) from exc

    return DatabaseReadinessReport(
        database_path=path,
        sqlite_version=sqlite3.sqlite_version,
        journal_mode=journal_mode,
        evidence_count=evidence_count,
        replay_claim_count=replay_claim_count,
        expired_claim_count=expired_claim_count,
        pending_evidence_reconciliation_count=pending_evidence_reconciliation_count,
        pending_evidence_reconciliations=tuple(pending_evidence_reconciliations),
        replay_stage_execution_count=replay_stage_execution_count,
        replay_operation_execution_count=replay_operation_execution_count,
        replay_operation_plan_count=replay_operation_plan_count,
        schema_version=schema_version,
    )


def _prepare_destination(
    destination_value: str | os.PathLike[str],
    source: Path,
) -> Path:
    requested = Path(destination_value).expanduser()
    if requested.is_symlink():
        raise PersistentReplayReadinessError(
            "backup/restore destination must not be a symbolic link"
        )
    destination = requested.parent.resolve() / requested.name
    if destination == source:
        raise PersistentReplayReadinessError(
            "source and destination database paths must be different"
        )
    if destination.exists():
        raise FileExistsError(
            f"refusing to overwrite existing destination: {destination}"
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(
            f"refusing to overwrite existing destination: {destination}"
        )
    return destination


def _backup_to_temporary(
    source: Path,
    destination: Path,
    *,
    timeout_seconds: float,
    source_connection: sqlite3.Connection | None = None,
) -> None:
    owns_source_connection = source_connection is None
    active_source_connection = source_connection
    destination_connection: sqlite3.Connection | None = None
    try:
        if active_source_connection is None:
            active_source_connection = sqlite3.connect(
                f"{source.as_uri()}?mode=ro",
                uri=True,
                timeout=timeout_seconds,
                isolation_level=None,
            )
            active_source_connection.execute(
                f"PRAGMA busy_timeout = {int(timeout_seconds * 1000)}"
            )
        destination_connection = sqlite3.connect(
            destination,
            timeout=timeout_seconds,
            isolation_level=None,
        )
        destination_connection.execute(
            f"PRAGMA busy_timeout = {int(timeout_seconds * 1000)}"
        )
        active_source_connection.backup(destination_connection, pages=256, sleep=0.05)
    except sqlite3.Error as exc:
        raise PersistentReplayReadinessError(
            f"SQLite online backup failed from {source.name}: {exc}"
        ) from exc
    finally:
        active_exception = sys.exc_info()[1]
        connection_cleanup_errors: list[Exception] = []
        if destination_connection is not None:
            try:
                destination_connection.close()
            except Exception as exc:
                connection_cleanup_errors.append(exc)
        if owns_source_connection and active_source_connection is not None:
            try:
                active_source_connection.close()
            except Exception as exc:
                connection_cleanup_errors.append(exc)
        if connection_cleanup_errors:
            connection_cleanup_summary = (
                "SQLite snapshot connection cleanup was incomplete "
                f"({len(connection_cleanup_errors)} item(s)); "
                "one or more connection close operations failed."
            )
            connection_cleanup_details = "; ".join(
                f"{type(error).__name__}: {error}"
                for error in connection_cleanup_errors
            )
            if active_exception is not None:
                active_exception.add_note(
                    f"{connection_cleanup_summary} Details: "
                    f"{connection_cleanup_details}"
                )
            else:
                if len(connection_cleanup_errors) == 1:
                    raise connection_cleanup_errors[0]
                raise PersistentReplayReadinessError(
                    f"{connection_cleanup_summary} Details: "
                    f"{connection_cleanup_details}"
                ) from connection_cleanup_errors[0]


def _source_file_identity(path: Path) -> tuple[int, int]:
    try:
        metadata = path.stat()
    except OSError as exc:
        raise PersistentReplayReadinessError(
            "source database file identity could not be verified"
        ) from exc
    return metadata.st_dev, metadata.st_ino


def _require_source_identity(
    source: Path,
    expected: tuple[int, int],
    *,
    phase: str,
) -> None:
    if _source_file_identity(source) != expected:
        raise PersistentReplayReadinessError(
            f"source database file identity changed {phase}"
        )


def _create_verified_snapshot(
    source_path: str | os.PathLike[str],
    destination_path: str | os.PathLike[str],
    *,
    timeout_seconds: float,
    _allow_unversioned_schema: bool = False,
    _allow_legacy_schema: bool = False,
) -> DatabaseReadinessReport:
    timeout = _timeout(timeout_seconds)
    source = _existing_database(source_path)
    source_identity = _source_file_identity(source)

    # Keep one read-only SQLite connection for source preflight and online backup.
    # A pathname replacement cannot silently redirect the backup to a second file.
    with _readonly_connection(source, timeout_seconds=timeout) as source_connection:
        _require_source_identity(source, source_identity, phase="before preflight")
        check_database(
            source,
            timeout_seconds=timeout,
            _connection=source_connection,
            **(
                {"_allow_unversioned_schema": True}
                if _allow_unversioned_schema
                else {}
            ),
            **(
                {"_allow_legacy_schema": True}
                if _allow_legacy_schema
                else {}
            ),
        )
        _require_source_identity(source, source_identity, phase="during preflight")
        destination = _prepare_destination(destination_path, source)

        file_descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{destination.name}.",
            suffix=".partial",
            dir=destination.parent,
        )
        os.close(file_descriptor)
        temporary = Path(temporary_name)
        try:
            _require_source_identity(
                source, source_identity, phase="before snapshot creation"
            )
            _backup_to_temporary(
                source,
                temporary,
                timeout_seconds=timeout,
                source_connection=source_connection,
            )
            _require_source_identity(
                source, source_identity, phase="during snapshot creation"
            )
            if _allow_unversioned_schema or _allow_legacy_schema:
                snapshot_report = check_database(
                    temporary,
                    timeout_seconds=timeout,
                    _allow_unversioned_schema=_allow_unversioned_schema,
                    _allow_legacy_schema=_allow_legacy_schema,
                )
            else:
                snapshot_report = check_database(
                    temporary,
                    timeout_seconds=timeout,
                )
            _require_source_identity(
                source, source_identity, phase="before snapshot publication"
            )
            try:
                os.link(temporary, destination)
            except FileExistsError:
                raise FileExistsError(
                    f"refusing to overwrite existing destination: {destination}"
                ) from None
            except OSError as exc:
                raise PersistentReplayReadinessError(
                    "could not publish the verified snapshot without overwriting; "
                    "check destination permissions and same-filesystem hard-link support"
                ) from exc
            return replace(snapshot_report, database_path=destination)
        finally:
            active_exception = sys.exc_info()[1]
            cleanup_errors: list[OSError] = []
            cleanup_paths = (
                *(Path(f"{temporary}{suffix}") for suffix in ("-wal", "-shm", "-journal")),
                temporary,
            )
            for cleanup_path in cleanup_paths:
                try:
                    cleanup_path.unlink(missing_ok=True)
                except OSError as exc:
                    cleanup_errors.append(exc)
            if cleanup_errors:
                cleanup_summary = (
                    "temporary snapshot cleanup was incomplete "
                    f"({len(cleanup_errors)} item(s)); one or more temporary artifacts may remain."
                )
                recovery_guidance = (
                    "After restoring filesystem access, inspect matching .partial files "
                    "and SQLite sidecars before retrying."
                )
                if active_exception is not None:
                    active_exception.add_note(f"{cleanup_summary} {recovery_guidance}")
                else:
                    raise OSError(
                        "snapshot was published, but "
                        "temporary cleanup was incomplete "
                        f"({len(cleanup_errors)} item(s)); one or more temporary artifacts may remain. "
                        "Verify the destination before retrying. "
                        f"{recovery_guidance}"
                    ) from cleanup_errors[0]

def backup_database(
    database_path: str | os.PathLike[str],
    destination_path: str | os.PathLike[str],
    *,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
) -> DatabaseReadinessReport:
    """Create and verify an online SQLite backup without overwriting a file."""
    return _create_verified_snapshot(
        database_path,
        destination_path,
        timeout_seconds=timeout_seconds,
    )


def restore_database(
    backup_path: str | os.PathLike[str],
    destination_path: str | os.PathLike[str],
    *,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    allow_unversioned_schema: bool = False,
    allow_legacy_schema: bool = False,
) -> DatabaseReadinessReport:
    """Restore a verified backup to a new path without replacing data.

    Set allow_unversioned_schema=True only when restoring a verified pre-migration
    snapshot; the restored database remains unavailable to Runtime until migrated.
    """
    return _create_verified_snapshot(
        backup_path,
        destination_path,
        timeout_seconds=timeout_seconds,
        **(
            {"_allow_unversioned_schema": True}
            if allow_unversioned_schema
            else {}
        ),
        **(
            {"_allow_legacy_schema": True}
            if allow_legacy_schema
            else {}
        ),
    )


def _print_report(
    report: DatabaseReadinessReport,
    *,
    action: str,
    include_pending_details: bool = False,
    json_output: bool = False,
    policy_gates: Mapping[str, str] | None = None,
    exit_code: int = 0,
) -> None:
    if json_output:
        payload: dict[str, object] = {
            "schema_version": 1,
            "action": action.lower(),
            "database": str(report.database_path),
            "sqlite_version": report.sqlite_version,
            "journal_mode": report.journal_mode,
            "integrity_status": "pass",
            "evidence_records": report.evidence_count,
            "replay_claims": report.replay_claim_count,
            "expired_claims": report.expired_claim_count,
            "pending_evidence_reconciliation": report.pending_evidence_reconciliation_count,
            "policy_gates": dict(policy_gates or {}),
            "exit_code": exit_code,
        }
        if include_pending_details:
            payload["pending_reconciliations"] = [
                {
                    "cycle_id": pending.cycle_id,
                    "claim_state": pending.claim_state,
                    "generation": pending.generation,
                    "attempts": pending.attempts,
                    "lease_expired": pending.lease_expired,
                    "lease_expires_at": pending.lease_expires_at,
                    "evidence_id": pending.evidence_id,
                }
                for pending in report.pending_evidence_reconciliations
            ]
        print(json.dumps(payload, sort_keys=True))
        return
    print(f"{action}: PASS")
    print(f"database={report.database_path}")
    print(f"sqlite_version={report.sqlite_version}")
    print(f"journal_mode={report.journal_mode}")
    print(f"evidence_records={report.evidence_count}")
    print(f"replay_claims={report.replay_claim_count}")
    print(f"replay_operation_plans={report.replay_operation_plan_count}")
    print(f"expired_claims={report.expired_claim_count}")
    print(
        "pending_evidence_reconciliation="
        f"{report.pending_evidence_reconciliation_count}"
    )
    if report.pending_evidence_reconciliation_count:
        print(
            "warning=canonical terminal evidence exists for a claim not yet "
            "marked completed; it may be an active finalize window or require "
            "reconciliation after interruption"
        )
    if include_pending_details:
        for index, pending in enumerate(
            report.pending_evidence_reconciliations, start=1
        ):
            lease_expired = (
                "unknown"
                if pending.lease_expired is None
                else str(pending.lease_expired).lower()
            )
            lease_expires_at = (
                "none"
                if pending.lease_expires_at is None
                else f"{pending.lease_expires_at:.6f}"
            )
            print(f"pending[{index}].cycle_id={pending.cycle_id}")
            print(f"pending[{index}].claim_state={pending.claim_state}")
            print(f"pending[{index}].generation={pending.generation}")
            print(f"pending[{index}].attempts={pending.attempts}")
            print(f"pending[{index}].lease_expired={lease_expired}")
            print(f"pending[{index}].lease_expires_at={lease_expires_at}")
            print(f"pending[{index}].evidence_id={pending.evidence_id}")
    if report.expired_claim_count:
        print(
            "warning=expired claims are present; verify that no stale worker can "
            "still cause external effects before recovery/replay"
        )


def _json_error_code(error: Exception) -> str:
    if isinstance(error, PersistentReplayReadinessError):
        return "readiness_check_failed"
    if isinstance(error, FileExistsError):
        return "destination_exists"
    if isinstance(error, FileNotFoundError):
        return "database_not_found"
    if isinstance(error, PermissionError):
        return "permission_denied"
    if isinstance(error, sqlite3.Error):
        return "sqlite_error"
    if isinstance(error, ValueError):
        return "invalid_argument"
    return "operating_system_error"


def _print_json_error(
    *,
    action: str,
    error_code: str,
    error_type: str,
    exit_code: int = 1,
) -> None:
    payload: dict[str, object] = {
        "schema_version": 1,
        "action": action,
        "integrity_status": "error",
        "policy_gates": {},
        "error": {"code": error_code, "type": error_type},
        "exit_code": exit_code,
    }
    print(json.dumps(payload, sort_keys=True))


def _redact_absolute_paths(message: str) -> str:
    quoted_path_pattern = (
        r"""(?P<quote>['"])(?P<path>"""
        r"""(?:[A-Za-z]:[\\/]|/(?!/)|\\\\)[^'"]+)(?P=quote)"""
    )
    message = re.sub(
        quoted_path_pattern,
        lambda match: f"{match.group('quote')}[absolute path]{match.group('quote')}",
        message,
    )
    unquoted_path_pattern = (
        r"""(?i)(?<![\w/:])(?:[A-Z]:[\\/]|/(?!/)|\\\\)"""
        r"""[^\r\n'";,]+"""
    )
    return re.sub(unquoted_path_pattern, "[absolute path]", message)


def _print_error_diagnostics(error: Exception) -> None:
    print(f"ERROR: {_redact_absolute_paths(str(error))}", file=sys.stderr)
    notes = getattr(error, "__notes__", ())
    if isinstance(notes, list):
        for note in notes:
            if isinstance(note, str):
                print(f"DETAIL: {_redact_absolute_paths(note)}", file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check, back up, and restore SH-3 persistent replay SQLite storage."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    check_parser = subparsers.add_parser(
        "check", help="run read-only SQLite and SH-3 integrity checks"
    )
    check_parser.add_argument("--database", type=Path, required=True)
    check_parser.add_argument(
        "--timeout-seconds", type=float, default=_DEFAULT_TIMEOUT_SECONDS
    )
    check_parser.add_argument(
        "--json",
        action="store_true",
        help="write a machine-readable JSON readiness report to stdout",
    )
    check_parser.add_argument(
        "--include-pending-cycle-ids",
        action="store_true",
        help="print pending cycle identifiers; they may reveal application identifiers",
    )
    check_parser.add_argument(
        "--fail-on-pending-reconciliation",
        action="store_true",
        help=(
            "exit with code 2 when terminal evidence exists beside a "
            "non-completed claim"
        ),
    )
    check_parser.add_argument(
        "--fail-on-expired-claims",
        action="store_true",
        help=(
            "exit with code 3 when one or more replay claim leases have expired"
        ),
    )

    backup_parser = subparsers.add_parser(
        "backup", help="create and verify a consistent online backup"
    )
    backup_parser.add_argument("--database", type=Path, required=True)
    backup_parser.add_argument("--destination", type=Path, required=True)
    backup_parser.add_argument(
        "--timeout-seconds", type=float, default=_DEFAULT_TIMEOUT_SECONDS
    )
    backup_parser.add_argument(
        "--json",
        action="store_true",
        help="write a machine-readable JSON operation report to stdout",
    )

    restore_parser = subparsers.add_parser(
        "restore", help="restore to a new destination without overwriting"
    )
    restore_parser.add_argument("--backup", type=Path, required=True)
    restore_parser.add_argument("--destination", type=Path, required=True)
    restore_parser.add_argument(
        "--timeout-seconds", type=float, default=_DEFAULT_TIMEOUT_SECONDS
    )
    restore_parser.add_argument(
        "--allow-legacy-schema",
        action="store_true",
        help=(
            "explicitly restore a verified schema-0 through schema-3 backup; "
            "the result remains unavailable to Runtime until migrated"
        ),
    )
    restore_parser.add_argument(
        "--json",
        action="store_true",
        help="write a machine-readable JSON operation report to stdout",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "check":
            report = check_database(
                args.database,
                timeout_seconds=args.timeout_seconds,
            )
            policy_gate_exit_code = 0
            policy_gate_results: dict[str, str] = {}
            if args.fail_on_pending_reconciliation:
                pending_count = report.pending_evidence_reconciliation_count
                if pending_count:
                    policy_gate_results["pending_reconciliation"] = "fail"
                    policy_gate_exit_code = _EXIT_PENDING_RECONCILIATION_POLICY_GATE
                else:
                    policy_gate_results["pending_reconciliation"] = "pass"
            if args.fail_on_expired_claims:
                expired_count = report.expired_claim_count
                if expired_count:
                    policy_gate_results["expired_claims"] = "fail"
                    if policy_gate_exit_code == 0:
                        policy_gate_exit_code = _EXIT_EXPIRED_CLAIM_POLICY_GATE
                else:
                    policy_gate_results["expired_claims"] = "pass"

            _print_report(
                report,
                action="CHECK",
                include_pending_details=args.include_pending_cycle_ids,
                json_output=args.json,
                policy_gates=policy_gate_results,
                exit_code=policy_gate_exit_code,
            )
            if args.fail_on_pending_reconciliation:
                if policy_gate_results["pending_reconciliation"] == "fail":
                    print("PENDING_RECONCILIATION_GATE: FAIL", file=sys.stderr)
                    print(
                        "ERROR: --fail-on-pending-reconciliation requires zero "
                        "pending evidence reconciliations; "
                        f"found {report.pending_evidence_reconciliation_count}",
                        file=sys.stderr,
                    )
                elif not args.json:
                    print("PENDING_RECONCILIATION_GATE: PASS")
            if args.fail_on_expired_claims:
                if policy_gate_results["expired_claims"] == "fail":
                    print("EXPIRED_CLAIM_GATE: FAIL", file=sys.stderr)
                    print(
                        "ERROR: --fail-on-expired-claims requires zero expired "
                        f"replay claim leases; found {report.expired_claim_count}",
                        file=sys.stderr,
                    )
                elif not args.json:
                    print("EXPIRED_CLAIM_GATE: PASS")
            if policy_gate_exit_code:
                return policy_gate_exit_code
        elif args.command == "backup":
            report = backup_database(
                args.database,
                args.destination,
                timeout_seconds=args.timeout_seconds,
            )
            _print_report(report, action="BACKUP", json_output=args.json)
        else:
            report = restore_database(
                args.backup,
                args.destination,
                timeout_seconds=args.timeout_seconds,
                allow_legacy_schema=args.allow_legacy_schema,
            )
            _print_report(report, action="RESTORE", json_output=args.json)
    except (OSError, ValueError, sqlite3.Error) as exc:
        if args.json:
            _print_json_error(
                action=args.command,
                error_code=_json_error_code(exc),
                error_type=type(exc).__name__,
            )
        _print_error_diagnostics(exc)
        return 1
    except PersistentReplayReadinessError as exc:
        if args.json:
            _print_json_error(
                action=args.command,
                error_code=_json_error_code(exc),
                error_type=type(exc).__name__,
            )
        _print_error_diagnostics(exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
