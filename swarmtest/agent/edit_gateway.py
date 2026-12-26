"""Controlled code-edit gateway for diagnosis-time remediation tools.

Only project case scripts (under ``cases/``) and firmware source files can be
edited, and only when the run's permission profile carries CASE_SCRIPT_EDIT or
FIRMWARE_SOURCE_EDIT. Edits use exact single-occurrence text replacement, never run
shell/git commands, and are always scoped inside the configured roots. The
WorkspaceGuard snapshots the same roots before the run and restores them after
the run, backing up the resulting diff as a patch.
"""
from __future__ import annotations

import inspect
import uuid
from pathlib import Path
from typing import Any

from ..framework.config import PlatformConfig
from .permissions import Permission, PermissionDenied, PermissionProfile

MAX_EDIT_FILE_BYTES = 1_000_000
CASE_SUFFIX = ".py"
FIRMWARE_EXCLUDED_DEFAULTS = ("build", "out", "artifacts")
HIDDEN_REJECT_PARTS = {"__pycache__", ".git", ".hg", ".svn", ".pytest_cache"}


class EditGatewayError(ValueError):
    """Raised for invalid paths, unsupported files or failed text replacement."""


class EditGateway:
    """Scoped read/edit facade used by diagnosis tools."""

    def __init__(
        self,
        *,
        profile: PermissionProfile,
        project_root: Path | None = None,
        firmware_root: Path | None = None,
        firmware_excluded: tuple[str, ...] = (),
    ) -> None:
        self.profile = profile
        self.project_root = Path(project_root).resolve() if project_root else None
        self.case_root = ((self.project_root / "cases").resolve()
                          if self.project_root and (self.project_root / "cases").is_dir() else None)
        self.firmware_root = Path(firmware_root).resolve() if firmware_root else None
        if self.firmware_root is not None and not self.firmware_root.is_dir():
            self.firmware_root = None
        self.firmware_excluded = tuple(
            str(p).strip().strip("/") for p in firmware_excluded if str(p).strip().strip("/")
        )
        self.edits: list[dict[str, Any]] = []

    def available_scopes(self) -> list[str]:
        scopes: list[str] = []
        if self.allows("case"):
            scopes.append("case")
        if self.allows("firmware"):
            scopes.append("firmware")
        return scopes

    def allows(self, scope: str) -> bool:
        if scope == "case":
            return self.case_root is not None and self.profile.allows(Permission.CASE_SCRIPT_EDIT)
        if scope == "firmware":
            return self.firmware_root is not None and self.profile.allows(
                Permission.FIRMWARE_SOURCE_EDIT)
        return False

    def _require_scope(self, scope: str) -> Path:
        permission = {
            "case": Permission.CASE_SCRIPT_EDIT,
            "firmware": Permission.FIRMWARE_SOURCE_EDIT,
        }.get(scope)
        if permission is None:
            raise EditGatewayError(f"unknown edit scope: {scope!r}")
        self.profile.require(permission, f"edit {scope}")
        root = self.case_root if scope == "case" else self.firmware_root
        if root is None:
            label = "project cases/ directory" if scope == "case" else "firmware repository"
            raise EditGatewayError(f"{label} is not available")
        return root

    @staticmethod
    def _parts(rel: Any) -> list[str]:
        raw = str(rel or "").strip().replace("\\", "/")
        if not raw or raw.startswith("/"):
            raise EditGatewayError("path must be a non-empty relative path")
        parts = [p for p in raw.split("/") if p not in ("", ".")]
        if not parts or any(p == ".." for p in parts):
            raise EditGatewayError("path must not escape the allowed directory")
        return parts

    def _firmware_excluded(self, rel: str) -> bool:
        for pref in self.firmware_excluded:
            if rel == pref or rel.startswith(pref + "/"):
                return True
        return False

    def _resolve(self, scope: str, rel: Any) -> tuple[Path, str]:
        root = self._require_scope(scope)
        parts = self._parts(rel)
        if scope == "case" and parts[0] == "cases" and len(parts) > 1:
            parts = parts[1:]
        if scope == "case":
            if any(p in HIDDEN_REJECT_PARTS or p.startswith(".") for p in parts):
                raise EditGatewayError(f"hidden path not editable: {'/'.join(parts)}")
            if Path(parts[-1]).suffix != CASE_SUFFIX:
                raise EditGatewayError("only case scripts (*.py) can be edited")
        else:
            if any(p in HIDDEN_REJECT_PARTS or p.startswith(".") for p in parts):
                raise EditGatewayError(f"hidden path not editable: {'/'.join(parts)}")
            rel_check = "/".join(parts)
            if self._firmware_excluded(rel_check):
                raise EditGatewayError(f"build/artifact path not editable: {rel_check}")
        target = (root / Path(*parts)).resolve()
        if target == root or root not in target.parents:
            raise EditGatewayError("path must stay inside the allowed directory")
        if target.is_symlink():
            raise EditGatewayError("symlink targets are not editable")
        rel_out = target.relative_to(root).as_posix()
        if scope == "firmware" and self._firmware_excluded(rel_out):
            raise EditGatewayError(f"build/artifact path not editable: {rel_out}")
        return target, rel_out

    @staticmethod
    def _read_text(target: Path, *, label: str) -> tuple[str, bytes]:
        if target.is_symlink():
            raise EditGatewayError("symlink targets are not editable")
        if not target.is_file():
            raise EditGatewayError(f"{label} not found: {target.name}")
        try:
            size = target.stat().st_size
        except OSError as exc:
            raise EditGatewayError(f"cannot stat {label}: {exc}") from exc
        if size > MAX_EDIT_FILE_BYTES:
            raise EditGatewayError(
                f"{label} exceeds max editable size ({MAX_EDIT_FILE_BYTES} bytes)")
        try:
            raw = target.read_bytes()
        except OSError as exc:
            raise EditGatewayError(f"cannot read {label}: {exc}") from exc
        if b"\0" in raw[:8000]:
            raise EditGatewayError(f"{label} is binary and cannot be edited")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise EditGatewayError(f"{label} is not valid UTF-8") from exc
        return text, raw

    @staticmethod
    def _display(scope: str, rel: str) -> str:
        return f"workspace/cases/{rel}" if scope == "case" else f"firmware/{rel}"

    def read_file(self, scope: str, rel: Any) -> dict[str, Any]:
        target, rel_out = self._resolve(scope, rel)
        text, _ = self._read_text(target, label=f"{scope} file")
        return {
            "scope": scope,
            "path": rel_out,
            "display": self._display(scope, rel_out),
            "content": text,
        }

    def apply_edit(self, scope: str, rel: Any, old_text: Any, new_text: Any) -> dict[str, Any]:
        target, rel_out = self._resolve(scope, rel)
        if not isinstance(old_text, str) or old_text == "":
            raise EditGatewayError("old_text must be a non-empty string")
        if not isinstance(new_text, str):
            raise EditGatewayError("new_text must be a string")
        if old_text == new_text:
            raise EditGatewayError("old_text and new_text are identical")
        text, before = self._read_text(target, label=f"{scope} file")
        occurrences = text.count(old_text)
        if occurrences == 0:
            raise EditGatewayError("old_text not found in file")
        if occurrences > 1:
            raise EditGatewayError(
                f"old_text matches {occurrences} locations; provide more surrounding context")
        updated = text.replace(old_text, new_text, 1)
        after = updated.encode("utf-8")
        if len(after) > MAX_EDIT_FILE_BYTES:
            raise EditGatewayError(
                f"edited file would exceed max editable size ({MAX_EDIT_FILE_BYTES} bytes)")
        tmp = target.with_name(f".{target.name}.edit-{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_bytes(after)
            tmp.replace(target)
        except OSError as exc:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise EditGatewayError(f"cannot write {scope} file: {exc}") from exc
        record = {
            "scope": scope,
            "path": rel_out,
            "display": self._display(scope, rel_out),
            "action": "modified",
            "bytes_before": len(before),
            "bytes_after": len(after),
        }
        self.edits.append(record)
        return dict(record)

    def case_relative_for_class(self, cls: type) -> str | None:
        """Return the case file path relative to cases/ for a registered class."""
        if self.case_root is None:
            return None
        try:
            source = inspect.getsourcefile(cls)
        except (OSError, TypeError):
            return None
        if not source:
            return None
        try:
            path = Path(source).resolve()
            if self.case_root not in path.parents:
                return None
            return path.relative_to(self.case_root).as_posix()
        except OSError:
            return None


def build_edit_gateway(
    config: PlatformConfig,
    *,
    profile: PermissionProfile,
    project: str | None = None,
    repo_root: Path | None = None,
) -> EditGateway:
    """Build an edit gateway for the active project workspace and firmware repo."""
    project_root: Path | None = None
    try:
        from ..framework.project import load_project
        proj = load_project(project)
        project_root = proj.root.resolve()
    except FileNotFoundError:
        project_root = None
    firmware_root: Path | None = None
    excluded: list[str] = list(FIRMWARE_EXCLUDED_DEFAULTS)
    try:
        from ..framework.firmware import FirmwareWorkflow
        wf = FirmwareWorkflow(config.firmware, repo_root=repo_root)
        if wf.repo_dir.is_dir():
            firmware_root = wf.repo_dir
        artifacts_dir = getattr(config.firmware, "artifacts_dir", "") or ""
        if artifacts_dir:
            try:
                ad = Path(artifacts_dir)
                if ad.is_absolute() and firmware_root is not None:
                    if firmware_root in ad.resolve().parents:
                        excluded.append(ad.resolve().relative_to(firmware_root).as_posix())
                elif not ad.is_absolute():
                    excluded.append(ad.as_posix())
            except OSError:
                pass
    except Exception:  # noqa: BLE001 - missing firmware repo must not break diagnosis
        firmware_root = None
    deduped: list[str] = []
    for pref in excluded:
        pref = pref.strip().strip("/")
        if pref and pref not in deduped:
            deduped.append(pref)
    return EditGateway(
        profile=profile,
        project_root=project_root,
        firmware_root=firmware_root,
        firmware_excluded=tuple(deduped),
    )
