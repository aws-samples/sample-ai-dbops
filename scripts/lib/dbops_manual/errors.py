"""Refusal reasons.

Operational refusals travel inside the returned plan as ``refusals`` entries; exceptions are for
invalid input (``ValueError``, per the console contract) and for wiring mistakes.
"""
from __future__ import annotations

# Input refused outright (never produces a plan).
REASON_UNSUPPORTED_ENGINE = "unsupported_engine"
REASON_INVALID_INPUT = "invalid_input"
REASON_CREDENTIAL_INLINE = "credential_inline"
REASON_DUPLICATE = "duplicate_target"
REASON_PATH_REFUSED = "path_refused"
REASON_CUSTOM_TIER_UNSUPPORTED = "custom_tier_unsupported"

# Refusals recorded on a plan (plan is returned, ``applyable`` is False).
REASON_OWNERSHIP_UNPROVEN = "ownership_unproven"
REASON_PROTECTED_RESOURCE = "protected_resource"
REASON_SHARED_RESOURCE = "shared_resource"
REASON_UID_MISMATCH = "uid_mismatch"
REASON_REPLACEMENT_PRESENT = "replacement_present"
REASON_LIVE_STATE_UNVERIFIED = "live_state_unverified"
REASON_TARGET_ABSENT = "target_absent"
REASON_MARKER_PRESENT = "retirement_marker_present"
REASON_TLS_UNPROVEN = "tls_unproven"
REASON_COORDINATION_UNCONFIGURED = "coordination_unconfigured"


class ManualTargetError(ValueError):
    """Invalid input. Carries a machine reason plus a message that is safe to show."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message

    def as_dict(self) -> dict:
        return {"reason": self.reason, "message": self.message}
