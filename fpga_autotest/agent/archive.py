"""Publish verified, baseline-relative patches. Disk keys are generated IDs only."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .access import Denied
from .baseline import atomic, encoded, manifest, materialize, sha, snapshot, FORBIDDEN
from .store import _now

PREVIEW = 8192


def _git(cwd, *args, data=None, ok=(0,)):
    # Do not discover any surrounding repository or use the operator's Git config.
    result = subprocess.run(["git", *args], input=data, capture_output=True, cwd=cwd,
                            env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
                                 "GIT_CONFIG_GLOBAL": os.devnull,
                                 "GIT_CEILING_DIRECTORIES": str(cwd.parent)}, timeout=10)
    if result.returncode not in ok:
        raise Denied("PATCH_NOT_REPRODUCIBLE")
    return result.stdout


def diffs(base, candidate):
    """No-index includes ignored/new/deleted files, modes and missing final LF."""
    old, new = snapshot(base), snapshot(candidate)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        replay = root / "replay"
        materialize(replay, old)
        for target in ("case", "firmware"):
            names = [key.split("/", 1)[1] for key in sorted(old.keys() | new.keys())
                     if key.startswith(target + "/") and old.get(key) != new.get(key)]
            if not names:
                continue
            work = root / target
            work.mkdir()
            shutil.copytree(base / target, work / "a")
            shutil.copytree(candidate / target, work / "b")
            patch = _git(work, "diff", "--no-index", "--no-renames", "--no-prefix",
                         "--no-ext-diff", "--no-textconv", "--binary", "--", "a", "b", ok=(1,))
            if not patch or FORBIDDEN.search(patch):
                raise Denied("PATCH_UNSAFE")
            for flags in (["--check"], []):
                _git(replay / target, "apply", "--whitespace=nowarn", *flags, "-", data=patch)
            # Exclude file headers, including on added or removed empty files.
            lines = []
            in_hunk = False
            for line in patch.splitlines():
                if line.startswith(b"diff --git "):
                    in_hunk = False
                elif line.startswith(b"@@ "):
                    in_hunk = True
                elif in_hunk:
                    lines.append(line)
            yield target, names, patch, dict(
                added=sum(line.startswith(b"+") for line in lines),
                removed=sum(line.startswith(b"-") for line in lines))
        if snapshot(replay) != new:
            raise Denied("PATCH_NOT_REPRODUCIBLE")


def private_root(store):
    root = store.database.resolve().parent / "diagnostics"
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise Denied("UNSAFE_ARCHIVE")
    return root


def get_baseline(store, bid):
    row = store._execute("SELECT * FROM repair_baselines WHERE id=?", (bid,)).fetchone()
    if not row or not re.fullmatch("[a-f0-9]{32}", bid):
        raise Denied("BASELINE_REQUIRED")
    info = json.loads(row["info"])
    path = private_root(store) / "baselines" / bid
    if (info["id"] != bid or info["source_run_id"] != row["run_id"] or path.resolve() != path
            or manifest(snapshot(path / "source")) != info["files"]):
        raise Denied("BASELINE_CHANGED")
    return info, path / "source"


def add_attempt(job, aid, info, purpose, candidate):
    if (not re.fullmatch("[a-f0-9]{32}", aid) or not isinstance(purpose, str)
            or not 1 <= len(purpose) <= 180 or FORBIDDEN.search(purpose.encode())):
        raise Denied("INVALID_PURPOSE")
    with job.store._lock, job.store._conn:
        job.store._execute(
            "INSERT INTO repair_attempts VALUES(?,?,?,?,?,?,?,?,?,?)",
            (aid, job.run, info["id"], info["case_id"], purpose, encoded(candidate).decode(),
             "pending", "not_run", "{}", _now()))
        job.record("archiving")


def publish(job):
    """Idempotent after a crash before, during, or after a file rename."""
    store = job.store
    pending = store._execute("SELECT * FROM repair_attempts WHERE run_id=? AND archive='pending'",
                             (job.run,)).fetchall()
    for item in pending:
        aid = item["id"]
        if not re.fullmatch("[a-f0-9]{32}", aid):
            raise Denied("OWNER_UNKNOWN")
        info, base = get_baseline(store, item["baseline_id"])
        candidate = job.path / aid
        if manifest(snapshot(candidate)) != json.loads(item["candidate"]):
            raise Denied("CANDIDATE_CHANGED")
        rows = []
        directory = private_root(store) / "patches" / aid
        if directory.resolve() != directory:
            raise Denied("UNSAFE_ARCHIVE")
        for target, names, data, stats in diffs(base, candidate):
            pid = sha((aid + target).encode())[:32]
            file = directory / (pid + ".patch")
            if file.exists() and (file.is_symlink() or sha(file.read_bytes()) != sha(data)):
                raise Denied("ARCHIVE_CORRUPT")
            atomic(file, data)
            if sha(file.read_bytes()) != sha(data):
                raise Denied("ARCHIVE_CORRUPT")
            rows.append(dict(patch_id=pid, attempt_id=aid, target=target, files=names,
                             size=len(data), sha256=sha(data), **stats))
        if not rows:
            raise Denied("NO_CHANGE")
        atomic(directory / "manifest.json", encoded(dict(
            attempt_id=aid, baseline_id=info["id"], source_run_id=info["source_run_id"],
            files=info["files"], candidate=json.loads(item["candidate"]), patches=rows)))
        with store._lock, store._conn:
            store._executemany("INSERT INTO repair_patches VALUES (?,?,?)",
                               [(r["patch_id"], aid, encoded(r).decode()) for r in rows])
            store._execute("UPDATE repair_attempts SET archive='ready' WHERE id=?", (aid,))
    # A crash must not cause cleanup of a candidate without a matching archive.
    ready = {r[0] for r in store._execute(
        "SELECT id FROM repair_attempts WHERE run_id=? AND archive='ready'", (job.run,))}
    directories = {p.name for p in job.path.iterdir() if p.name != ".owner"}
    if ready != directories or not ready:
        raise Denied("ARCHIVE_REVIEW")
    for item in summary(store, job.run)["attempts"]:
        if item["archive"] != "ready" or not item["patches"]:
            raise Denied("ARCHIVE_REVIEW")
    return True


def verify(store, aid, verdict, evidence):
    with store._lock, store._conn:
        store._execute("UPDATE repair_attempts SET verdict=?, evidence=? WHERE id=? AND archive='ready'",
                       (verdict, encoded(evidence).decode(), aid))


def _bytes(store, meta):
    aid, pid = meta["attempt_id"], meta["patch_id"]
    if not all(re.fullmatch("[a-f0-9]{32}", key) for key in (aid, pid)):
        raise Denied("ARCHIVE_CORRUPT")
    path = private_root(store) / "patches" / aid / (pid + ".patch")
    if path.resolve() != path or not path.is_file() or path.stat().st_size != meta["size"]:
        raise Denied("ARCHIVE_CORRUPT")
    data = path.read_bytes()
    if sha(data) != meta["sha256"] or FORBIDDEN.search(data):
        raise Denied("ARCHIVE_CORRUPT")
    return data


def summary(store, run_id, case=None):
    job = store._execute("SELECT * FROM repair_jobs WHERE run_id=?", (run_id,)).fetchone()
    resources = json.loads(job["resources"]) if job else {}
    result = {"attempts": [], "count": 0, "resources": resources,
              "phase": job["phase"] if job else None, "error": job["error"] if job else None}
    for item in store._execute("SELECT * FROM repair_attempts WHERE run_id=? ORDER BY rowid",
                               (run_id,)).fetchall():
        if case and case != item["case_id"]:
            continue
        part = {k: item[k] for k in ("baseline_id", "case_id", "purpose", "archive", "verdict", "created_at")}
        part.update(attempt_id=item["id"], candidate_sha256=sha(item["candidate"].encode()),
                    evidence=json.loads(item["evidence"]), patches=[])
        for row in store._execute("SELECT info FROM repair_patches WHERE attempt_id=?", (item["id"],)).fetchall():
            meta = json.loads(row[0])
            try:
                _bytes(store, meta)
            except OSError:
                part["archive"] = "corrupt"
                result["error"] = "ARCHIVE_CORRUPT"
            part["patches"].append(meta)
        result["attempts"].append(part)
        if part["archive"] == "ready":
            result["count"] += len(part["patches"])
    return result


def patch_response(store, run_id, pid, download=False):
    overview = summary(store, run_id)
    for attempt in overview["attempts"]:
        for meta in attempt["patches"]:
            if meta["patch_id"] == pid and attempt["archive"] == "ready":
                data = _bytes(store, meta)
                if download:
                    return data
                return dict(attempt=attempt, patch=meta, resources=overview["resources"],
                            preview=data[:PREVIEW].decode("utf-8", "replace"), truncated=len(data) > PREVIEW)
    raise Denied("NOT_FOUND")
