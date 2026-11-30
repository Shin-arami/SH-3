from __future__ import annotations

import json
import math
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

__all__ = [
    "CANONICALIZATION_VERSION",
    "INTEGRITY_ALGORITHM_HMAC_SHA256",
    "INTEGRITY_FORMAT_VERSION",
    "HMACKeyProvider",
    "HMACSHA256IntegrityProvider",
    "IntegrityContext",
    "IntegrityMetadata",
    "IntegrityProvider",
    "IntegrityProviderError",
    "canonicalize_integrity_envelope",
    "parse_integrity_json",
]

INTEGRITY_ALGORITHM_HMAC_SHA256 = "hmac-sha256"
INTEGRITY_FORMAT_VERSION = 1
CANONICALIZATION_VERSION = 1
_DOMAIN_SEPARATOR = "SH3:PERSISTENT-REPLAY:INTEGRITY"
_TAG_BYTES = 32


class IntegrityProviderError(RuntimeError):
    """Raised when an integrity key provider violates its contract."""


def _validate_text(name: str, value: object) -> str:
    if not isinstance(value, str) or value.__class__ is not str or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    has_control_characters = any(
        unicodedata.category(character) == "Cc" for character in value
    )
    if value != value.strip() or has_control_characters:
        raise ValueError(f"{name} must not contain surrounding whitespace or control characters")
    value.encode("utf-8", errors="strict")
    return value


def _validate_optional_text(name: str, value: object) -> str | None:
    if value is None:
        return None
    return _validate_text(name, value)


def _canonical_node(value: object) -> list[object]:
    """Encode supported values as an unambiguous, version-1 typed JSON tree."""
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, int) and value.__class__ is int:
        return ["int", str(value)]
    if isinstance(value, float) and value.__class__ is float:
        if not math.isfinite(value):
            raise ValueError("non-finite floats are not supported in integrity payloads")
        return ["float64", value.hex()]
    if isinstance(value, str) and value.__class__ is str:
        value.encode("utf-8", errors="strict")
        return ["string", value]
    if isinstance(value, datetime) and value.__class__ is datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("integrity datetimes must be timezone-aware")
        normalized = value.astimezone(UTC)
        timestamp = normalized.isoformat(timespec="microseconds").replace("+00:00", "Z")
        return ["datetime-utc", timestamp]
    if isinstance(value, Mapping):
        entries: list[tuple[bytes, str, object]] = []
        seen: set[bytes] = set()
        for raw_key, item in value.items():
            if not isinstance(raw_key, str) or raw_key.__class__ is not str:
                raise TypeError("integrity object keys must be strings")
            key_bytes = raw_key.encode("utf-8", errors="strict")
            if key_bytes in seen:
                raise ValueError("duplicate integrity object key")
            seen.add(key_bytes)
            entries.append((key_bytes, raw_key, item))
        entries.sort(key=lambda entry: entry[0])
        return [
            "object",
            [[key, _canonical_node(item)] for _, key, item in entries],
        ]
    if isinstance(value, list) and value.__class__ is list:
        return ["array", [_canonical_node(item) for item in value]]
    raise TypeError(f"unsupported integrity value type: {type(value).__name__}")


def _reject_duplicate_object_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant is not permitted: {value}")


def parse_integrity_json(document: str | bytes) -> object:
    """Parse strict JSON, rejecting duplicate keys and non-finite numbers."""
    if isinstance(document, bytes) and document.__class__ is bytes:
        source = document.decode("utf-8", errors="strict")
    elif isinstance(document, str) and document.__class__ is str:
        document.encode("utf-8", errors="strict")
        source = document
    else:
        raise TypeError("document must be str or bytes")
    parsed: object = json.loads(
        source,
        object_pairs_hook=_reject_duplicate_object_keys,
        parse_constant=_reject_json_constant,
    )
    _canonical_node(parsed)
    return parsed


@dataclass(frozen=True, slots=True)
class IntegrityContext:
    """Stable identity and domain context bound into an authenticated record."""

    purpose: str
    record_kind: str
    record_id: str
    tenant_id: str | None = None
    cycle_id: str | None = None
    parent_id: str | None = None

    def __post_init__(self) -> None:
        _validate_text("purpose", self.purpose)
        _validate_text("record_kind", self.record_kind)
        _validate_text("record_id", self.record_id)
        _validate_optional_text("tenant_id", self.tenant_id)
        _validate_optional_text("cycle_id", self.cycle_id)
        _validate_optional_text("parent_id", self.parent_id)


@dataclass(frozen=True, slots=True)
class IntegrityMetadata:
    """Public authentication metadata; it never contains key material."""

    algorithm: str
    format_version: int
    canonicalization_version: int
    key_id: str
    tag: str

    def __post_init__(self) -> None:
        if _validate_text("algorithm", self.algorithm) != INTEGRITY_ALGORITHM_HMAC_SHA256:
            raise ValueError("unsupported integrity algorithm")
        if (
            not isinstance(self.format_version, int)
            or self.format_version.__class__ is not int
            or self.format_version != INTEGRITY_FORMAT_VERSION
        ):
            raise ValueError("unsupported integrity format version")
        if (
            not isinstance(self.canonicalization_version, int)
            or self.canonicalization_version.__class__ is not int
            or self.canonicalization_version != CANONICALIZATION_VERSION
        ):
            raise ValueError("unsupported canonicalization version")
        _validate_text("key_id", self.key_id)
        if (
            not isinstance(self.tag, str)
            or self.tag.__class__ is not str
            or len(self.tag) != _TAG_BYTES * 2
        ):
            raise ValueError("HMAC-SHA-256 tag must be 64 lowercase hexadecimal characters")
        try:
            decoded = bytes.fromhex(self.tag)
        except ValueError as exc:
            raise ValueError("integrity tag must be hexadecimal") from exc
        if len(decoded) != _TAG_BYTES or decoded.hex() != self.tag:
            raise ValueError("integrity tag must be canonical lowercase hexadecimal")

    @property
    def tag_bytes(self) -> bytes:
        return bytes.fromhex(self.tag)

    def to_dict(self) -> dict[str, str | int]:
        return {
            "algorithm": self.algorithm,
            "format_version": self.format_version,
            "canonicalization_version": self.canonicalization_version,
            "key_id": self.key_id,
            "tag": self.tag,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> IntegrityMetadata:
        if not isinstance(value, Mapping):
            raise TypeError("integrity metadata must be a mapping")
        expected_keys = {
            "algorithm",
            "format_version",
            "canonicalization_version",
            "key_id",
            "tag",
        }
        if set(value) != expected_keys:
            raise ValueError("integrity metadata fields do not match the version-1 contract")
        format_version = value["format_version"]
        canonicalization_version = value["canonicalization_version"]
        if not isinstance(format_version, int) or format_version.__class__ is not int:
            raise ValueError("integrity format version must be an integer")
        if (
            not isinstance(canonicalization_version, int)
            or canonicalization_version.__class__ is not int
        ):
            raise ValueError("canonicalization version must be an integer")
        return cls(
            algorithm=_validate_text("algorithm", value["algorithm"]),
            format_version=format_version,
            canonicalization_version=canonicalization_version,
            key_id=_validate_text("key_id", value["key_id"]),
            tag=_validate_text("tag", value["tag"]),
        )


class HMACKeyProvider(Protocol):
    """External MAC boundary; implementations enforce workload/purpose policy.

    ``active_key_id`` identifies the key that ``sign_active`` must use. Historical
    keys may be accepted by ``verify`` but must never be used for new signatures.
    Key IDs must be immutable identifiers for specific key versions and must never
    be rebound to different key material. Implementations must compare authentication
    tags in constant time (for example, with ``hmac.compare_digest``). Provider
    failures must raise; callers must not fall back to an unkeyed digest.
    """

    def active_key_id(self, *, purpose: str) -> str:
        """Return the key ID currently authorized for new signatures."""
        ...

    def sign_active(self, *, purpose: str, message: bytes) -> tuple[str, bytes]:
        """Sign with the active key and return its key ID and raw tag bytes."""
        ...

    def verify(
        self,
        *,
        key_id: str,
        purpose: str,
        message: bytes,
        tag: bytes,
    ) -> bool:
        """Verify with the identified active or retained verification-only key."""
        ...


class IntegrityProvider(Protocol):
    """Replaceable high-level interface for authenticating persistent records."""

    def authenticate(
        self,
        context: IntegrityContext,
        payload: Mapping[str, object],
    ) -> IntegrityMetadata:
        ...

    def verify(
        self,
        context: IntegrityContext,
        payload: Mapping[str, object],
        metadata: IntegrityMetadata,
    ) -> bool:
        ...


def canonicalize_integrity_envelope(
    context: IntegrityContext,
    payload: Mapping[str, object],
    *,
    key_id: str,
) -> bytes:
    """Return deterministic, domain-separated version-1 authenticated bytes.

    The typed-tree encoding distinguishes booleans from integers, finite floats
    from strings, and timezone-aware datetimes from ordinary strings. Mapping keys
    are sorted by their UTF-8 byte representation. Unicode is encoded as supplied
    without normalization; unpaired surrogates and unsupported Python objects are
    rejected rather than coerced.
    """
    if not isinstance(context, IntegrityContext):
        raise TypeError("context must be IntegrityContext")
    if not isinstance(payload, Mapping):
        raise TypeError("payload must be a mapping")
    validated_key_id = _validate_text("key_id", key_id)
    envelope = [
        _DOMAIN_SEPARATOR,
        INTEGRITY_ALGORITHM_HMAC_SHA256,
        INTEGRITY_FORMAT_VERSION,
        CANONICALIZATION_VERSION,
        _canonical_node(context.purpose),
        _canonical_node(context.record_kind),
        _canonical_node(context.record_id),
        _canonical_node(context.tenant_id),
        _canonical_node(context.cycle_id),
        _canonical_node(context.parent_id),
        _canonical_node(validated_key_id),
        _canonical_node(payload),
    ]
    return json.dumps(
        envelope,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8", errors="strict")


class HMACSHA256IntegrityProvider:
    """Authenticated-envelope implementation backed by an injected HMAC service.

    This class owns canonicalization, identity binding, metadata validation, and
    active-key selection checks. The injected provider owns key custody and the
    actual HMAC operation, allowing a secret-store, HSM, or KMS adapter without
    exposing key material to SQLite or this module.
    """

    __slots__ = ("_key_provider",)

    def __init__(self, key_provider: HMACKeyProvider) -> None:
        if key_provider is None:
            raise TypeError("key_provider must not be None")
        self._key_provider = key_provider

    def authenticate(
        self,
        context: IntegrityContext,
        payload: Mapping[str, object],
    ) -> IntegrityMetadata:
        if not isinstance(context, IntegrityContext):
            raise TypeError("context must be IntegrityContext")
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")
        active_key_id = _validate_text(
            "active key ID",
            self._key_provider.active_key_id(purpose=context.purpose),
        )
        message = canonicalize_integrity_envelope(
            context,
            payload,
            key_id=active_key_id,
        )
        signed = self._key_provider.sign_active(
            purpose=context.purpose,
            message=message,
        )
        if not isinstance(signed, tuple) or signed.__class__ is not tuple or len(signed) != 2:
            raise IntegrityProviderError("HMAC key provider returned an invalid signing result")
        returned_key_id, tag = signed
        if returned_key_id != active_key_id:
            raise IntegrityProviderError(
                "active key changed during signing; refusing unbound integrity metadata"
            )
        if (
            not isinstance(tag, bytes)
            or tag.__class__ is not bytes
            or len(tag) != _TAG_BYTES
        ):
            raise IntegrityProviderError("HMAC key provider returned an invalid SHA-256 tag")
        return IntegrityMetadata(
            algorithm=INTEGRITY_ALGORITHM_HMAC_SHA256,
            format_version=INTEGRITY_FORMAT_VERSION,
            canonicalization_version=CANONICALIZATION_VERSION,
            key_id=active_key_id,
            tag=tag.hex(),
        )

    def verify(
        self,
        context: IntegrityContext,
        payload: Mapping[str, object],
        metadata: IntegrityMetadata,
    ) -> bool:
        if not isinstance(context, IntegrityContext):
            raise TypeError("context must be IntegrityContext")
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")
        if not isinstance(metadata, IntegrityMetadata):
            raise TypeError("metadata must be IntegrityMetadata")
        message = canonicalize_integrity_envelope(
            context,
            payload,
            key_id=metadata.key_id,
        )
        valid = self._key_provider.verify(
            key_id=metadata.key_id,
            purpose=context.purpose,
            message=message,
            tag=metadata.tag_bytes,
        )
        if not isinstance(valid, bool):
            raise IntegrityProviderError("HMAC key provider returned a non-boolean verification result")
        return valid
