from __future__ import annotations

from enum import StrEnum, unique

__all__ = ["EvidenceIntegrityMode"]


@unique
class EvidenceIntegrityMode(StrEnum):
    """Externally selected policy for persisted Evidence authentication."""

    LEGACY_ONLY = "legacy_only"
    HMAC_REQUIRED = "hmac_required"
