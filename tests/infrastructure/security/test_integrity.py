from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, timezone
from types import MappingProxyType
from typing import cast

import pytest

from infrastructure.security.integrity import (
    CANONICALIZATION_VERSION,
    INTEGRITY_ALGORITHM_HMAC_SHA256,
    INTEGRITY_FORMAT_VERSION,
    HMACSHA256IntegrityProvider,
    IntegrityContext,
    IntegrityMetadata,
    IntegrityProviderError,
    canonicalize_integrity_envelope,
    parse_integrity_json,
)


class _TestHMACKeyProvider:
    """Test-only deterministic key provider; it does not provision real keys."""

    def __init__(self, keys: Mapping[str, bytes], active_key_id: str) -> None:
        copied = dict(keys)
        if active_key_id not in copied:
            raise ValueError("active test key is missing")
        if any(not isinstance(key, bytes) or key.__class__ is not bytes or len(key) < 32 for key in copied.values()):
            raise ValueError("test HMAC keys must contain at least 256 bits")
        self._keys = MappingProxyType(copied)
        self._active_key_id = active_key_id
        self.signing_key_ids: list[str] = []

    def active_key_id(self, *, purpose: str) -> str:
        assert purpose
        return self._active_key_id

    def sign_active(self, *, purpose: str, message: bytes) -> tuple[str, bytes]:
        assert purpose
        key_id = self._active_key_id
        self.signing_key_ids.append(key_id)
        return key_id, hmac.new(self._keys[key_id], message, hashlib.sha256).digest()

    def verify(
        self,
        *,
        key_id: str,
        purpose: str,
        message: bytes,
        tag: bytes,
    ) -> bool:
        assert purpose
        key = self._keys.get(key_id)
        if key is None:
            return False
        expected = hmac.new(key, message, hashlib.sha256).digest()
        return hmac.compare_digest(expected, tag)


@pytest.fixture
def context() -> IntegrityContext:
    return IntegrityContext(
        purpose="persistent-replay:evidence",
        record_kind="evidence",
        record_id="evidence-001",
        tenant_id="tenant-001",
        cycle_id="cycle-001",
        parent_id="parent-001",
    )


@pytest.fixture
def key_provider() -> _TestHMACKeyProvider:
    return _TestHMACKeyProvider(
        {"test-active": b"A" * 32, "test-old": b"B" * 32},
        active_key_id="test-active",
    )


def test_authenticate_and_verify_round_trip(
    context: IntegrityContext,
    key_provider: _TestHMACKeyProvider,
) -> None:
    provider = HMACSHA256IntegrityProvider(key_provider)
    payload = {"status": "completed", "attempts": 2, "details": ["a", "b"]}

    metadata = provider.authenticate(context, payload)

    assert metadata.algorithm == INTEGRITY_ALGORITHM_HMAC_SHA256
    assert metadata.format_version == INTEGRITY_FORMAT_VERSION
    assert metadata.canonicalization_version == CANONICALIZATION_VERSION
    assert metadata.key_id == "test-active"
    assert len(metadata.tag) == 64
    assert provider.verify(context, payload, metadata)
    assert key_provider.signing_key_ids == ["test-active"]


def test_payload_tampering_is_rejected(
    context: IntegrityContext,
    key_provider: _TestHMACKeyProvider,
) -> None:
    provider = HMACSHA256IntegrityProvider(key_provider)
    metadata = provider.authenticate(context, {"result": "accepted"})

    assert not provider.verify(context, {"result": "rewritten"}, metadata)


def test_recomputing_an_unkeyed_digest_does_not_forge_hmac(
    context: IntegrityContext,
    key_provider: _TestHMACKeyProvider,
) -> None:
    provider = HMACSHA256IntegrityProvider(key_provider)
    original = {
        "result": "accepted",
        "legacy_sha256": hashlib.sha256(b"accepted").hexdigest(),
    }
    metadata = provider.authenticate(context, original)
    attacker_payload = {
        "result": "forged",
        "legacy_sha256": hashlib.sha256(b"forged").hexdigest(),
    }

    assert not provider.verify(context, attacker_payload, metadata)


def test_identity_and_tenant_scope_are_authenticated(
    context: IntegrityContext,
    key_provider: _TestHMACKeyProvider,
) -> None:
    provider = HMACSHA256IntegrityProvider(key_provider)
    payload = {"result": "accepted"}
    metadata = provider.authenticate(context, payload)

    other_contexts = (
        IntegrityContext(
            purpose=context.purpose,
            record_kind=context.record_kind,
            record_id="evidence-002",
            tenant_id=context.tenant_id,
            cycle_id=context.cycle_id,
            parent_id=context.parent_id,
        ),
        IntegrityContext(
            purpose=context.purpose,
            record_kind=context.record_kind,
            record_id=context.record_id,
            tenant_id="tenant-002",
            cycle_id=context.cycle_id,
            parent_id=context.parent_id,
        ),
        IntegrityContext(
            purpose=context.purpose,
            record_kind=context.record_kind,
            record_id=context.record_id,
            tenant_id=context.tenant_id,
            cycle_id="cycle-002",
            parent_id=context.parent_id,
        ),
        IntegrityContext(
            purpose=context.purpose,
            record_kind=context.record_kind,
            record_id=context.record_id,
            tenant_id=context.tenant_id,
            cycle_id=context.cycle_id,
            parent_id="parent-002",
        ),
        IntegrityContext(
            purpose=context.purpose,
            record_kind="stage",
            record_id=context.record_id,
            tenant_id=context.tenant_id,
            cycle_id=context.cycle_id,
            parent_id=context.parent_id,
        ),
        IntegrityContext(
            purpose="persistent-replay:operation",
            record_kind=context.record_kind,
            record_id=context.record_id,
            tenant_id=context.tenant_id,
            cycle_id=context.cycle_id,
            parent_id=context.parent_id,
        ),
    )
    assert all(not provider.verify(other, payload, metadata) for other in other_contexts)


def test_key_id_is_bound_into_the_authenticated_message(
    context: IntegrityContext,
    key_provider: _TestHMACKeyProvider,
) -> None:
    provider = HMACSHA256IntegrityProvider(key_provider)
    metadata = provider.authenticate(context, {"result": "accepted"})
    substituted = IntegrityMetadata(
        algorithm=metadata.algorithm,
        format_version=metadata.format_version,
        canonicalization_version=metadata.canonicalization_version,
        key_id="test-old",
        tag=metadata.tag,
    )

    assert not provider.verify(context, {"result": "accepted"}, substituted)


def test_rotation_uses_new_key_for_signing_and_retains_old_key_for_verification(
    context: IntegrityContext,
) -> None:
    old_key = b"O" * 32
    new_key = b"N" * 32
    old_provider = HMACSHA256IntegrityProvider(
        _TestHMACKeyProvider({"old": old_key}, active_key_id="old")
    )
    old_metadata = old_provider.authenticate(context, {"value": 1})

    rotated_key_provider = _TestHMACKeyProvider(
        {"old": old_key, "new": new_key},
        active_key_id="new",
    )
    rotated_provider = HMACSHA256IntegrityProvider(rotated_key_provider)
    new_metadata = rotated_provider.authenticate(context, {"value": 2})

    assert rotated_provider.verify(context, {"value": 1}, old_metadata)
    assert rotated_provider.verify(context, {"value": 2}, new_metadata)
    assert old_metadata.key_id == "old"
    assert new_metadata.key_id == "new"
    assert rotated_key_provider.signing_key_ids == ["new"]


def test_unknown_verification_key_fails_closed(
    context: IntegrityContext,
    key_provider: _TestHMACKeyProvider,
) -> None:
    provider = HMACSHA256IntegrityProvider(key_provider)
    metadata = provider.authenticate(context, {"value": 1})
    missing_key_metadata = IntegrityMetadata(
        algorithm=metadata.algorithm,
        format_version=metadata.format_version,
        canonicalization_version=metadata.canonicalization_version,
        key_id="missing-key",
        tag=metadata.tag,
    )

    assert not provider.verify(context, {"value": 1}, missing_key_metadata)


def test_provider_exceptions_propagate_without_unkeyed_fallback(
    context: IntegrityContext,
) -> None:
    class FailingProvider(_TestHMACKeyProvider):
        def verify(
            self,
            *,
            key_id: str,
            purpose: str,
            message: bytes,
            tag: bytes,
        ) -> bool:
            raise RuntimeError("key provider unavailable")

    provider = HMACSHA256IntegrityProvider(
        FailingProvider({"active": b"K" * 32}, active_key_id="active")
    )
    metadata = IntegrityMetadata(
        algorithm=INTEGRITY_ALGORITHM_HMAC_SHA256,
        format_version=INTEGRITY_FORMAT_VERSION,
        canonicalization_version=CANONICALIZATION_VERSION,
        key_id="active",
        tag="00" * 32,
    )

    with pytest.raises(RuntimeError, match="key provider unavailable"):
        provider.verify(context, {"value": 1}, metadata)


def test_active_key_mismatch_during_signing_is_rejected(
    context: IntegrityContext,
) -> None:
    class RotatingDuringSignProvider(_TestHMACKeyProvider):
        def sign_active(self, *, purpose: str, message: bytes) -> tuple[str, bytes]:
            return "unexpected-key", b"T" * 32

    provider = HMACSHA256IntegrityProvider(
        RotatingDuringSignProvider({"active": b"K" * 32}, active_key_id="active")
    )

    with pytest.raises(IntegrityProviderError, match="active key changed"):
        provider.authenticate(context, {"value": 1})


@pytest.mark.parametrize("control_character", ["\x00", "\x7f", "\u0085"])
def test_context_rejects_c0_del_and_c1_control_characters(control_character: str) -> None:
    with pytest.raises(ValueError, match="control characters"):
        IntegrityContext(
            purpose="persistent-replay:evidence",
            record_kind="evidence",
            record_id=f"evidence{control_character}001",
        )
def test_canonicalization_sorts_object_keys_and_normalizes_datetime() -> None:
    context_value = IntegrityContext("p", "evidence", "e-1")
    first = canonicalize_integrity_envelope(
        context_value,
        {"z": 1, "a": {"right": True, "left": None}},
        key_id="key-1",
    )
    second = canonicalize_integrity_envelope(
        context_value,
        {"a": {"left": None, "right": True}, "z": 1},
        key_id="key-1",
    )
    assert first == second

    plus_nine = datetime(2026, 11, 29, 12, 0, tzinfo=timezone(timedelta(hours=9)))
    utc_time = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
    assert canonicalize_integrity_envelope(
        context_value, {"when": plus_nine}, key_id="key-1"
    ) == canonicalize_integrity_envelope(
        context_value, {"when": utc_time}, key_id="key-1"
    )


def test_canonicalization_version_one_golden_vector() -> None:
    context_value = IntegrityContext(
        purpose="persistent-replay:evidence",
        record_kind="evidence",
        record_id="evidence-001",
        tenant_id="tenant-001",
        cycle_id="cycle-001",
        parent_id="parent-001",
    )
    canonical = canonicalize_integrity_envelope(
        context_value,
        {"status": "completed", "attempts": 2},
        key_id="active-2026-01",
    )

    assert canonical.decode("utf-8") == (
        '["SH3:PERSISTENT-REPLAY:INTEGRITY","hmac-sha256",1,1,'
        '["string","persistent-replay:evidence"],["string","evidence"],'
        '["string","evidence-001"],["string","tenant-001"],'
        '["string","cycle-001"],["string","parent-001"],'
        '["string","active-2026-01"],["object",[["attempts",["int","2"]],'
        '["status",["string","completed"]]]]]'
    )


def test_canonicalization_distinguishes_types() -> None:
    context_value = IntegrityContext("p", "evidence", "e-1")
    int_bytes = canonicalize_integrity_envelope(context_value, {"value": 1}, key_id="key-1")
    bool_bytes = canonicalize_integrity_envelope(context_value, {"value": True}, key_id="key-1")
    assert int_bytes != bool_bytes


def test_canonicalization_rejects_unsupported_or_ambiguous_values() -> None:
    context_value = IntegrityContext("p", "evidence", "e-1")
    with pytest.raises(TypeError, match="object keys must be strings"):
        invalid_payload = cast(Mapping[str, object], {1: "non-string key"})
        canonicalize_integrity_envelope(
            context_value,
            invalid_payload,
            key_id="key-1",
        )
    with pytest.raises(ValueError, match="non-finite floats"):
        canonicalize_integrity_envelope(context_value, {"value": float("nan")}, key_id="key-1")
    with pytest.raises(ValueError, match="timezone-aware"):
        canonicalize_integrity_envelope(
            context_value,
            {"when": datetime(2026, 11, 29)},
            key_id="key-1",
        )
    with pytest.raises(TypeError, match="unsupported integrity value type"):
        canonicalize_integrity_envelope(context_value, {"value": object()}, key_id="key-1")
    with pytest.raises(TypeError, match="unsupported integrity value type"):
        canonicalize_integrity_envelope(context_value, {"value": (1, 2)}, key_id="key-1")


def test_strict_json_parser_rejects_duplicate_keys_and_non_finite_values() -> None:
    with pytest.raises(ValueError, match="duplicate JSON object key"):
        parse_integrity_json('{"value":1,"value":2}')
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        parse_integrity_json('{"value":NaN}')
    with pytest.raises(ValueError, match="non-finite floats"):
        parse_integrity_json('{"value":1e999}')
    assert parse_integrity_json(b'{"value":1}') == {"value": 1}


def test_metadata_round_trip_and_strict_field_set() -> None:
    metadata = IntegrityMetadata(
        algorithm=INTEGRITY_ALGORITHM_HMAC_SHA256,
        format_version=INTEGRITY_FORMAT_VERSION,
        canonicalization_version=CANONICALIZATION_VERSION,
        key_id="key-1",
        tag="ab" * 32,
    )
    assert IntegrityMetadata.from_dict(metadata.to_dict()) == metadata
    with pytest.raises(ValueError, match="fields do not match"):
        IntegrityMetadata.from_dict({**metadata.to_dict(), "unknown": "field"})
    with pytest.raises(ValueError, match="lowercase hexadecimal"):
        IntegrityMetadata(
            algorithm=INTEGRITY_ALGORITHM_HMAC_SHA256,
            format_version=INTEGRITY_FORMAT_VERSION,
            canonicalization_version=CANONICALIZATION_VERSION,
            key_id="key-1",
            tag="AB" * 32,
        )
