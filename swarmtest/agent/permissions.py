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


@dataclass(frozen=True)
class PermissionScope:
    """Resource scope bound to a profile at run start (immutable thereafter).

    - ``project_id`` pins the run to one project workspace; the edit gateway
      rejects edits when the requested project differs.
    - ``firmware_allow`` / ``firmware_deny`` are project-supplied path
      prefixes/glob patterns for firmware source edits (empty allow = all
      non-denied paths allowed).
    - ``high_risk_edits`` enables edits classified as high risk (core driver
      paths or large diffs); default False keeps them behind a manual gate.
    """

    project_id: str = ""
    firmware_allow: tuple[str, ...] = ()
    firmware_deny: tuple[str, ...] = ()
    high_risk_edits: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "firmware_allow": list(self.firmware_allow),
            "firmware_deny": list(self.firmware_deny),
            "high_risk_edits": self.high_risk_edits,
        }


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
                 action: str = "", reason: str = "") -> None:
        self.permission = permission
        self.profile_id = profile_id
        self.action = action
        self.reason = reason
        detail = (
            f"permission denied: profile {_profile_id_value(profile_id)!r} "
            f"lacks permission {permission.value}"
        )
        if action:
            detail += f" ({action})"
        if reason:
            detail += f": {reason}"
        super().__init__(detail)


@dataclass(frozen=True)
class PermissionProfile:
    id: ProfileId
    permissions: frozenset[Permission] = field(default_factory=frozenset)
    scope: PermissionScope | None = None

    def __post_init__(self) -> None:
        edit_perms = {Permission.CASE_SCRIPT_EDIT, Permission.FIRMWARE_SOURCE_EDIT}
        if self.permissions & edit_perms and self.id is not ProfileId.OPERATOR_EDIT:
            raise ValueError(
                f"profile {self.id.value!r} may not hold code-edit permissions")

    @classmethod
    def of(cls, profile_id: ProfileId, *permissions: Permission,
           scope: PermissionScope | None = None) -> "PermissionProfile":
        return cls(id=profile_id, permissions=frozenset(permissions), scope=scope)

    def allows(self, permission: Permission) -> bool:
        return permission in self.permissions

    def with_scope(self, scope: PermissionScope) -> "PermissionProfile":
        """Return a copy bound to a resource scope (never mutates self)."""
        return PermissionProfile(id=self.id, permissions=self.permissions, scope=scope)

    def require(self, permission: Permission, action: str = "",
                reason: str = "") -> None:
        if not self.allows(permission):
            raise PermissionDenied(permission, self.id, action, reason)

    def require_project(self, project_id: str, action: str = "") -> None:
        """Enforce that the scoped project matches the requested one."""
        if self.scope is not None and self.scope.project_id and project_id != self.scope.project_id:
            raise PermissionDenied(
                Permission.CASE_SCRIPT_EDIT, self.id, action,
                reason=f"profile bound to project {self.scope.project_id!r}, requested {project_id!r}",
            )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id.value,
            "permissions": sorted(p.value for p in self.permissions),
        }
        if self.scope is not None:
            out["scope"] = self.scope.to_dict()
        return out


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
                        allow_diagnose_edits: bool,
                        project_id: str = "",
                        firmware_allow: tuple[str, ...] | list[str] = (),
                        firmware_deny: tuple[str, ...] | list[str] = (),
                        high_risk_edits: bool = False) -> PermissionProfile:
    """Resolve the effective run profile once, at run start.

    Only an operator-started run can be promoted to the operator-edit profile
    when the project policy enables code edits. Chat-triggered runs always
    keep CHAT_PROFILE regardless of the project switch. The returned profile is
    immutable and may carry a project/resource scope binding; nothing in the
    run (tools, LLM output, logs) can change it afterwards.
    """
    base = profile or OPERATOR_PROFILE
    if base.id is ProfileId.OPERATOR and allow_diagnose_edits:
        if not project_id and not firmware_allow and not firmware_deny and not high_risk_edits:
            return OPERATOR_EDIT_PROFILE
        scope = PermissionScope(
            project_id=str(project_id or ""),
            firmware_allow=tuple(str(p) for p in firmware_allow),
            firmware_deny=tuple(str(p) for p in firmware_deny),
            high_risk_edits=bool(high_risk_edits),
        )
        return OPERATOR_EDIT_PROFILE.with_scope(scope)
    return base
