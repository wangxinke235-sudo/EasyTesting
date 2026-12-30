"""Controlled code-edit gateway for diagnosis-time remediation tools.

Only project case scripts (under ``cases/``) and firmware source files can be
edited, and only when the run's permission profile carries CASE_SCRIPT_EDIT or
FIRMWARE_SOURCE_EDIT. Edits use exact single-occurrence text replacement, never run
shell/git commands, and are always scoped inside the configured roots. The
WorkspaceGuard snapshots the same roots before the run and restores them after
the run, backing up the resulting diff as a patch.
"""
from __future__ import annotations

import ast
import base64
import fnmatch
import hashlib
import inspect
import json
import uuid
from pathlib import Path
from typing import Any, Callable

import yaml

from ..framework.config import PlatformConfig
from .permissions import Permission, PermissionDenied, PermissionProfile

MAX_EDIT_FILE_BYTES = 1_000_000
CASE_SUFFIX = ".py"
FIRMWARE_EXCLUDED_DEFAULTS = ("build", "out", "artifacts")
HIDDEN_REJECT_PARTS = {"__pycache__", ".git", ".hg", ".svn", ".pytest_cache"}
# Build scripts / constraints are never firmware source edits: an agent must
# not change how the firmware is compiled or what pins it to the board.
FIRMWARE_PROTECTED_FILES = (
    "Makefile", "makefile", "GNUmakefile", "CMakeLists.txt",
    "*.mk", "*.cmake", "*.xdc", "*.sdc", "*.ld", "*.lds", "*.dts", "*.dtsi",
)
FIRMWARE_PROTECTED_DIRS = ("build", "out", "artifacts", "scripts", "cmake")
# Paths whose edits are treated as high risk (require explicit approval).
FIRMWARE_HIGH_RISK_PATTERNS = ("src/driver/*", "src/drivers/*", "src/core/*", "drivers/*")
SYNTAX_SUFFIXES = {".py", ".yaml", ".yml", ".json"}


class EditGatewayError(ValueError):
    """Raised for invalid paths, unsupported files or failed text replacement."""


class PatchApplyError(RuntimeError):
    """Raised when a reviewed patch cannot be safely applied.

    Attributes:
        status_code: HTTP-style status (409 conflict, 400 invalid, 404 missing).
    """

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        self.status_code = status_code
        super().__init__(message)


class EditGateway:
    """Scoped read/edit facade used by diagnosis tools."""

    def __init__(
        self,
        *,
        profile: PermissionProfile,
        project_root: Path | None = None,
        firmware_root: Path | None = None,
        firmware_excluded: tuple[str, ...] = (),
        firmware_allow: tuple[str, ...] = (),
        firmware_deny: tuple[str, ...] = (),
        max_edit_lines: int = 40,
        max_edit_files: int = 4,
        audit: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.profile = profile
        self._audit_cb = audit
        self.project_root = Path(project_root).resolve() if project_root else None
        self.case_root = ((self.project_root / "cases").resolve()
                          if self.project_root and (self.project_root / "cases").is_dir() else None)
        self.firmware_root = Path(firmware_root).resolve() if firmware_root else None
        if self.firmware_root is not None and not self.firmware_root.is_dir():
            self.firmware_root = None
        self.firmware_excluded = tuple(
            str(p).strip().strip("/") for p in firmware_excluded if str(p).strip().strip("/")
        )
        scope = profile.scope
        self.firmware_allow = tuple(
            p for p in (firmware_allow or (scope.firmware_allow if scope else ()))
            if str(p).strip().strip("/")
        )
        self.firmware_deny = tuple(
            p for p in (firmware_deny or (scope.firmware_deny if scope else ()))
            if str(p).strip().strip("/")
        )
        self.max_edit_lines = max(0, int(max_edit_lines or 0))
        self.max_edit_files = max(0, int(max_edit_files or 0))
        self.high_risk_edits = bool(scope.high_risk_edits) if scope else False
        self.edits: list[dict[str, Any]] = []
        self.audit_log: list[dict[str, Any]] = []
        self._files_edited: set[str] = set()
        self._lines_changed = 0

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

    @staticmethod
    def _matches_any(rel: str, patterns: tuple[str, ...]) -> bool:
        for pat in patterns:
            pat = str(pat).strip().strip("/")
            if not pat:
                continue
            if rel == pat or rel.startswith(pat + "/"):
                return True
            if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(Path(rel).name, pat):
                return True
        return False

    def _firmware_edit_allowed(self, rel: str) -> str | None:
        """Return a denial reason if a firmware path is outside the project scope."""
        parts = rel.split("/")
        if any(p in HIDDEN_REJECT_PARTS or p.startswith(".") for p in parts):
            return f"hidden path not editable: {rel}"
        if self._firmware_excluded(rel) or any(
                rel == d or rel.startswith(d + "/") for d in FIRMWARE_PROTECTED_DIRS):
            return f"build/artifact/script path not editable: {rel}"
        if self._matches_any(rel, FIRMWARE_PROTECTED_FILES):
            return f"build/constraint file is protected: {rel}"
        if self.firmware_allow and not self._matches_any(rel, self.firmware_allow):
            return (f"path outside project firmware allowlist "
                    f"({', '.join(self.firmware_allow)}): {rel}")
        if self.firmware_deny and self._matches_any(rel, self.firmware_deny):
            return f"path is in project firmware denylist: {rel}"
        return None

    def is_high_risk(self, scope: str, rel: str, old_text: str, new_text: str) -> bool:
        if scope == "firmware" and self._matches_any(rel, FIRMWARE_HIGH_RISK_PATTERNS):
            return True
        old_lines = old_text.count("\n") + (0 if old_text.endswith("\n") else 1)
        new_lines = new_text.count("\n") + (0 if new_text.endswith("\n") else 1)
        return max(old_lines, new_lines) > max(10, self.max_edit_lines // 2)

    def _audit(self, action: str, scope: str, rel: str, *,
               ok: bool = True, reason: str = "", step_id: str = "",
               context: str = "", **extra: Any) -> None:
        entry: dict[str, Any] = {
            "action": action, "scope": scope, "path": rel, "ok": ok,
            "reason": reason, "step_id": step_id, "context": context[:200] if context else "",
            "profile": self.profile.id.value, **extra,
        }
        self.audit_log.append(entry)
        if self._audit_cb is not None:
            try:
                self._audit_cb(entry)
            except Exception:  # noqa: BLE001 - audit must never break editing
                pass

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
            if any(parts[0] == d for d in ("base_cases", "core")):
                raise EditGatewayError(f"shared/core case directory is read-only: {parts[0]}")
        else:
            rel_check = "/".join(parts)
            reason = self._firmware_edit_allowed(rel_check)
            if reason:
                raise EditGatewayError(reason)
        # Resolve symlinks on every intermediate segment and reject escape.
        target = (root / Path(*parts))
        try:
            resolved = target.resolve(strict=False)
        except OSError as exc:
            raise EditGatewayError(f"cannot resolve path: {exc}") from exc
        if resolved == root or root not in resolved.parents:
            raise EditGatewayError("path must stay inside the allowed directory")
        if target.is_symlink() or resolved != target.absolute():
            raise EditGatewayError("symlink targets are not editable")
        # Also reject any symlinked parent directory inside the root.
        cur = target.parent
        while cur != root and root in cur.parents:
            if cur.is_symlink():
                raise EditGatewayError("symlinked directories are not editable")
            cur = cur.parent
        rel_out = resolved.relative_to(root).as_posix()
        if scope == "firmware":
            reason = self._firmware_edit_allowed(rel_out)
            if reason:
                raise EditGatewayError(reason)
        return resolved, rel_out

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

    @staticmethod
    def _syntax_error(rel: str, text: str) -> str | None:
        suffix = Path(rel).suffix.lower()
        if suffix == ".py":
            try:
                ast.parse(text)
            except SyntaxError as exc:
                return f"syntax error: line {exc.lineno}: {exc.msg}"
            return None
        if suffix in (".yaml", ".yml"):
            try:
                yaml.safe_load(text)
            except yaml.YAMLError as exc:
                return f"YAML syntax error: {exc}"
            return None
        if suffix == ".json":
            try:
                json.loads(text)
            except json.JSONDecodeError as exc:
                return f"JSON syntax error: line {exc.lineno}: {exc.msg}"
            return None
        return None

    def apply_edit(self, scope: str, rel: Any, old_text: Any, new_text: Any, *,
                   step_id: str = "", context: str = "") -> dict[str, Any]:
        try:
            target, rel_out = self._resolve(scope, rel)
        except EditGatewayError as exc:
            self._audit("edit_denied", scope, str(rel or ""), ok=False, reason=str(exc),
                        step_id=step_id, context=context)
            raise
        if not isinstance(old_text, str) or old_text == "":
            raise EditGatewayError("old_text must be a non-empty string")
        if not isinstance(new_text, str):
            raise EditGatewayError("new_text must be a string")
        if old_text == new_text:
            raise EditGatewayError("old_text and new_text are identical")
        display = self._display(scope, rel_out)
        # Diff budget: per-edit replacement lines + per-run changed lines/files.
        old_lines = old_text.count("\n") + (0 if old_text.endswith("\n") else 1)
        new_lines = new_text.count("\n") + (0 if new_text.endswith("\n") else 1)
        delta_lines = max(old_lines, new_lines)
        if self.max_edit_files and rel_out not in self._files_edited and \
                len(self._files_edited) >= self.max_edit_files:
            reason = (f"edit budget exceeded: at most {self.max_edit_files} files per run; "
                      f"already edited {sorted(self._files_edited)}")
            self._audit("edit_denied", scope, rel_out, ok=False, reason=reason,
                        step_id=step_id, context=context)
            raise EditGatewayError(reason)
        if self.max_edit_lines and self._lines_changed + delta_lines > self.max_edit_lines:
            reason = (f"edit budget exceeded: at most {self.max_edit_lines} changed lines "
                      f"per run (used {self._lines_changed}, this edit {delta_lines})")
            self._audit("edit_denied", scope, rel_out, ok=False, reason=reason,
                        step_id=step_id, context=context)
            raise EditGatewayError(reason)
        if self.is_high_risk(scope, rel_out, old_text, new_text) and not self.high_risk_edits:
            reason = (f"high-risk edit requires explicit approval: {display} "
                      "(core driver path or large diff; enable run_policy.high_risk_edits)")
            self._audit("edit_denied", scope, rel_out, ok=False, reason=reason,
                        step_id=step_id, context=context, high_risk=True)
            raise EditGatewayError(reason)
        text, before = self._read_text(target, label=f"{scope} file")
        occurrences = text.count(old_text)
        if occurrences == 0:
            raise EditGatewayError("old_text not found in file")
        if occurrences > 1:
            raise EditGatewayError(
                f"old_text matches {occurrences} locations; provide more surrounding context")
        updated = text.replace(old_text, new_text, 1)
        syntax_err = self._syntax_error(rel_out, updated)
        if syntax_err:
            reason = f"refused invalid edit to {display}: {syntax_err}"
            self._audit("edit_denied", scope, rel_out, ok=False, reason=reason,
                        step_id=step_id, context=context)
            raise EditGatewayError(reason)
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
            "display": display,
            "action": "modified",
            "bytes_before": len(before),
            "bytes_after": len(after),
            "lines_changed": delta_lines,
        }
        self._files_edited.add(rel_out)
        self._lines_changed += delta_lines
        self.edits.append(record)
        self._audit("edit", scope, rel_out, ok=True, step_id=step_id, context=context,
                    lines_changed=delta_lines, display=display)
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
    audit: Callable[[dict[str, Any]], None] | None = None,
) -> EditGateway:
    """Build an edit gateway for the active project workspace and firmware repo."""
    project_root: Path | None = None
    project_name = project
    try:
        from ..framework.project import load_project
        proj = load_project(project)
        project_name = proj.name
        project_root = proj.root.resolve()
    except FileNotFoundError:
        project_root = None
    scope_project = profile.scope.project_id if profile.scope else ""
    if scope_project and project_name and scope_project != project_name:
        # Scope binding prevents cross-project edits even if a caller passes
        # another project name; expose no editable roots at all.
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
    policy = config.run_policy or {}
    return EditGateway(
        profile=profile,
        project_root=project_root,
        firmware_root=firmware_root,
        firmware_excluded=tuple(deduped),
        firmware_allow=tuple(str(p) for p in policy.get("firmware_edit_allow") or ()),
        firmware_deny=tuple(str(p) for p in policy.get("firmware_edit_deny") or ()),
        max_edit_lines=int(policy.get("edit_max_lines", 40) or 0),
        max_edit_files=int(policy.get("edit_max_files", 4) or 0),
        audit=audit,
    )


# ---- reviewed patch application -------------------------------------------

def _resolve_patch_targets(root: Path, files: list[dict[str, Any]]) -> dict[str, tuple[Path, str]]:
    """Resolve patch file entries back to workspace/firmware paths safely."""
    root = root.resolve()
    out: dict[str, tuple[Path, str]] = {}
    for entry in files:
        display = str(entry.get("display") or "")
        rel = str(entry.get("path") or "").strip().replace("\\", "/")
        if not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in rel.split("/")):
            raise PatchApplyError(f"invalid patch file path: {display or rel}", status_code=400)
        if any(p in HIDDEN_REJECT_PARTS or p.startswith(".") for p in rel.split("/")):
            raise PatchApplyError(f"patch touches protected path: {display or rel}", status_code=400)
        target = (root / Path(*rel.split("/")))
        try:
            resolved = target.resolve(strict=False)
        except OSError as exc:
            raise PatchApplyError(f"cannot resolve {rel}: {exc}", status_code=400) from exc
        if resolved == root or root not in resolved.parents:
            raise PatchApplyError(f"patch path escapes target root: {display or rel}", status_code=400)
        if target.is_symlink() or resolved != target.absolute():
            raise PatchApplyError(f"symlink targets are not patchable: {display or rel}", status_code=400)
        cur = target.parent
        while cur != root and root in cur.parents:
            if cur.is_symlink():
                raise PatchApplyError(f"symlinked directories are not patchable: {display or rel}",
                                      status_code=400)
            cur = cur.parent
        out[rel] = (resolved, display)
    return out


def apply_reviewed_patch(
    *,
    patch: dict[str, Any],
    workspace_root: Path | None,
    firmware_root: Path | None,
) -> dict[str, Any]:
    """Apply a captured run patch after human review, with baseline hash checks.

    Refuses binary/truncated patches. For every file the current on-disk
    content hash must match the baseline recorded when the patch was captured
    (``files[].before_sha256``); otherwise the whole apply is rejected with a
    conflict and nothing is written. All new contents are computed and staged
    in memory before any write, so a failure leaves the workspace untouched.
    """
    if patch.get("truncated"):
        raise PatchApplyError("patch diff was truncated and cannot be applied", status_code=400)
    files = patch.get("files") or []
    if not files:
        raise PatchApplyError("patch has no files", status_code=400)
    for f in files:
        if f.get("binary"):
            raise PatchApplyError(
                f"binary file cannot be applied automatically: {f.get('display') or f.get('path')}",
                status_code=400)
    by_root: dict[str, list[dict[str, Any]]] = {}
    for f in files:
        by_root.setdefault(str(f.get("root") or ""), []).append(f)
    roots = {"workspace": workspace_root, "firmware": firmware_root}
    # Each plan entry: (root, target, new_bytes_or_None_for_delete, display)
    plans: list[tuple[Path, Path, bytes | None, str]] = []
    for kind, entries in by_root.items():
        root = roots.get(kind)
        if root is None:
            raise PatchApplyError(f"target root for {kind!r} is not available", status_code=400)
        root = Path(root).resolve()
        targets = _resolve_patch_targets(root, entries)
        for f in entries:
            rel = str(f.get("path") or "").replace("\\", "/")
            target, display = targets[rel]
            label = display or rel
            current_sha = None
            if target.is_file():
                current_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            expected_before = f.get("before_sha256")
            if expected_before is None and f.get("before_exists") is None:
                raise PatchApplyError(
                    f"patch lacks baseline hash for {label}; cannot verify safety",
                    status_code=409)
            if expected_before != current_sha:
                raise PatchApplyError(
                    f"file changed since the patch was captured: {label}", status_code=409)
            action = str(f.get("action") or "modified")
            if action == "deleted":
                plans.append((root, target, None, label))
                continue
            after_sha = f.get("after_sha256")
            raw = f.get("after_content_b64")
            if after_sha is None or not isinstance(raw, str):
                raise PatchApplyError(f"patch lacks target content for {label}", status_code=400)
            data = base64.b64decode(raw.encode("ascii"))
            if hashlib.sha256(data).hexdigest() != after_sha:
                raise PatchApplyError(
                    f"patch content checksum mismatch for {label}", status_code=400)
            plans.append((root, target, data, label))
    # Write only after every check passed.
    applied: list[str] = []
    for root, target, data, display in plans:
        if data is None:
            if target.exists():
                target.unlink()
                parent = target.parent
                while parent != root and root in parent.parents:
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.apply-{uuid.uuid4().hex[:8]}.tmp")
            try:
                tmp.write_bytes(data)
                tmp.replace(target)
            except OSError:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise
        applied.append(display)
    return {"applied": applied, "files": len(applied)}
