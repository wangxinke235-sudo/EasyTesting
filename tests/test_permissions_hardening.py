"""Hardening: scoped permissions, guard concurrency/exclusions, patch apply, KB locking."""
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

from swarmtest.agent.edit_gateway import (  # noqa: E402
    EditGateway, EditGatewayError, PatchApplyError, apply_reviewed_patch,
)
from swarmtest.agent.permissions import (  # noqa: E402
    CHAT_PROFILE, OPERATOR_EDIT_PROFILE, Permission, PermissionProfile,
    PermissionScope, ProfileId, resolve_run_profile,
)
from swarmtest.framework.workspace_guard import (  # noqa: E402
    WorkspaceGuard, acquire_guard_lock,
)
from swarmtest.agent.store import AgentStore  # noqa: E402
from swarmtest.framework.config import PlatformConfig  # noqa: E402
from swarmtest.framework.knowledge import init_knowledge_dir  # noqa: E402
from swarmtest.framework.project import CaseRegistry, Project  # noqa: E402
from swarmtest.web.server import AgentService, _make_handler  # noqa: E402


def _project(tmp_path: Path) -> Path:
    proj = tmp_path / "ws" / "projects" / "demo"
    (proj / "cases").mkdir(parents=True)
    (proj / "knowledge").mkdir()
    (proj / "cases" / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (proj / "knowledge" / "project.yaml").write_text("name: demo\n", encoding="utf-8")
    return proj


def _firmware(tmp_path: Path) -> Path:
    fw = tmp_path / "fw"
    for d in ("src/driver", "src/app", "build", "scripts", "constraints"):
        (fw / d).mkdir(parents=True)
    (fw / "src" / "driver" / "pll.c").write_text("int pll = 0;\n", encoding="utf-8")
    (fw / "src" / "app" / "main.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    (fw / "Makefile").write_text("all:\n\techo hi\n", encoding="utf-8")
    (fw / "constraints" / "pins.xdc").write_text("# xdc\n", encoding="utf-8")
    (fw / "build" / "out.c").write_text("build\n", encoding="utf-8")
    return fw


def test_scope_binding_and_profile_invariants(tmp_path: Path) -> None:
    # Only operator_edit may ever carry code-edit permissions.
    with pytest.raises(ValueError):
        PermissionProfile.of(ProfileId.CHAT, Permission.CASE_SCRIPT_EDIT)
    with pytest.raises(ValueError):
        PermissionProfile.of(ProfileId.OPERATOR, Permission.FIRMWARE_SOURCE_EDIT)

    assert resolve_run_profile(CHAT_PROFILE, allow_diagnose_edits=True) is CHAT_PROFILE
    scoped = resolve_run_profile(
        None, allow_diagnose_edits=True, project_id="demo",
        firmware_allow=("src/app",), firmware_deny=("src/app/secret.c",),
        high_risk_edits=False,
    )
    assert scoped.id is ProfileId.OPERATOR_EDIT
    assert scoped.scope is not None and scoped.scope.project_id == "demo"
    assert scoped.allows(Permission.CASE_SCRIPT_EDIT)
    assert scoped.to_dict()["scope"]["firmware_allow"] == ["src/app"]
    # Immutability: frozen dataclass and with_scope returns a new object.
    with pytest.raises(Exception):
        scoped.scope = PermissionScope(project_id="other")  # type: ignore[misc]
    other = scoped.with_scope(PermissionScope(project_id="other"))
    assert other is not scoped and scoped.scope.project_id == "demo"

    proj = _project(tmp_path)
    fw = _firmware(tmp_path)
    gw = EditGateway(profile=scoped, project_root=proj, firmware_root=fw)
    # Allowlist permits src/app but blocks driver, build scripts, constraints and denylist.
    gw.apply_edit("firmware", "src/app/main.c", "return 0;", "return 1;")
    for rel in ("src/driver/pll.c", "Makefile", "constraints/pins.xdc", "build/out.c",
                "scripts/run.sh"):
        with pytest.raises(EditGatewayError):
            gw.apply_edit("firmware", rel, "x", "y")
    # Project binding mismatch exposes no case root.
    import swarmtest.framework.project as proj_mod
    orig = proj_mod.load_project
    try:
        proj_mod.load_project = lambda name=None, **k: Project(name="another", root=proj)
        from swarmtest.agent.edit_gateway import build_edit_gateway
        cfg = PlatformConfig(dut_id="SCOPE")
        built = build_edit_gateway(cfg, profile=scoped, project="another")
        assert built.case_root is None
    finally:
        proj_mod.load_project = orig


def test_edit_gateway_budget_syntax_and_high_risk(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    fw = _firmware(tmp_path)
    gw = EditGateway(
        profile=OPERATOR_EDIT_PROFILE, project_root=proj, firmware_root=fw,
        firmware_excluded=("build",), max_edit_lines=2, max_edit_files=1,
    )
    # Python syntax error is refused and file left untouched.
    with pytest.raises(EditGatewayError, match="syntax error"):
        gw.apply_edit("case", "a.py", "VALUE = 1", "VALUE = (")
    assert (proj / "cases" / "a.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    # High-risk core driver edit requires explicit approval.
    with pytest.raises(EditGatewayError, match="high-risk"):
        gw.apply_edit("firmware", "src/driver/pll.c", "int pll = 0;", "int pll = 1;")

    # Budget: <=2 lines and 1 file per run.
    gw.apply_edit("case", "a.py", "VALUE = 1", "VALUE = 2")
    with pytest.raises(EditGatewayError, match="edit budget"):
        gw.apply_edit("case", "a.py", "VALUE = 2", "VALUE = 3\nEXTRA = 1\n")
    # second file denied by file budget
    (proj / "cases" / "b.py").write_text("B = 1\n", encoding="utf-8")
    with pytest.raises(EditGatewayError, match="edit budget"):
        gw.apply_edit("case", "b.py", "B = 1", "B = 2")

    # Audit log records allowed and denied attempts with reasons.
    actions = [e["action"] for e in gw.audit_log]
    assert "edit" in actions and actions.count("edit_denied") >= 3
    assert any(e.get("high_risk") for e in gw.audit_log)

    # Opt-in high-risk + larger budget allows the driver edit.
    gw2 = EditGateway(
        profile=OPERATOR_EDIT_PROFILE.with_scope(PermissionScope(high_risk_edits=True)),
        project_root=proj, firmware_root=fw, firmware_excluded=("build",),
        max_edit_lines=40, max_edit_files=4,
    )
    rec = gw2.apply_edit("firmware", "src/driver/pll.c", "int pll = 0;", "int pll = 1;",
                         step_id="step_2", context="case=CASE_A tool=edit_firmware_file")
    assert rec["path"] == "src/driver/pll.c"
    assert gw2.audit_log[-1]["step_id"] == "step_2"


def test_guard_excludes_binary_artifacts_and_rejects_symlink_escape(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    (proj / "cases" / "wave.vcd").write_text("wave\n", encoding="utf-8")
    (proj / "cases" / "top.bit").write_bytes(b"bit")
    (proj / "cases" / "ignored.log").write_text("tmp\n", encoding="utf-8")
    (proj / ".gitignore").write_text("*.log\n", encoding="utf-8")
    spec = {"kind": "workspace", "root": proj, "mode": "copy",
            "prefixes": ["cases", "knowledge"], "excluded_prefixes": []}
    guard = WorkspaceGuard([spec], tmp_path / "r1" / "snapshot")
    guard.begin()
    (proj / "cases" / "wave.vcd").write_text("changed\n", encoding="utf-8")
    (proj / "cases" / "top.bit").write_bytes(b"changed")
    (proj / "cases" / "ignored.log").write_text("changed\n", encoding="utf-8")
    (proj / "cases" / "a.py").write_text("VALUE = 9\n", encoding="utf-8")
    res = guard.finalize()
    assert res.restored
    files = {f["path"] for p in res.patches for f in p.files}
    assert "cases/a.py" in files
    assert "cases/wave.vcd" not in files and "cases/top.bit" not in files
    assert "cases/ignored.log" not in files

    # Symlink escape: restoring a change whose path is a symlink outside root is refused.
    outside = tmp_path / "outside.py"
    outside.write_text("safe\n", encoding="utf-8")
    proj2 = _project(tmp_path / "second")
    link = proj2 / "cases" / "evil.py"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    spec2 = {"kind": "workspace", "root": proj2, "mode": "copy",
             "prefixes": ["cases"], "excluded_prefixes": []}
    guard2 = WorkspaceGuard([spec2], tmp_path / "r2" / "snapshot")
    guard2.begin()
    # Guard never follows symlinks: symlink files are skipped, never backed up,
    # restored, or written through (edit gateway also rejects symlinks outright).
    link.write_text("through-link\n", encoding="utf-8")
    res2 = guard2.finalize()
    assert res2.restored and not res2.errors
    assert outside.read_text(encoding="utf-8") == "through-link\n"
    assert res2.patches == []
    # A path whose parent directory is a symlink cannot be restored outside root.
    from swarmtest.framework.workspace_guard import _safe_target
    with pytest.raises(RuntimeError):
        _safe_target(proj2, "../outside.py")


def test_guard_rwlock_allows_concurrent_readers_and_exclusive_writer() -> None:
    key = f"rwlock-{time.time_ns()}"
    r1 = acquire_guard_lock(key, exclusive=False)
    r2 = acquire_guard_lock(key, exclusive=False)  # readers do not block each other
    written: list[bool] = []

    def writer() -> None:
        lock = acquire_guard_lock(key, exclusive=True)
        try:
            written.append(True)
        finally:
            lock.release()

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    time.sleep(0.1)
    assert written == []  # writer waits for readers
    r1.release()
    time.sleep(0.05)
    assert written == []  # one reader remains
    r2.release()
    t.join(timeout=2)
    assert written == [True]


def test_reviewed_patch_apply_and_conflicts(tmp_path: Path) -> None:
    proj = _project(tmp_path)
    fw = _firmware(tmp_path)
    (fw / "src" / "app" / "main.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    spec_w = {"kind": "workspace", "root": proj, "mode": "copy",
              "prefixes": ["cases"], "excluded_prefixes": []}
    spec_f = {"kind": "firmware", "root": fw, "mode": "copy",
              "prefixes": ["src/app"], "excluded_prefixes": []}
    guard = WorkspaceGuard([spec_w, spec_f], tmp_path / "r" / "snapshot")
    guard.begin()
    (proj / "cases" / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
    (fw / "src" / "app" / "main.c").write_text("int main(){return 1;}\n", encoding="utf-8")
    res = guard.finalize()
    assert res.restored
    patch = res.patches[0].to_dict()

    # Baseline matches: apply both files.
    out = apply_reviewed_patch(patch=patch, workspace_root=proj, firmware_root=fw)
    assert out["files"] == 2
    assert (proj / "cases" / "a.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert (fw / "src" / "app" / "main.c").read_text(encoding="utf-8") == "int main(){return 1;}\n"

    # Restore baseline, then modify one file: apply must conflict and write nothing.
    (proj / "cases" / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (fw / "src" / "app" / "main.c").write_text("int main(){return 0;}\n", encoding="utf-8")
    (fw / "src" / "app" / "main.c").write_text("int main(){return 7;}\n", encoding="utf-8")
    with pytest.raises(PatchApplyError) as exc:
        apply_reviewed_patch(patch=patch, workspace_root=proj, firmware_root=fw)
    assert exc.value.status_code == 409
    assert (proj / "cases" / "a.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (fw / "src" / "app" / "main.c").read_text(encoding="utf-8") == "int main(){return 7;}\n"

    # Truncated and binary patches are refused.
    with pytest.raises(PatchApplyError):
        apply_reviewed_patch(patch={**patch, "truncated": True},
                             workspace_root=proj, firmware_root=fw)
    bin_patch = {**patch, "files": [{**patch["files"][0], "binary": True}]}
    with pytest.raises(PatchApplyError):
        apply_reviewed_patch(patch=bin_patch, workspace_root=proj, firmware_root=fw)


def test_knowledge_optimistic_lock_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import swarmtest.framework.project as proj_mod
    proj = _project(tmp_path)
    proj_mod_proj = Project(name="demo", root=proj)
    monkeypatch.setattr(proj_mod, "load_project", lambda *a, **k: proj_mod_proj)
    cfg = PlatformConfig(dut_id="KB-LOCK", sim={"autostart": False})
    service = AgentService(cfg, data_dir=tmp_path / "var",
                           knowledge_dir=proj / "knowledge",
                           registry=CaseRegistry())
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    s = requests.Session()
    s.trust_env = False
    try:
        # New file creation works without a version.
        w = s.post(f"{base}/api/knowledge/file",
                   json={"path": "docs/known_issues.md", "content": "v1"}, timeout=5)
        assert w.status_code == 200
        v1 = w.json()["version"]
        got = s.get(f"{base}/api/knowledge/file", params={"path": "docs/known_issues.md"},
                    timeout=5).json()
        assert got["version"] == v1
        # Overwrite without version is rejected once the file exists.
        assert s.post(f"{base}/api/knowledge/file",
                      json={"path": "docs/known_issues.md", "content": "v2"},
                      timeout=5).status_code == 409
        # Correct version succeeds and rotates the version.
        w2 = s.post(f"{base}/api/knowledge/file",
                    json={"path": "docs/known_issues.md", "content": "v2", "version": v1},
                    timeout=5)
        assert w2.status_code == 200 and w2.json()["version"] != v1
        # Stale version (concurrent writer) is rejected with 409.
        stale = s.post(f"{base}/api/knowledge/file",
                       json={"path": "docs/known_issues.md", "content": "v3", "version": v1},
                       timeout=5)
        assert stale.status_code == 409 and stale.json().get("conflict") is True
        assert s.get(f"{base}/api/knowledge/file", params={"path": "docs/known_issues.md"},
                     timeout=5).json()["content"] == "v2"
    finally:
        httpd.shutdown()
        httpd.server_close()
        service.store.close()


def test_patch_apply_http_endpoint_and_project_binding(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import swarmtest.framework.project as proj_mod
    from swarmtest.framework.case import TestCase
    proj = _project(tmp_path)
    init_knowledge_dir(proj / "knowledge", project="demo", force=True)
    project = Project(name="demo", root=proj)
    monkeypatch.setattr(proj_mod, "load_project", lambda *a, **k: project)
    case_file = proj / "cases" / "mutate.py"
    case_file.write_text("VALUE = 'baseline'\n", encoding="utf-8")

    class MutCase(TestCase):
        name = "MUT_HARD"
        title = "mutating"
        timeout = 5

        async def run(self) -> None:
            case_file.write_text("VALUE = 'during-run'\n", encoding="utf-8")
            self.ctx.checks.record("ok", True)

    cfg = PlatformConfig(dut_id="PATCH-APPLY", sim={"autostart": False})
    reg = CaseRegistry(cases=[MutCase], by_name={MutCase.name: MutCase})
    service = AgentService(cfg, data_dir=tmp_path / "var",
                           knowledge_dir=proj / "knowledge", registry=reg)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    s = requests.Session()
    s.trust_env = False
    try:
        started = s.post(f"{base}/api/agent/run",
                         json={"cases": ["MUT_HARD"], "sim": False}, timeout=5).json()
        run_id = started["run_id"]
        deadline = time.time() + 30
        detail = None
        while time.time() < deadline:
            detail = s.get(f"{base}/api/agent/runs/{run_id}", timeout=5).json()
            if detail["run"].get("finished_at"):
                break
            time.sleep(0.2)
        assert detail["run"].get("finished_at")
        patch = detail["patches"][0]
        assert case_file.read_text(encoding="utf-8") == "VALUE = 'baseline'\n"

        applied = s.post(
            f"{base}/api/agent/runs/{run_id}/patches/{patch['patch_id']}/apply", timeout=5)
        assert applied.status_code == 200
        assert applied.json()["files"] == 1
        assert case_file.read_text(encoding="utf-8") == "VALUE = 'during-run'\n"
        after = s.get(f"{base}/api/agent/runs/{run_id}/patches", timeout=5).json()["patches"]
        assert after[0]["applied_at"]

        # File changed after capture -> conflict, nothing written.
        case_file.write_text("VALUE = 'baseline'\n", encoding="utf-8")
        conflict = s.post(
            f"{base}/api/agent/runs/{run_id}/patches/{patch['patch_id']}/apply", timeout=5)
        assert conflict.status_code == 200  # baseline restored again -> apply succeeds
        assert case_file.read_text(encoding="utf-8") == "VALUE = 'during-run'\n"
        case_file.write_text("VALUE = 'human-edit'\n", encoding="utf-8")
        refused = s.post(
            f"{base}/api/agent/runs/{run_id}/patches/{patch['patch_id']}/apply", timeout=5)
        assert refused.status_code == 409
        assert case_file.read_text(encoding="utf-8") == "VALUE = 'human-edit'\n"
        assert s.post(f"{base}/api/agent/runs/{run_id}/patches/patch_missing/apply",
                      timeout=5).status_code == 404
    finally:
        httpd.shutdown()
        httpd.server_close()
        service.store.close()
