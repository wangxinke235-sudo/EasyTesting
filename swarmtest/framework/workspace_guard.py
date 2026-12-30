"""Run-scoped snapshot/restore guard for protected workspace and firmware files.

Every agent run snapshots the project's case scripts / knowledge / metadata and
the configured firmware repository before execution, records a unified diff of
anything modified during the run, then restores the original state when the
run ends (success, failure, cancellation or exception). Pre-existing dirty
files in a git firmware repo are preserved; no git write command is ever run.
HEAD/branch/index changes are reported as vcs violations and never auto-reset.
"""
from __future__ import annotations

import base64
import difflib
import fnmatch
import hashlib
import json
import os
import shutil
import subprocess
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import PlatformConfig

MAX_SNAPSHOT_FILE_BYTES = 16 * 1024 * 1024
MAX_DIFF_CHARS = 512_000
EXCLUDE_PARTS = {"__pycache__", ".git", ".pytest_cache", ".mypy_cache",
                 "node_modules", ".venv", "venv"}
# Large/binary build products and waveforms never belong in a snapshot or patch.
SNAPSHOT_EXCLUDE_SUFFIXES = {
    ".bit", ".bin", ".dcp", ".vcd", ".fsdb", ".wdb", ".fst", ".sao",
    ".o", ".a", ".so", ".dll", ".dylib", ".elf", ".img", ".hex", ".srec",
    ".pyc", ".pyo", ".class", ".jar", ".war", ".wasm", ".exe",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".png", ".jpg", ".jpeg", ".gif", ".pdf", ".doc", ".docx", ".xlsx",
    ".mp4", ".avi", ".wav",
}
WORKSPACE_PROTECTED = ("cases", "knowledge", "forms", "case_meta.yaml")

_LOCK_REGISTRY: dict[str, "WorkspaceRWLock"] = {}
_LOCK_REGISTRY_GUARD = threading.Lock()


class WorkspaceRWLock:
    """Per-root-set lock: read-only runs share, edit runs are exclusive."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    def acquire(self, *, exclusive: bool = True) -> "WorkspaceRWLock":
        with self._cond:
            if exclusive:
                self._waiting_writers += 1
                try:
                    while self._writer or self._readers:
                        self._cond.wait()
                finally:
                    self._waiting_writers -= 1
                self._writer = True
            else:
                while self._writer or self._waiting_writers:
                    self._cond.wait()
                self._readers += 1
        return self

    def release(self) -> None:
        with self._cond:
            if self._writer:
                self._writer = False
            elif self._readers:
                self._readers -= 1
            self._cond.notify_all()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def acquire_guard_lock(key: str, *, exclusive: bool = True) -> WorkspaceRWLock | None:
    """Acquire a shared (read-only) or exclusive (edit) lock for the root set."""
    if not key:
        return None
    with _LOCK_REGISTRY_GUARD:
        lock = _LOCK_REGISTRY.setdefault(key, WorkspaceRWLock())
    lock.acquire(exclusive=exclusive)
    return lock


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _gitignore_patterns(root: Path) -> list[str]:
    p = root / ".gitignore"
    if not p.is_file():
        return []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]


def _gitignored(rel: str, root: Path | None) -> bool:
    """Minimal .gitignore matcher for copy-mode snapshots (git mode uses git)."""
    if root is None:
        return False
    patterns = _gitignore_patterns(root)
    if not patterns:
        return False
    ignored = False
    for raw in patterns:
        negate = raw.startswith("!")
        pat = raw[1:] if negate else raw
        dir_only = pat.endswith("/")
        pat = pat.strip("/")
        if not pat:
            continue
        if dir_only:
            matched = rel == pat or rel.startswith(pat + "/")
        elif "/" in pat:
            matched = fnmatch.fnmatch(rel, pat) or rel == pat or rel.startswith(pat + "/")
        else:
            matched = any(fnmatch.fnmatch(part, pat) for part in rel.split("/"))
        if matched:
            ignored = not negate
    return ignored


def _path_excluded(rel: str, excluded_prefixes: list[str],
                   root: Path | None = None) -> bool:
    parts = rel.split("/")
    if any(part in EXCLUDE_PARTS for part in parts):
        return True
    suffix = Path(rel).suffix.lower()
    if suffix in SNAPSHOT_EXCLUDE_SUFFIXES:
        return True
    for pref in excluded_prefixes:
        pref = str(pref).strip("/")
        if pref and (rel == pref or rel.startswith(pref + "/")):
            return True
    if _gitignored(rel, root):
        return True
    return False


def _safe_target(root: Path, rel: str) -> Path:
    """Resolve a restore target and reject traversal or symlink escapes."""
    root = root.resolve()
    fp = root / rel
    resolved = fp.resolve(strict=False)
    if resolved == root or root not in resolved.parents:
        raise RuntimeError(f"refusing path outside guard root: {rel}")
    cur = fp.parent
    while cur != root and root in cur.parents:
        if cur.is_symlink():
            raise RuntimeError(f"refusing symlinked directory: {cur}")
        cur = cur.parent
    return resolved


def _run_git(root: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=timeout)


def _git_text(root: Path, *args: str) -> str | None:
    proc = _run_git(root, *args)
    if proc.returncode != 0:
        return None
    return os.fsdecode(proc.stdout).strip()


def _git_bytes(root: Path, *args: str) -> bytes:
    proc = _run_git(root, *args)
    if proc.returncode != 0:
        err = os.fsdecode(proc.stderr).strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {err}")
    return proc.stdout


def _split_z(raw: bytes) -> list[str]:
    return [os.fsdecode(part) for part in raw.split(b"\0") if part]


def _index_digest(root: Path) -> str | None:
    """Hash staged index entries (mode/blob/stage/path), ignoring stat refresh."""
    proc = _run_git(root, "ls-files", "-s", "-z")
    if proc.returncode != 0:
        return None
    try:
        return _sha(proc.stdout)
    except OSError:
        return None


@dataclass
class PatchRecord:
    case_name: str
    files: list[dict[str, Any]] = field(default_factory=list)
    diff: str = ""
    kind: str = "workspace"
    patch_id: str = ""
    created_at: str = ""
    restored: bool = True
    restore_error: str = ""
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "patch_id": self.patch_id,
            "case_name": self.case_name,
            "kind": self.kind,
            "files": self.files,
            "diff": self.diff,
            "binary_files": [f["display"] for f in self.files if f.get("binary")],
            "truncated": self.truncated,
            "created_at": self.created_at,
            "restored": self.restored,
            "restore_error": self.restore_error,
        }


@dataclass
class GuardResult:
    patches: list[PatchRecord] = field(default_factory=list)
    restored: bool = True
    restored_files: int = 0
    errors: list[str] = field(default_factory=list)
    vcs_violations: list[dict[str, Any]] = field(default_factory=list)


class WorkspaceGuard:
    """Snapshots protected roots, captures run-time diffs, and restores them."""

    def __init__(self, area_specs: list[dict[str, Any]], snapshot_dir: Path) -> None:
        self._area_specs = area_specs
        self.snapshot_dir = Path(snapshot_dir)
        self.areas: list[dict[str, Any]] = []
        self._active = False
        self._attribution: dict[str, str] = {}
        self.stale_recoveries: list[dict[str, Any]] = []

    @property
    def active(self) -> bool:
        return bool(self._area_specs)

    @property
    def lock_key(self) -> str:
        return "|".join(sorted({str(Path(a["root"]).resolve()) for a in self._area_specs}))

    def roots_summary(self) -> list[dict[str, Any]]:
        return [{"kind": a["kind"], "root": str(a["root"]), "prefixes": list(a.get("prefixes") or [])}
                for a in self._area_specs]

    # ---- lifecycle -------------------------------------------------------
    def begin(self) -> "WorkspaceGuard":
        if not self.active:
            return self
        self._recover_stale()
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        areas: list[dict[str, Any]] = []
        for idx, spec in enumerate(self._area_specs):
            root = Path(spec["root"]).resolve()
            mode = spec.get("mode") or self._detect_mode(root)
            area = {
                "kind": spec["kind"],
                "root": str(root),
                "mode": mode,
                "prefixes": list(spec.get("prefixes") or ["."]),
                "excluded_prefixes": list(spec.get("excluded_prefixes") or []),
                "backup_dir": f"backups/{idx}",
            }
            if mode == "git":
                self._capture_git(area)
            else:
                self._capture_copy(area)
            areas.append(area)
        self.areas = areas
        self._active = True
        _write_json(self.snapshot_dir / "state.json", {
            "state": "active",
            "created_at": _now(),
            "areas": self.areas,
        })
        return self

    def checkpoint(self, label: str) -> None:
        """Attribute files changed so far to the case/label that just ran."""
        if not self._active or not label:
            return
        for area in self.areas:
            if area["mode"] == "git":
                if self._git_vcs_violation(area):
                    continue
                changes = self._collect_git_changes(area, self.snapshot_dir)
            else:
                changes = self._collect_copy_changes(area, self.snapshot_dir)
            for ch in changes:
                self._attribution.setdefault(f"{ch['root']}:{ch['rel']}", label)

    def finalize(self) -> GuardResult:
        if not self._active:
            return GuardResult()
        changes_by_kind: dict[str, list[dict[str, Any]]] = {}
        violations: list[dict[str, Any]] = []
        errors_by_kind: dict[str, list[str]] = {}
        violations_kinds: set[str] = set()
        all_changes: list[dict[str, Any]] = []

        for area in self.areas:
            kind = area["kind"]
            if area["mode"] == "git":
                violation = self._git_vcs_violation(area)
                if violation:
                    violations.append(violation)
                    violations_kinds.add(kind)
                    changes_by_kind[kind] = []
                    continue
                changes = self._collect_git_changes(area, self.snapshot_dir)
            else:
                changes = self._collect_copy_changes(area, self.snapshot_dir)
            changes_by_kind[kind] = changes
            all_changes.extend(changes)

        for ch in all_changes:
            key = f"{ch['root']}:{ch['rel']}"
            ch["case_name"] = self._attribution.get(key) or "run"
        patches = self._build_patches(all_changes)

        restored_files = 0
        for area in self.areas:
            kind = area["kind"]
            if kind in violations_kinds:
                msg = f"{kind}: VCS state changed (HEAD/index/branch); restore skipped"
                errors_by_kind.setdefault(kind, []).append(msg)
                continue
            for ch in changes_by_kind.get(kind, []):
                try:
                    self._restore_change(area, ch)
                    restored_files += 1
                except Exception as exc:  # noqa: BLE001
                    msg = f"{kind}: {ch['rel']}: {type(exc).__name__}: {exc}"
                    errors_by_kind.setdefault(kind, []).append(msg)
            try:
                if area["mode"] == "git":
                    remaining = self._collect_git_changes(area, self.snapshot_dir)
                else:
                    remaining = self._collect_copy_changes(area, self.snapshot_dir)
            except Exception as exc:  # noqa: BLE001
                remaining = []
                errors_by_kind.setdefault(kind, []).append(
                    f"{kind}: post-restore verification failed: {type(exc).__name__}: {exc}")
            for ch in remaining:
                errors_by_kind.setdefault(kind, []).append(
                    f"{kind}: restore verification failed for {ch['rel']} ({ch['action']})")

        errors: list[str] = []
        for msgs in errors_by_kind.values():
            errors.extend(msgs)
        for violation in violations:
            errors.append("vcs_violation: " + json.dumps(violation, ensure_ascii=False))

        for patch in patches:
            kinds = {f["root"] for f in patch.files}
            errs: list[str] = []
            for kind in kinds:
                errs.extend(errors_by_kind.get(kind, []))
            patch.restored = not errs
            patch.restore_error = "; ".join(errs[:3])

        result = GuardResult(
            patches=patches,
            restored=not errors,
            restored_files=restored_files,
            errors=errors,
            vcs_violations=violations,
        )
        _write_json(self.snapshot_dir / "state.json", {
            "state": "done",
            "finished_at": _now(),
            "areas": self.areas,
            "restored": result.restored,
            "restored_files": restored_files,
            "errors": errors,
            "vcs_violations": violations,
        })
        self._active = False
        return result

    # ---- stale crash recovery -------------------------------------------
    def _recover_stale(self) -> None:
        # snapshot_dir is <runs_root>/<run_id>/snapshot; sibling runs live in
        # <runs_root> = snapshot_dir.parent.parent.
        runs_root = self.snapshot_dir.parent.parent
        if not runs_root.is_dir():
            return
        my_roots = {str(Path(a["root"]).resolve()) for a in self._area_specs}
        for snap in sorted(runs_root.glob("*/snapshot")):
            if snap.resolve() == self.snapshot_dir.resolve():
                continue
            state_path = snap / "state.json"
            if not state_path.is_file():
                continue
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if state.get("state") != "active":
                continue
            areas = state.get("areas") or []
            roots = {str(Path(a.get("root", "")).resolve()) for a in areas}
            if not (roots & my_roots):
                continue
            errors = self._restore_from_state(areas, snap)
            state["state"] = "recovered_stale"
            state["recovered_at"] = _now()
            state["recovery_errors"] = errors
            _write_json(state_path, state)
            self.stale_recoveries.append({
                "snapshot": str(snap),
                "ok": not errors,
                "errors": errors,
            })

    def _restore_from_state(self, areas: list[dict[str, Any]], snap_dir: Path) -> list[str]:
        errors: list[str] = []
        for area in areas:
            kind = area.get("kind", "")
            try:
                if area.get("mode") == "git":
                    violation = self._git_vcs_violation(area)
                    if violation:
                        errors.append(f"{kind}: vcs_violation {violation}")
                        continue
                    changes = self._collect_git_changes(area, snap_dir)
                else:
                    changes = self._collect_copy_changes(area, snap_dir)
                for ch in changes:
                    try:
                        self._restore_change(area, ch)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{kind}: {ch['rel']}: {type(exc).__name__}: {exc}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{kind}: {type(exc).__name__}: {exc}")
        return errors

    # ---- shared helpers --------------------------------------------------
    @staticmethod
    def _detect_mode(root: Path) -> str:
        if not root.is_dir():
            return "copy"
        proc = _run_git(root, "rev-parse", "--show-toplevel")
        if proc.returncode == 0:
            try:
                top = Path(os.fsdecode(proc.stdout).strip()).resolve()
            except OSError:
                return "copy"
            if top == root.resolve():
                return "git"
        return "copy"

    @staticmethod
    def _display(kind: str, rel: str) -> str:
        return f"{kind}/{rel}"

    @staticmethod
    def _make_diff(display: str, before: bytes | None, after: bytes | None) -> tuple[str, bool]:
        binary = (
            (before is not None and b"\0" in before[:8000])
            or (after is not None and b"\0" in after[:8000])
        )
        if binary:
            return f"Binary files a/{display} and b/{display} differ\n", True
        a = "" if before is None else before.decode("utf-8", errors="replace")
        b = "" if after is None else after.decode("utf-8", errors="replace")
        fromfile = f"a/{display}" if before is not None else "/dev/null"
        tofile = f"b/{display}" if after is not None else "/dev/null"
        text = "".join(difflib.unified_diff(
            a.splitlines(keepends=True), b.splitlines(keepends=True),
            fromfile=fromfile, tofile=tofile,
        ))
        return text, False

    @staticmethod
    def _prune_empty_dirs(parent: Path, root: Path) -> None:
        root = root.resolve()
        cur = parent.resolve()
        while cur != root and root in cur.parents:
            try:
                cur.rmdir()
            except OSError:
                break
            cur = cur.parent

    def _restore_change(self, area: dict[str, Any], ch: dict[str, Any]) -> None:
        root = Path(area["root"])
        fp = _safe_target(root, ch["rel"])
        before = ch.get("before")
        if before is None:
            if fp.exists() or fp.is_symlink():
                if fp.is_dir() and not fp.is_symlink():
                    shutil.rmtree(fp)
                else:
                    fp.unlink()
            self._prune_empty_dirs(fp.parent, root)
        else:
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(before)

    def _build_patches(self, changes: list[dict[str, Any]]) -> list[PatchRecord]:
        by_case: dict[str, list[dict[str, Any]]] = {}
        for ch in changes:
            by_case.setdefault(ch["case_name"], []).append(ch)
        patches: list[PatchRecord] = []
        for case_name, chs in by_case.items():
            chs.sort(key=lambda c: (c["root"], c["rel"]))
            files: list[dict[str, Any]] = []
            diffs: list[str] = []
            for ch in chs:
                before = ch.get("before")
                after = ch.get("after")
                entry: dict[str, Any] = {
                    "root": ch["root"],
                    "path": ch["rel"],
                    "action": ch["action"],
                    "display": ch["display"],
                    "binary": bool(ch["binary"]),
                    "before_exists": before is not None,
                    "before_sha256": _sha(before) if before is not None else None,
                    "after_exists": after is not None,
                }
                # Store the exact post-edit content (reviewed patch apply needs it,
                # since unified text diffs are lossy for files without newlines and
                # apply must be hash-checked). Large binaries are never patched.
                if after is not None and not ch["binary"] and len(after) <= MAX_SNAPSHOT_FILE_BYTES:
                    entry["after_sha256"] = _sha(after)
                    entry["after_content_b64"] = base64.b64encode(after).decode("ascii")
                files.append(entry)
                diffs.append(ch.get("diff") or "")
            diff_text = "".join(diffs)
            truncated = False
            if len(diff_text) > MAX_DIFF_CHARS:
                diff_text = diff_text[:MAX_DIFF_CHARS] + "\n... diff truncated ...\n"
                truncated = True
            kinds = {f["root"] for f in files}
            kind = next(iter(kinds)) if len(kinds) == 1 else "mixed"
            patches.append(PatchRecord(
                patch_id=f"patch_{uuid.uuid4().hex[:8]}",
                case_name=case_name,
                kind=kind,
                files=files,
                diff=diff_text,
                created_at=_now(),
                truncated=truncated,
            ))
        patches.sort(key=lambda p: (0 if p.case_name != "run" else 1, p.case_name))
        return patches

    # ---- copy-mode area (workspace + non-git firmware) ------------------
    @staticmethod
    def _iter_copy_files(root: Path, prefixes: list[str], excluded: list[str]) -> dict[str, Path]:
        out: dict[str, Path] = {}
        for pref in prefixes:
            p = root / pref
            if p.is_file() and not p.is_symlink():
                rel = p.relative_to(root).as_posix()
                if not _path_excluded(rel, excluded, root):
                    try:
                        if p.stat().st_size <= MAX_SNAPSHOT_FILE_BYTES:
                            out[rel] = p
                    except OSError:
                        pass
            elif p.is_dir() and not p.is_symlink():
                for fp in sorted(p.rglob("*")):
                    if not fp.is_file() or fp.is_symlink():
                        continue
                    # Reject files reached through a symlinked directory.
                    rel = fp.relative_to(root).as_posix()
                    if any((root / part).is_symlink()
                           for part in [Path(*Path(rel).parts[:i])
                                        for i in range(1, len(Path(rel).parts))]):
                        continue
                    if _path_excluded(rel, excluded, root):
                        continue
                    try:
                        if fp.stat().st_size > MAX_SNAPSHOT_FILE_BYTES:
                            continue
                    except OSError:
                        continue
                    out[rel] = fp
        return out

    def _capture_copy(self, area: dict[str, Any]) -> None:
        root = Path(area["root"])
        backup_root = self.snapshot_dir / area["backup_dir"]
        baseline: dict[str, dict[str, Any]] = {}
        skipped: list[str] = []
        for rel, fp in self._iter_copy_files(root, area["prefixes"], area["excluded_prefixes"]).items():
            try:
                if fp.stat().st_size > MAX_SNAPSHOT_FILE_BYTES:
                    skipped.append(rel)
                    continue
                data = fp.read_bytes()
            except OSError as exc:
                skipped.append(f"{rel}: {exc}")
                continue
            bpath = backup_root / rel
            bpath.parent.mkdir(parents=True, exist_ok=True)
            bpath.write_bytes(data)
            baseline[rel] = {"sha256": _sha(data), "size": len(data)}
        area["baseline"] = baseline
        area["skipped"] = skipped

    def _collect_copy_changes(self, area: dict[str, Any], snap_dir: Path) -> list[dict[str, Any]]:
        root = Path(area["root"])
        baseline = area.get("baseline") or {}
        backup_root = snap_dir / area["backup_dir"]
        current = self._iter_copy_files(root, area["prefixes"], area["excluded_prefixes"])
        changes: list[dict[str, Any]] = []
        for rel in sorted(set(baseline) | set(current)):
            b_entry = baseline.get(rel)
            fp = current.get(rel)
            c_bytes: bytes | None = None
            if fp is not None:
                c_bytes = fp.read_bytes()
            if b_entry is not None and fp is not None and _sha(c_bytes) == b_entry["sha256"]:
                continue
            if b_entry is None and fp is None:
                continue
            b_bytes: bytes | None = None
            if b_entry is not None:
                b_bytes = (backup_root / rel).read_bytes()
            action = "added" if b_entry is None else ("deleted" if fp is None else "modified")
            display = self._display(area["kind"], rel)
            diff, binary = self._make_diff(display, b_bytes, c_bytes)
            changes.append({
                "root": area["kind"],
                "rel": rel,
                "display": display,
                "action": action,
                "before": b_bytes,
                "after": c_bytes,
                "diff": diff,
                "binary": binary,
            })
        return changes

    # ---- git-mode area (firmware repo) ----------------------------------
    def _git_dirty_paths(self, root: Path, excluded: list[str], head: str | None) -> set[str]:
        paths: set[str] = set()
        if head:
            raw = _git_bytes(root, "diff", "--name-only", "-z", "HEAD", "--")
            paths.update(_split_z(raw))
        raw = _git_bytes(root, "ls-files", "--others", "--exclude-standard", "-z")
        paths.update(_split_z(raw))
        if not head:
            raw = _git_bytes(root, "ls-files", "-z")
            paths.update(_split_z(raw))
        return {p for p in paths if p and not _path_excluded(p, excluded, root)}

    def _capture_git(self, area: dict[str, Any]) -> None:
        root = Path(area["root"])
        backup_root = self.snapshot_dir / area["backup_dir"]
        head = _git_text(root, "rev-parse", "HEAD") or None
        branch = _git_text(root, "rev-parse", "--abbrev-ref", "HEAD") or ""
        dirty: dict[str, dict[str, Any]] = {}
        for rel in sorted(self._git_dirty_paths(root, area["excluded_prefixes"], head)):
            fp = root / rel
            entry: dict[str, Any] = {"exists": False, "sha256": None}
            if fp.is_file():
                try:
                    bpath = backup_root / rel
                    bpath.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(fp, bpath)
                    entry = {"exists": True, "sha256": _sha_file(bpath)}
                except OSError as exc:
                    entry["error"] = str(exc)
                    entry["exists"] = True
            dirty[rel] = entry
        area.update({
            "head": head,
            "branch": branch,
            "index_sha256": _index_digest(root),
            "dirty": dirty,
        })

    def _git_vcs_violation(self, area: dict[str, Any]) -> dict[str, Any] | None:
        root = Path(area["root"])
        head = _git_text(root, "rev-parse", "HEAD") or None
        branch = _git_text(root, "rev-parse", "--abbrev-ref", "HEAD") or ""
        index_sha = _index_digest(root)
        if (head == area.get("head") and branch == area.get("branch")
                and index_sha == area.get("index_sha256")):
            return None
        return {
            "root": area["root"],
            "head_before": area.get("head"),
            "head_after": head,
            "branch_before": area.get("branch"),
            "branch_after": branch,
            "index_changed": index_sha != area.get("index_sha256"),
        }

    def _git_baseline_state(self, area: dict[str, Any], rel: str,
                            backup_root: Path) -> tuple[bool, str | None, bytes | Path | None]:
        """Return (exists, sha256, bytes-or-backup-path) for baseline content."""
        root = Path(area["root"])
        dirty = area.get("dirty") or {}
        if rel in dirty:
            entry = dirty[rel]
            if not entry.get("exists"):
                return False, None, None
            bpath = backup_root / rel
            return True, entry.get("sha256"), bpath
        head = area.get("head")
        if not head:
            return False, None, None
        probe = _run_git(root, "cat-file", "-e", f"{head}:{rel}")
        if probe.returncode != 0:
            return False, None, None
        raw = _git_bytes(root, "show", f"{head}:{rel}")
        return True, _sha(raw), raw

    def _collect_git_changes(self, area: dict[str, Any], snap_dir: Path) -> list[dict[str, Any]]:
        root = Path(area["root"])
        backup_root = snap_dir / area["backup_dir"]
        baseline_dirty = area.get("dirty") or {}
        current_dirty = self._git_dirty_paths(root, area["excluded_prefixes"], area.get("head"))
        changes: list[dict[str, Any]] = []
        for rel in sorted(set(baseline_dirty) | current_dirty):
            b_exists, b_sha, b_source = self._git_baseline_state(area, rel, backup_root)
            fp = root / rel
            c_exists = fp.is_file()
            c_sha = _sha_file(fp) if c_exists else None
            if b_exists == c_exists and b_sha == c_sha:
                continue
            b_bytes: bytes | None = None
            if b_exists:
                if isinstance(b_source, bytes):
                    b_bytes = b_source
                elif b_source is not None:
                    b_bytes = Path(b_source).read_bytes()
            c_bytes = fp.read_bytes() if c_exists else None
            action = "added" if not b_exists else ("deleted" if not c_exists else "modified")
            display = self._display(area["kind"], rel)
            diff, binary = self._make_diff(display, b_bytes, c_bytes)
            changes.append({
                "root": area["kind"],
                "rel": rel,
                "display": display,
                "action": action,
                "before": b_bytes,
                "after": c_bytes,
                "diff": diff,
                "binary": binary,
            })
        return changes


def build_workspace_guard(
    config: PlatformConfig,
    *,
    project: str | None = None,
    snapshot_dir: Path,
    repo_root: Path | None = None,
    workspace_root_override: Path | None = None,
) -> WorkspaceGuard:
    """Create a guard for the active project workspace and firmware repo."""
    specs: list[dict[str, Any]] = []
    project_root: Path | None = None
    try:
        from .project import load_project
        proj = load_project(project, root=workspace_root_override)
        project_root = proj.root.resolve()
    except FileNotFoundError:
        project_root = None
    if project_root is not None and project_root.is_dir():
        specs.append({
            "kind": "workspace",
            "root": project_root,
            "mode": "copy",
            "prefixes": list(WORKSPACE_PROTECTED),
            "excluded_prefixes": [],
        })
    try:
        from .firmware import FirmwareWorkflow
        wf = FirmwareWorkflow(config.firmware, repo_root=repo_root)
        fw_root = wf.repo_dir
        if fw_root.is_dir() and not any(
                Path(s["root"]).resolve() == fw_root.resolve() for s in specs):
            excluded: list[str] = []
            for cand in ("build", "out", "artifacts", str(getattr(config.firmware, "artifacts_dir", "") or "")):
                cand = cand.strip().strip("/")
                if cand and cand not in excluded:
                    excluded.append(cand)
            specs.append({
                "kind": "firmware",
                "root": fw_root,
                "mode": None,
                "prefixes": ["."],
                "excluded_prefixes": excluded,
            })
    except Exception:  # noqa: BLE001 - missing firmware repo must not break runs
        pass
    return WorkspaceGuard(specs, snapshot_dir)
