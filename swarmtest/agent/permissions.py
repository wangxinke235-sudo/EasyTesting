"""Explicit permission profiles for agents and web services.

Default-deny: sensitive operations require a caller to hold the matching
permission. The chat assistant never holds KNOWLEDGE_WRITE or code-edit/VCS
permissions; knowledge-base mutations are only reachable through the manual
knowledge editor profile used by the web knowledge routes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Permission(str, Enum):
    KNOWLEDGE_READ = "knowledge_read"
    KNOWLEDGE_WRITE = "knowledge_write"
    CASES_READ = "cases_read"
    CASES_RUN = "cases_run"
    RUN_STATUS_READ = "run_status_read"
    DIAGNOSE_RUN = "diagnose_run"
    CASE_SCRIPT_EDIT = "case_script_edit"
    FIRMWARE_SOURCE_EDIT = "firmware_source_edit"
    VCS_COMMIT = "vcs_commit"


class ProfileId(str, Enum):
    CHAT = "chat"
    OPERATOR = "operator"
    DIAGNOSE = "diagnose"
    KNOWLEDGE_EDITOR = "knowledge_editor"
    OPERATOR_EDIT = "operator_edit"


def _profile_id_value(profile_id: ProfileId | str) -> str:
    return profile_id.value if isinstance(profile_id, ProfileId) else str(profile_id)


class PermissionDenied(PermissionError):
    """Raised when a caller profile lacks a required permission."""

    def __init__(self, permission: Permission, profile_id: ProfileId | str,
                 action: str = "") -> None:
        self.permission = permission
        self.profile_id = profile_id
        self.action = action
        detail = (
            f"permission denied: profile {_profile_id_value(profile_id)!r} "
            f"lacks permission {permission.value}"
        )
        if action:
            detail += f" ({action})"
        super().__init__(detail)


@dataclass(frozen=True)
class PermissionProfile:
    id: ProfileId
    permissions: frozenset[Permission] = field(default_factory=frozenset)

    @classmethod
    def of(cls, profile_id: ProfileId, *permissions: Permission) -> "PermissionProfile":
        return cls(id=profile_id, permissions=frozenset(permissions))

    def allows(self, permission: Permission) -> bool:
        return permission in self.permissions

    def require(self, permission: Permission, action: str = "") -> None:
        if not self.allows(permission):
            raise PermissionDenied(permission, self.id, action)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id.value,
            "permissions": sorted(p.value for p in self.permissions),
        }


_BASE_RUN_PERMISSIONS = (
    Permission.KNOWLEDGE_READ,
    Permission.CASES_READ,
    Permission.CASES_RUN,
    Permission.RUN_STATUS_READ,
    Permission.DIAGNOSE_RUN,
)

# Web chat assistant: can read the knowledge base, list/run cases, read status
# and diagnose. Never knowledge writes, source edits or VCS operations.
CHAT_PROFILE = PermissionProfile.of(ProfileId.CHAT, *_BASE_RUN_PERMISSIONS)

# A run launched from an operator surface (Web run button / CLI).
OPERATOR_PROFILE = PermissionProfile.of(ProfileId.OPERATOR, *_BASE_RUN_PERMISSIONS)

# Diagnosis-only helper.
DIAGNOSE_PROFILE = PermissionProfile.of(
    ProfileId.DIAGNOSE,
    Permission.KNOWLEDGE_READ,
    Permission.CASES_READ,
    Permission.DIAGNOSE_RUN,
)

# Manual knowledge editor (Web knowledge page routes).
KNOWLEDGE_EDITOR_PROFILE = PermissionProfile.of(
    ProfileId.KNOWLEDGE_EDITOR,
    Permission.KNOWLEDGE_READ,
    Permission.KNOWLEDGE_WRITE,
)

# Operator-launched runs may hold scoped code-edit permissions while
# diagnosing failures, but only when the project explicitly enables
# run_policy.allow_diagnose_edits. Never knowledge writes or VCS commits.
OPERATOR_EDIT_PROFILE = PermissionProfile.of(
    ProfileId.OPERATOR_EDIT,
    *_BASE_RUN_PERMISSIONS,
    Permission.CASE_SCRIPT_EDIT,
    Permission.FIRMWARE_SOURCE_EDIT,
)


def resolve_run_profile(profile: PermissionProfile | None, *,
                        allow_diagnose_edits: bool) -> PermissionProfile:
    """Resolve the effective run profile without letting chat escalate.

    Only an operator-started run can be promoted to the operator-edit profile
    when the project policy enables code edits. Chat-triggered runs always
    keep CHAT_PROFILE regardless of the project switch.
    """
    base = profile or OPERATOR_PROFILE
    if base.id is ProfileId.OPERATOR and allow_diagnose_edits:
        return OPERATOR_EDIT_PROFILE
    return base
