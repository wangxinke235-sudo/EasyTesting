"""Freeze explicitly selected simulator inputs, independent of Git tracking."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

from .access import Denied

MAX_FILE = 256 * 1024
MAX_TOTAL = 1024 * 1024
FORBIDDEN = re.compile(
    rb"(?i)-----BEGIN [^\r\n]*PRIVATE KEY|(?:api[_-]?key|password|passwd|secret|token|authorization)"
    rb"""['"]?\s*[:=]|\bbearer\s+\S+|\b(?:sk-|ghp_|github_pat_|AKIA)[a-zA-Z0-9_-]{12,}"""
    rb"|/(?:home|root|workspace|mnt|Users|tmp)/|[a-zA-Z]:\\"
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encoded(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def atomic(path, blob):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(name).unlink(missing_ok=True)


def filename(value):
    # v1 simulator modules are flat. Only the exact server-side grant may be edited.
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][a-zA-Z_0-9]{0,79}\.py", value)
            or value.lower() in {"config.py", "settings.py", "sitecustomize.py", "secrets.py"}):
        raise Denied("INVALID_PATH")
    return value


def text_bytes(value):
    if len(value) > MAX_FILE or b"\0" in value:
        raise Denied("UNSUPPORTED_FILE")
    if FORBIDDEN.search(value):
        raise Denied("SENSITIVE_CONTENT")
    try:
        value.decode("utf-8")
    except UnicodeError:
        raise Denied("UNSUPPORTED_FILE") from None
    return value


def read_file(root, name):
    filename(name)
    if root.absolute() != root.resolve():
        raise Denied("INVALID_PATH")
    parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Denied("INVALID_PATH")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if not os.path.samestat(info, os.fstat(fd)):
                raise Denied("BASELINE_CHANGED")
            data = text_bytes(stream.read(MAX_FILE + 1))
            last = os.fstat(fd)
            if (last.st_nlink != 1 or info.st_ctime_ns != last.st_ctime_ns
                    or not os.path.samestat(last, os.stat(name, dir_fd=parent, follow_symlinks=False))):
                raise Denied("BASELINE_CHANGED")
            return data, bool(info.st_mode & 0o111)
    finally:
        os.close(parent)


def git_state(root, names):
    if not any((p / ".git").exists() for p in (root, *root.parents)):
        return {}
    env = {"PATH": os.defpath, "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}

    def git(*args):
        run = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(root), *args],
                             capture_output=True, env=env, timeout=8)
        if run.returncode:
            raise Denied("GIT_STATE_UNAVAILABLE")
        return run.stdout
    diff = ("diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames")
    try:
        head = git("rev-parse", "--verify", "HEAD").decode().strip()
    except Denied:
        if git("for-each-ref", "--count=1"):
            raise
        head = "unborn:" + git("symbolic-ref", "HEAD").decode().strip()
    return {"head": head,
            "index": sha(git("ls-files", "--stage", "-z", "--", *names)),
            "staged": sha(git(*diff, "--cached", "--", *names)),
            "unstaged": sha(git(*diff, "--", *names)),
            "untracked": git("ls-files", "--others", "-z", "--", *names).decode().split("\0")[:-1]}


def inputs(roots, grants):
    files = {}
    for kind, names in grants.items():
        root = roots[kind]
        for name in names:
            try:
                files[f"{kind}/{name}"] = read_file(root, name)
            except FileNotFoundError:
                continue
    if sum(len(data) for data, _ in files.values()) > MAX_TOTAL:
        raise Denied("INPUT_LIMIT")
    return files


def manifest(files):
    return {k: {"sha256": sha(data), "mode": 0o755 if executable else 0o644}
            for k, (data, executable) in sorted(files.items())}


def materialize(path, files):
    path.mkdir(mode=0o700)
    for kind in ("case", "firmware"):
        (path / kind).mkdir(mode=0o700)
    for key, (data, executable) in files.items():
        target = path / key
        with target.open("xb") as f:
            f.write(data)
            os.fchmod(f.fileno(), 0o500 if executable else 0o400)
            f.flush()
            os.fsync(f.fileno())


def snapshot(path):
    files = {}
    for kind in ("case", "firmware"):
        root = path / kind
        if root.is_symlink() or not root.is_dir():
            raise Denied("INVALID_PATH")
        for p in root.iterdir():
            files[kind + "/" + p.name] = read_file(root, p.name)
    if {p.name for p in path.iterdir()} != {"case", "firmware"}:
        raise Denied("INVALID_PATH")
    return files


def capture(directory, roots, grants, case, project, run_id):
    if set(grants) != {"case", "firmware"} or grants["case"] != [case] or not 1 <= len(grants["firmware"]) <= 16:
        raise Denied("INVALID_GRANT")
    for names in grants.values():
        for name in names:
            filename(name)
    git = git_state(roots["firmware"], grants["firmware"])
    files = inputs(roots, grants)
    if "case/" + case not in files or "firmware/" + grants["firmware"][0] not in files:
        raise Denied("MISSING_SOURCE")
    info = dict(id=uuid4().hex, source_run_id=run_id, project=project, files=manifest(files),
                grants=grants, git=git, environment="sim", build="python -ISB / source-zip-v1")
    folder = directory / info["id"]
    folder.mkdir(mode=0o700, parents=True)
    materialize(folder / "source", files)
    if (snapshot(folder / "source") != files or inputs(roots, grants) != files
            or git_state(roots["firmware"], grants["firmware"]) != git):
        raise Denied("BASELINE_CHANGED")
    atomic(folder / "manifest.json", encoded(info))
    return info


def case_contract(data):
    """The only mutable part of an executable case is a literal diagnostic note."""
    try:
        # The runtime loader and the trusted parser must see the same encoding.
        if re.search(rb"coding[:=]", b"\n".join(data.splitlines()[:2])):
            raise ValueError
        tree = ast.parse(data.decode("utf8"))
        imp, cls = tree.body
        if (not isinstance(imp, ast.ImportFrom) or imp.module != "fpga_autotest.sim.candidate"
                or imp.level or len(imp.names) != 1 or imp.names[0].name != "FirmwareCase"
                or imp.names[0].asname or not isinstance(cls, ast.ClassDef) or cls.decorator_list
                or cls.keywords or cls.type_params or len(cls.bases) != 1
                or not isinstance(cls.bases[0], ast.Name) or cls.bases[0].id != "FirmwareCase"):
            raise ValueError
        attrs = {}
        for item in cls.body:
            if not isinstance(item, ast.Assign) or len(item.targets) != 1:
                raise ValueError
            key = item.targets[0].id
            if key in attrs or key not in ("name", "expected", "value", "note", "firmware"):
                raise ValueError
            attrs[key] = ast.literal_eval(item.value)
        if (not isinstance(attrs.get("note", ""), str) or type(attrs["value"]) is not int
                or type(attrs["expected"]) is not int or not isinstance(attrs["name"], str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", attrs["name"])):
            raise ValueError
        filename(attrs["firmware"])
        attrs.pop("note", None)
        return attrs
    except (AttributeError, ValueError, SyntaxError, KeyError, TypeError):
        raise Denied("REVIEW_REQUIRED") from None


class MutationGateway:
    def __init__(self, ticket, info, baseline):
        if (not ticket or ticket.source != "repair" or ticket.project != info["project"]
                or ticket.environment != "sim"):
            raise Denied("REPAIR_DENIED")
        ticket.require("repair")
        self.info = info
        self.baseline = baseline

    def propose(self, changes, destination):
        if not isinstance(changes, list) or not 1 <= len(changes) <= 8:
            raise Denied("PROPOSAL_LIMIT")
        original = snapshot(self.baseline)
        if manifest(original) != self.info["files"]:
            raise Denied("BASELINE_CHANGED")
        files = original.copy()
        seen = set()
        size = 0
        for item in changes:
            if not isinstance(item, dict) or set(item) != {"target", "path", "action", "old", "content"}:
                raise Denied("INVALID_PROPOSAL")
            target, name = item["target"], filename(item["path"])
            if target not in ("case", "firmware") or name not in self.info["grants"][target]:
                raise Denied("OUT_OF_SCOPE")
            key = target + "/" + name
            if key in seen:
                raise Denied("DUPLICATE_PATH")
            seen.add(key)
            current = original.get(key)
            if item["old"] != (sha(current[0]) if current else None):
                raise Denied("STALE_SOURCE")
            action = item["action"]
            if (action not in (("modify", "delete") if current else ("add",))
                    or not isinstance(item["content"], str) or (action == "delete" and item["content"])):
                raise Denied("INVALID_PROPOSAL")
            data = text_bytes(item["content"].encode())
            size += len(data) + (len(current[0]) if current else 0)
            if size > MAX_TOTAL:
                raise Denied("PROPOSAL_LIMIT")
            if target == "case" and (action != "modify" or case_contract(data) != case_contract(current[0])):
                raise Denied("REVIEW_REQUIRED")
            if action == "delete":
                del files[key]
            else:
                files[key] = data, current[1] if current else False
        if files == original:
            raise Denied("NO_CHANGE")
        # Build once after all validation. No mutation of an existing directory.
        materialize(destination, files)
        if snapshot(destination) != files:
            raise Denied("CANDIDATE_CHANGED")
        return manifest(files)
