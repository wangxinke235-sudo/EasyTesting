"""Crash journal and cross-process leases. Never clean paths supplied by a client."""
import json
import os
import re
import shutil
from pathlib import Path
from uuid import uuid4

from .access import Denied
from .baseline import atomic, encoded, sha
from .store import _now, alive


def _locks():
    path = Path.home() / ".local/state/easytesting/locks"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise Denied("UNSAFE_LOCK_DIR")
    return path


class Job:
    def __init__(self, store, run_id, resource, *, row=None):
        self.store = store
        self.run = run_id
        self.owner = row["owner"] if row else uuid4().hex
        self.resource = resource
        if not re.fullmatch("[0-9a-f]{32}", self.owner):
            raise Denied("OWNER_UNKNOWN")
        self.root = store.database.resolve().parent / "diagnostics" / "work"
        self.path = self.root / self.owner
        self.resources = json.loads(row["resources"]) if row else {
            "source": "pending", "git": "pending", "build": "pending",
            "process": "pending", "simulator": "pending", "hardware": "not_applicable"}
        self.error = row["error"] if row else None
        self.fd = None
        self.phase = row["phase"] if row else "new"

    def record(self, phase):
        with self.store._lock, self.store._conn:
            self.store._execute(
                """INSERT INTO repair_jobs VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(run_id) DO UPDATE SET phase=excluded.phase, resources=excluded.resources,
                error=excluded.error, updated_at=excluded.updated_at WHERE owner=excluded.owner""",
                (self.run, self.owner, self.resource, phase, encoded(self.resources).decode(),
                 self.error, _now()))
        self.phase = phase

    def _acquire(self, recovering=False):
        import fcntl
        lock = _locks() / sha(self.resource.encode())
        self.fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            previous = os.pread(self.fd, 128, 0)
            if previous and (not recovering or previous != self.owner.encode()):
                raise Denied("RESOURCE_BUSY")
            os.pwrite(self.fd, self.owner.encode(), 0)
            os.fsync(self.fd)
        except OSError:
            self.close()
            raise Denied("RESOURCE_BUSY") from None

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def begin(self):
        self.store.claim(self.run)
        self.record("reserved")
        try:
            self._acquire()
        except Denied as exc:
            self.error = str(exc)
            self.resources = dict.fromkeys(self.resources, "not_applicable")
            self.record("conflict")
            with self.store._lock, self.store._conn:
                self.store._execute("DELETE FROM active_owners WHERE run_id=?", (self.run,))
            raise
        self.record("preparing")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.resolve() != self.root:
            raise Denied("UNSAFE_WORKSPACE")
        self.path.mkdir(mode=0o700)
        atomic(self.path / ".owner", encoded([self.owner, self.run, self.path.stat().st_ino]))
        self.record("running")

    def _cleanup(self):
        if self.root.resolve() != self.root or self.path.is_symlink():
            raise Denied("OWNER_UNKNOWN")
        if not self.path.exists():
            return
        marker = self.path / ".owner"
        if (self.path.stat().st_uid != os.getuid() or marker.is_symlink() or not marker.is_file()
                or marker.read_bytes() != encoded([self.owner, self.run, self.path.stat().st_ino])):
            raise Denied("OWNER_UNKNOWN")
        if not shutil.rmtree.avoids_symlink_attacks:
            raise Denied("UNSAFE_CLEANUP")
        shutil.rmtree(self.path)

    def finish(self, *, error=None, keep=False, healthy=True):
        if self.fd is None:
            return
        self.error = error or self.error
        try:
            self.resources.update(process="verified", simulator="verified" if healthy else "quarantined")
            if not keep:
                self.record("cleaning")
                try:
                    self._cleanup()
                    self.resources["build"] = "verified"
                except OSError:
                    self.resources["build"] = "review"
                    self.error = "CLEANUP_REVIEW"
                    keep = True
            else:
                self.resources["build"] = "review"
            if not healthy:
                self.error = "SIMULATOR_QUARANTINED"
            self.record("quarantined" if not healthy else "review" if keep else "releasing")
            if healthy:
                os.ftruncate(self.fd, 0)
                os.fsync(self.fd)
                if not keep:
                    self.record("done")
        finally:
            self.close()


def recover(store, reconcile=None):
    """A live owner holds flock. Repeated calls never steal or reset a lease."""
    rows = store._execute("SELECT * FROM repair_jobs WHERE phase NOT IN "
                          "('done','conflict','review','quarantined')").fetchall()
    for row in rows:
        if row["phase"] == "reserved":
            stamp = store._execute("SELECT stamp FROM active_owners WHERE run_id=?", (row["run_id"],)).fetchone()
            if stamp and alive(stamp[0]):
                continue
        job = Job(store, row["run_id"], row["resource"], row=row)
        try:
            job._acquire(recovering=True)
        except Denied:
            continue
        try:
            current = store._execute("SELECT phase FROM repair_jobs WHERE run_id=?", (job.run,)).fetchone()
            if current[0] != row["phase"]:
                if current[0] in ("done", "conflict", "review"):
                    os.ftruncate(job.fd, 0)
                continue
            for key in ("source", "git"):
                if job.resources[key] == "pending":
                    job.resources[key] = "review"
            keep = job.phase == "mutating" and job.path.exists() and any(
                p.name != ".owner" for p in job.path.iterdir())
            if job.phase == "archiving":
                try:
                    keep = not (reconcile and reconcile(job))
                except Exception:
                    keep = True
            job.finish(error="ARCHIVE_REVIEW" if keep else "INTERRUPTED", keep=keep,
                       healthy=job.resources["simulator"] != "quarantined")
            store.finish_run(job.run, "interrupted", "fail", job.error)
        finally:
            job.close()
