import shutil
import sqlite3
import subprocess
from uuid import uuid4

import pytest

from fpga_autotest.agent import archive
from fpga_autotest.agent.access import Denied
from fpga_autotest.agent.baseline import MutationGateway, capture, manifest, sha, snapshot
from fpga_autotest.agent.recovery import Job, recover
from fpga_autotest.agent.store import AgentStore
from test_agent_knowledge_web import web_server
from test_isolation import GRANTS, TICKET, change, lab


def prepare(store, lab, *, large=False):
    info = capture(archive.private_root(store) / "baselines", lab, GRANTS, "test.py", "local", "old")
    info.update(case_id="TEST")
    store.save_baseline(info)
    store.create_run("repair", {"source_run_id": "old", "access": TICKET.metadata()})
    job = Job(store, "repair", "sim-test")
    job.begin()
    _, base = archive.get_baseline(store, info["id"])
    files = snapshot(base)
    changes = [
        change("test.py", sha(files["case/test.py"][0]),
               files["case/test.py"][0].decode() + '    note = "<script>hello</script>"', "case"),
        change("logic.py", sha(files["firmware/logic.py"][0]),
               "# title\n" * (2000 if large else 1) + "def evaluate(x, sim):\n    return x + 1"),
        change("old.py", sha(files["firmware/old.py"][0]), "", action="delete"),
        change("more.py", None, "", action="add"),
    ]
    aid = uuid4().hex
    files = MutationGateway(TICKET, info, base).propose(changes, job.path / aid)
    archive.add_attempt(job, aid, info, "改动两个应用根", files)
    return job, aid, base


def test_T12_T14_download_apply(web_server, lab, tmp_path):
    url, svc = web_server
    job, aid, base = prepare(svc.store, lab)
    try:
        archive.publish(job)
        url += "/api/agent/runs/"
        root = url + "repair/patches"
        op = svc.clients["operator"]
        data = op.get(root).json()
        assert data["count"] == 2 and "preview" not in str(data)
        assert op.get(root + "?case=other").json()["count"] == 0
        dest = tmp_path / "from_download"
        shutil.copytree(base, dest)
        svc.store.create_run("another")
        for meta in data["attempts"][0]["patches"]:
            path = "/" + meta["patch_id"]
            for user in ("viewer", "outside"):
                for suffix in ("", path, path + "/download"):
                    assert svc.clients[user].get(root + suffix).status_code in (403, 404)
                assert svc.clients[user].get(url + "repair/stream").status_code in (403, 404)
            preview = op.get(root + path).json()
            assert not preview["truncated"]
            assert op.get(url + "another/patches" + path).status_code == 404
            response = op.get(root + path + "/download")
            assert "attachment" in response.headers["Content-Disposition"]
            assert sha(response.content) == meta["sha256"]
            subprocess.run(["git", "apply", "-"], cwd=dest / meta["target"], input=response.content, check=True)
        assert snapshot(dest) == snapshot(job.path / aid)
    finally:
        job.finish()


@pytest.mark.parametrize("failure", ["disk", "db", "corrupt", "sensitive"])
def test_T13_archive(lab, tmp_path, monkeypatch, failure):
    store = AgentStore(tmp_path / "db")
    job, aid, base = prepare(store, lab, large=True)
    try:
        if failure == "sensitive":
            with pytest.raises(Denied, match="SENSITIVE_CONTENT"):
                from fpga_autotest.agent.baseline import text_bytes
                text_bytes(b"password=example")
        if failure in ("disk", "db"):
            if failure == "disk":
                def full(*args):
                    raise OSError(28, "No space")
                monkeypatch.setattr(archive, "atomic", full)
            else:
                store._execute("""CREATE TRIGGER fail BEFORE INSERT ON repair_patches
                                  BEGIN SELECT RAISE(ABORT, 'db'); END""")
            with pytest.raises((OSError, sqlite3.Error)):
                archive.publish(job)
            job.finish(error="ARCHIVE_REVIEW", keep=True)
            assert (job.path / aid).exists() and archive.summary(store, "repair")["count"] == 0
            assert archive.summary(store, "repair")["phase"] == "review"
            return
        archive.publish(job)
        meta = max(archive.summary(store, "repair")["attempts"][0]["patches"], key=lambda m: m["size"])
        pid = meta["patch_id"]
        assert archive.patch_response(store, "repair", pid)["truncated"]
        assert len(archive.patch_response(store, "repair", pid, True)) > archive.PREVIEW
        if failure == "corrupt":
            (archive.private_root(store) / "patches" / aid / (pid + ".patch")).write_bytes(b"corrupt")
            with pytest.raises(Denied):
                archive.patch_response(store, "repair", pid, True)
            assert archive.summary(store, "repair")["error"] == "ARCHIVE_CORRUPT"
    finally:
        job.finish()
        store.close()


def test_T10_T15_legacy_and_reconcile(lab, tmp_path):
    db = tmp_path / "db"
    store = AgentStore(db)
    store.create_run("original")
    store.finish_run("original", "completed", "fail", "unchanged")
    for name in ("repair_jobs", "repair_attempts", "repair_baselines", "repair_patches"):
        store._execute("DROP TABLE " + name)
    store.close()
    store = AgentStore(db)
    assert not archive.summary(store, "original")["attempts"]
    job, aid, _ = prepare(store, lab)
    archive.publish(job)
    archive.publish(job)
    job.close()
    store.close()
    for _ in range(2):
        store = AgentStore(db)
        recover(store, archive.publish)
        assert archive.summary(store, "repair")["count"] == 2
        assert archive.summary(store, "repair")["error"] == "INTERRUPTED"
        assert store.get_run("original")["final_analysis"] == "unchanged"
        assert not job.path.exists()
        store.close()


@pytest.mark.parametrize("phase", ["running", "published", "cleaning"])
def test_T10_abrupt_process_exit(lab, tmp_path, phase):
    import sys
    from pathlib import Path
    command = """
import sys, os
from pathlib import Path
sys.path.insert(0, str(Path("tests").resolve()))
from test_patches import prepare
from fpga_autotest.agent import archive
from fpga_autotest.agent.recovery import Job
from fpga_autotest.agent.store import AgentStore
root = Path(sys.argv[1])
store = AgentStore(root / "db")
if sys.argv[2] == "running":
    job = Job(store, "repair", "sim-test")
    job.begin()
    (job.path / "temporary").mkdir()
else:
    job, _, _ = prepare(store, {k:root/k for k in ("case","firmware")})
    if sys.argv[2] == "published":
        original = archive.atomic
        def stop(path, data):
            original(path, data)
            if path.suffix == ".patch":
                os._exit(90)
        archive.atomic = stop
    archive.publish(job)
    job.record("cleaning")
os._exit(90)
"""
    result = subprocess.run([sys.executable, "-c", command, str(tmp_path), phase], timeout=15,
                            cwd=Path(__file__).resolve().parents[1])
    assert result.returncode == 90
    for _ in range(2):
        store = AgentStore(tmp_path / "db")
        recover(store, archive.publish)
        summary = archive.summary(store, "repair")
        assert summary["count"] == (0 if phase == "running" else 2)
        assert summary["phase"] == "done"
        assert not list((tmp_path / "diagnostics/work").iterdir())
        store.close()


def test_T15_no_change(lab, tmp_path):
    from test_isolation import freeze
    info, root = freeze(tmp_path, lab)
    content = (root / "firmware/logic.py").read_bytes()
    with pytest.raises(Denied, match="NO_CHANGE"):
        MutationGateway(TICKET, info, root).propose([
            change("logic.py", sha(content), content.decode())], tmp_path / "candidate")
    assert not (tmp_path / "candidate").exists()
