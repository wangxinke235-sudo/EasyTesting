"""Explicit capability profiles for agents and web services.

Default-deny: sensitive operations require a caller to hold the matching
capability. The chat assistant never holds KNOWLEDGE_WRITE or code-edit/VCS
capabilities; knowledge-base mutations are only reachable through the manual
knowledge editor profile used by the web knowledge routes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Capability(str, Enum):
    KNOWLEDGE_READ = "knowledge_read"
    KNOWLEDGE_WRITE = "knowledge_write"
    CASES_READ = "cases_read"
    RUN_CASES = "run_cases"
    GET_STATUS = "get_status"
    DIAGNOSE = "diagnose"
    CASE_EDIT = "case_edit"
    FIRMWARE_EDIT = "firmware_edit"
    VCS_COMMIT = "vcs_commit"


class PermissionDenied(PermissionError):
    """Raised when a caller profile lacks a required capability."""

    def __init__(self, capability: Capability, profile: str, action: str = "") -> None:
        self.capability = capability
        self.profile = profile
        self.action = action
        detail = f"permission denied: profile {profile!r} lacks capability {capability.value}"
        if action:
            detail += f" ({action})"
        super().__init__(detail)


@dataclass(frozen=True)
class PermissionProfile:
    name: str
    capabilities: frozenset[Capability] = field(default_factory=frozenset)

    @classmethod
    def of(cls, name: str, *capabilities: Capability) -> "PermissionProfile":
        return cls(name=name, capabilities=frozenset(capabilities))

    def allows(self, capability: Capability) -> bool:
        return capability in self.capabilities

    def require(self, capability: Capability, action: str = "") -> None:
        if not self.allows(capability):
            raise PermissionDenied(capability, self.name, action)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "capabilities": sorted(c.value for c in self.capabilities),
        }


# Web chat assistant: can read the knowledge base, list/run cases, read status
# and diagnose. Never knowledge writes, source edits or VCS operations.
CHAT_PROFILE = PermissionProfile.of(
    "chat",
    Capability.KNOWLEDGE_READ,
    Capability.CASES_READ,
    Capability.RUN_CASES,
    Capability.GET_STATUS,
    Capability.DIAGNOSE,
)

# A run launched from an operator surface (Web run button / CLI).
OPERATOR_PROFILE = PermissionProfile.of(
    "operator",
    Capability.KNOWLEDGE_READ,
    Capability.CASES_READ,
    Capability.RUN_CASES,
    Capability.GET_STATUS,
    Capability.DIAGNOSE,
)

# Diagnosis-only helper.
DIAGNOSE_PROFILE = PermissionProfile.of(
    "diagnose",
    Capability.KNOWLEDGE_READ,
    Capability.CASES_READ,
    Capability.DIAGNOSE,
)

# Manual knowledge editor (Web knowledge page routes).
KNOWLEDGE_EDITOR_PROFILE = PermissionProfile.of(
    "knowledge_editor",
    Capability.KNOWLEDGE_READ,
    Capability.KNOWLEDGE_WRITE,
)

# Operator-launched runs may hold scoped code-edit capabilities while
# diagnosing failures, but only when the project explicitly enables
# run_policy.allow_diagnose_edits. Never knowledge writes or VCS commits.
REMEDIATION_PROFILE = PermissionProfile.of(
    "operator_remediation",
    Capability.KNOWLEDGE_READ,
    Capability.CASES_READ,
    Capability.RUN_CASES,
    Capability.GET_STATUS,
    Capability.DIAGNOSE,
    Capability.CASE_EDIT,
    Capability.FIRMWARE_EDIT,
)


def resolve_run_profile(profile: PermissionProfile | None, *,
                        allow_diagnose_edits: bool) -> PermissionProfile:
    """Resolve the effective run profile without letting chat escalate.

    Only an operator-started run can be promoted to the remediation profile
    when the project policy enables code edits. Chat-triggered runs always
    keep CHAT_PROFILE regardless of the project switch.
    """
    base = profile or OPERATOR_PROFILE
    if (base is OPERATOR_PROFILE or base.name == "operator") and allow_diagnose_edits:
        return REMEDIATION_PROFILE
    return base
