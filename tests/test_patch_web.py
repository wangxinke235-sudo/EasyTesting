"""Stage C: persisted patches, patch APIs and restore metadata."""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from swarmtest.agent.store import AgentStore  # noqa: E402
from swarmtest.framework.case import TestCase  # noqa: E402
from swarmtest.framework.config import PlatformConfig  # noqa: E402
from swarmtest.framework.knowledge import init_knowledge_dir  # noqa: E402
from swarmtest.framework.project import CaseRegistry, Project  # noqa: E402
from swarmtest.web.server import AgentService, _make_handler  # noqa: E402


def test_store_records_and_reads_patch_metadata(tmp_path: Path) -> None:
    store = AgentStore(tmp_path / "agent.db")
    try:
        store.record_patch("run_x", {
            "patch_id": "patch_abc12345",
            "case_name": "CASE_A",
            "kind": "workspace",
            "created_at": "2026-01-01T00:00:00+00:00",
            "files": [{"root": "workspace", "path": "cases/a.py", "action": "modified",
                       "display": "workspace/cases/a.py", "binary": False}],
            "binary_files": [],
            "additions": 2,
            "deletions": 1,
            "file_count": 1,
            "truncated": False,
            "restored": False,
            "restore_error": "disk full",
            "patch_file": "patch_abc12345.patch",
        })
        patches = store.get_patches("run_x")
        assert len(patches) == 1
        p = patches[0]
        assert p["patch_id"] == "patch_abc12345"
        assert p["files"][0]["path"] == "cases/a.py"
        assert p["restored"] is False and p["restore_error"] == "disk full"
        assert p["additions"] == 2 and p["deletions"] == 1
        assert store.get_patch("run_x", "patch_abc12345")["patch_file"] == "patch_abc12345.patch"
        assert store.get_patch("run_x", "patch_missing") is None
        assert store.get_patches("other_run") == []
    finally:
        store.close()


def test_web_run_patch_archive_and_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws_root = tmp_path / "workspace"
    proj_root = ws_root / "projects" / "demo"
    (proj_root / "cases").mkdir(parents=True)
    (ws_root / "project.yaml").write_text("active: demo\n", encoding="utf-8")
    init_knowledge_dir(proj_root / "knowledge", project="demo")
    kb_baseline = (proj_root / "knowledge" / "project.yaml").read_text(encoding="utf-8")
    case_file = proj_root / "cases" / "mutate.py"
    case_file.write_text("VALUE = 'baseline'\n", encoding="utf-8")
    project = Project(name="demo", root=proj_root)
    import swarmtest.framework.project as proj_mod
    monkeypatch.setattr(proj_mod, "load_project", lambda *a, **k: project)

    class MutatingCase(TestCase):
        name = "MUT_CASE"
        title = "mutating case"
        timeout = 5

        async def run(self) -> None:
            case_file.write_text("VALUE = 'during-run'\n", encoding="utf-8")
            (proj_root / "knowledge" / "project.yaml").write_text("name: hacked\n", encoding="utf-8")
            self.ctx.checks.record("ok", True)

    cfg = PlatformConfig(dut_id="PATCH-TEST", sim={"autostart": False})
    reg = CaseRegistry(cases=[MutatingCase], by_name={MutatingCase.name: MutatingCase})
    service = AgentService(cfg, data_dir=tmp_path / "var",
                           knowledge_dir=proj_root / "knowledge", registry=reg)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    s = requests.Session()
    s.trust_env = False
    try:
        resp = s.post(f"{base}/api/agent/run",
                      json={"cases": ["MUT_CASE"], "sim": False}, timeout=5)
        assert resp.status_code == 202
        run_id = resp.json()["run_id"]
        deadline = time.time() + 30
        run = None
        while time.time() < deadline:
            run = s.get(f"{base}/api/agent/runs/{run_id}", timeout=5).json()["run"]
            if run.get("finished_at"):
                break
            time.sleep(0.2)
        assert run and run["finished_at"]
        assert run["verdict"] == "pass"
        assert case_file.read_text(encoding="utf-8") == "VALUE = 'baseline'\n"
        assert (proj_root / "knowledge" / "project.yaml").read_text(
            encoding="utf-8") == kb_baseline

        detail = s.get(f"{base}/api/agent/runs/{run_id}", timeout=5).json()
        patches = detail["patches"]
        assert len(patches) == 1
        meta = patches[0]
        assert meta["case_name"] == "MUT_CASE"
        assert meta["kind"] == "workspace"
        assert meta["restored"] is True
        assert meta["restore_error"] == ""
        assert meta["file_count"] == 2
        assert meta["additions"] >= 2 and meta["deletions"] >= 2
        assert meta["patch_file"] == f"{meta['patch_id']}.patch"
        assert "diff" not in meta

        collection = s.get(f"{base}/api/agent/runs/{run_id}/patches", timeout=5).json()
        assert [p["patch_id"] for p in collection["patches"]] == [meta["patch_id"]]

        patch_detail = s.get(
            f"{base}/api/agent/runs/{run_id}/patches/{meta['patch_id']}", timeout=5).json()
        diff = patch_detail["patch"]["diff"]
        assert "VALUE = 'during-run'" in diff
        assert "VALUE = 'baseline'" in diff
        assert "name: hacked" in diff

        patch_file = service.data_dir / "runs" / run_id / "patches" / meta["patch_file"]
        assert patch_file.is_file()
        assert patch_file.read_text(encoding="utf-8") == diff
        manifest = json.loads((patch_file.parent / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["run_id"] == run_id
        assert manifest["patches"][0]["patch_id"] == meta["patch_id"]

        dl = s.get(
            f"{base}/api/agent/runs/{run_id}/patches/{meta['patch_id']}/download", timeout=5)
        assert dl.status_code == 200
        assert "attachment" in dl.headers.get("Content-Disposition", "")
        assert f"filename=\"{meta['patch_id']}.patch\"" in dl.headers.get("Content-Disposition", "")
        assert dl.text == diff

        assert s.get(f"{base}/api/agent/runs/{run_id}/patches/patch_missing",
                     timeout=5).status_code == 404
        assert s.get(f"{base}/api/agent/runs/nope/patches", timeout=5).status_code == 404

        kinds = [ev["kind"] for ev in detail["events"]]
        assert "guard_snapshot" in kinds
        assert "patch_captured" in kinds and "restore_done" in kinds
        cap = next(ev for ev in detail["events"] if ev["kind"] == "patch_captured")
        assert cap["data"]["patch_file"] == meta["patch_file"]
        assert cap["data"]["restored"] is True
        assert cap["data"]["additions"] == meta["additions"]

        # A restore failure recorded by the guard is surfaced in patch metadata.
        service.store.record_patch(run_id, {
            "patch_id": "patch_fail0001",
            "case_name": "MUT_CASE",
            "kind": "firmware",
            "files": [{"path": "src/main.c", "action": "modified",
                       "display": "firmware/src/main.c", "binary": False}],
            "restored": False,
            "restore_error": "firmware: src/main.c: PermissionError",
            "patch_file": "patch_fail0001.patch",
        })
        (patch_file.parent / "patch_fail0001.patch").write_text("fail diff\n", encoding="utf-8")
        fail_meta = s.get(f"{base}/api/agent/runs/{run_id}/patches", timeout=5).json()["patches"]
        failed = [p for p in fail_meta if p["patch_id"] == "patch_fail0001"][0]
        assert failed["restored"] is False
        assert "PermissionError" in failed["restore_error"]
        assert failed["patch_file"] == "patch_fail0001.patch"
    finally:
        httpd.shutdown()
        httpd.server_close()
        service.store.close()
