"""Stage D: controlled diagnosis-time code edits (gateway, permissions, web run)."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from swarmtest.agent.edit_gateway import EditGateway, EditGatewayError  # noqa: E402
from swarmtest.agent.permissions import (  # noqa: E402
    Permission, CHAT_PROFILE, DIAGNOSE_PROFILE, KNOWLEDGE_EDITOR_PROFILE,
    OPERATOR_EDIT_PROFILE, OPERATOR_PROFILE, PermissionDenied, resolve_run_profile,
)
from swarmtest.agent.tools import available_tool_schemas  # noqa: E402
from swarmtest.framework.case import TestCase  # noqa: E402
from swarmtest.framework.config import FirmwareConfig, PlatformConfig  # noqa: E402
from swarmtest.framework.knowledge import init_knowledge_dir  # noqa: E402
from swarmtest.framework.project import CaseRegistry, Project  # noqa: E402
from swarmtest.web.server import AgentService, _make_handler  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True)
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "edit-test")
    _git(repo, "config", "user.email", "edit-test@example.com")


def _tool_names(schemas: list[dict]) -> set[str]:
    return {s["function"]["name"] for s in schemas}


def test_remediation_profile_and_chat_cannot_escalate() -> None:
    assert OPERATOR_EDIT_PROFILE.allows(Permission.CASE_SCRIPT_EDIT)
    assert OPERATOR_EDIT_PROFILE.allows(Permission.FIRMWARE_SOURCE_EDIT)
    assert OPERATOR_EDIT_PROFILE.allows(Permission.CASES_RUN)
    assert not OPERATOR_EDIT_PROFILE.allows(Permission.KNOWLEDGE_WRITE)
    assert not OPERATOR_EDIT_PROFILE.allows(Permission.VCS_COMMIT)
    serialized = OPERATOR_EDIT_PROFILE.to_dict()
    assert serialized["id"] == "operator_edit"
    assert "case_script_edit" in serialized["permissions"]
    assert "firmware_source_edit" in serialized["permissions"]

    # Existing profiles stay default-deny for code edits.
    assert not CHAT_PROFILE.allows(Permission.CASE_SCRIPT_EDIT)
    assert not OPERATOR_PROFILE.allows(Permission.CASE_SCRIPT_EDIT)
    assert not KNOWLEDGE_EDITOR_PROFILE.allows(Permission.CASE_SCRIPT_EDIT)

    assert resolve_run_profile(None, allow_diagnose_edits=False) is OPERATOR_PROFILE
    assert resolve_run_profile(None, allow_diagnose_edits=True) is OPERATOR_EDIT_PROFILE
    # Chat-triggered runs never gain edit capabilities from the project switch.
    assert resolve_run_profile(CHAT_PROFILE, allow_diagnose_edits=True) is CHAT_PROFILE
    assert resolve_run_profile(CHAT_PROFILE, allow_diagnose_edits=False) is CHAT_PROFILE
    assert resolve_run_profile(DIAGNOSE_PROFILE, allow_diagnose_edits=True) is DIAGNOSE_PROFILE


def test_edit_gateway_enforces_scopes_paths_and_permissions(tmp_path: Path) -> None:
    proj = tmp_path / "ws" / "projects" / "demo"
    (proj / "cases").mkdir(parents=True)
    (proj / "knowledge").mkdir()
    case_file = proj / "cases" / "demo_case.py"
    case_file.write_text("VALUE = 'bad'\n", encoding="utf-8")
    dup_file = proj / "cases" / "dup.py"
    dup_file.write_text("X = 1\nX = 2\n", encoding="utf-8")
    (proj / "knowledge" / "project.yaml").write_text("name: demo\n", encoding="utf-8")

    fw = tmp_path / "fw"
    (fw / "src").mkdir(parents=True)
    (fw / "build").mkdir()
    (fw / "out").mkdir()
    (fw / "artifacts").mkdir()
    (fw / ".git").mkdir()
    main_c = fw / "src" / "main.c"
    main_c.write_text("int main(){return 0;}\n", encoding="utf-8")
    (fw / "build" / "out.c").write_text("build\n", encoding="utf-8")
    (fw / "src" / "bin.c").write_bytes(b"\x00binary")
    (fw / ".git" / "config").write_text("[core]\n", encoding="utf-8")

    gw = EditGateway(
        profile=OPERATOR_EDIT_PROFILE, project_root=proj, firmware_root=fw,
        firmware_excluded=("build", "out", "artifacts"),
    )
    assert gw.available_scopes() == ["case", "firmware"]
    names = _tool_names(available_tool_schemas(gw))
    assert {"read_case_script", "edit_case_script",
            "read_firmware_file", "edit_firmware_file"} <= names

    read_case = gw.read_file("case", "demo_case.py")
    assert read_case["content"] == "VALUE = 'bad'\n"
    rec_case = gw.apply_edit("case", "cases/demo_case.py", "VALUE = 'bad'", "VALUE = 'fixed'")
    assert rec_case["display"] == "workspace/cases/demo_case.py"
    assert case_file.read_text(encoding="utf-8") == "VALUE = 'fixed'\n"
    assert gw.edits == [rec_case]

    rec_fw = gw.apply_edit("firmware", "src/main.c", "return 0;", "return 1;")
    assert rec_fw["display"] == "firmware/src/main.c"
    assert main_c.read_text(encoding="utf-8") == "int main(){return 1;}\n"

    # Path, suffix, scope and exact-match protections.
    for args in [
        ("case", "../knowledge/project.yaml", "name: demo", "hacked"),
        ("case", "notes.txt", "a", "b"),
        ("case", ".hidden.py", "a", "b"),
        ("case", "demo_case.py", "NOT_FOUND", "x"),
        ("case", "dup.py", "X", "Y"),
        ("case", "demo_case.py", "VALUE = 'fixed'", "VALUE = 'fixed'"),
        ("firmware", "build/out.c", "build", "hacked"),
        ("firmware", "out/x.c", "a", "b"),
        ("firmware", "artifacts/a.c", "a", "b"),
        ("firmware", ".git/config", "[core]", "hacked"),
        ("firmware", "../escape.c", "a", "b"),
        ("firmware", "src/bin.c", "a", "b"),
        ("firmware", "src/missing.c", "a", "b"),
    ]:
        with pytest.raises(EditGatewayError):
            gw.apply_edit(*args)
    assert (proj / "knowledge" / "project.yaml").read_text(encoding="utf-8") == "name: demo\n"
    assert dup_file.read_text(encoding="utf-8") == "X = 1\nX = 2\n"
    assert (fw / "build" / "out.c").read_text(encoding="utf-8") == "build\n"
    assert (fw / "src" / "bin.c").read_bytes() == b"\x00binary"

    # Profiles without edit capabilities get no edit tools and are denied by the gateway.
    for profile in (CHAT_PROFILE, DIAGNOSE_PROFILE, OPERATOR_PROFILE):
        denied_gw = EditGateway(
            profile=profile, project_root=proj, firmware_root=fw,
            firmware_excluded=("build", "out", "artifacts"),
        )
        assert denied_gw.available_scopes() == []
        denied_names = _tool_names(available_tool_schemas(denied_gw))
        assert not ({"edit_case_script", "edit_firmware_file"} & denied_names)
        with pytest.raises(PermissionDenied):
            denied_gw.apply_edit("case", "demo_case.py", "VALUE = 'fixed'", "VALUE = 'hacked'")
    assert case_file.read_text(encoding="utf-8") == "VALUE = 'fixed'\n"


class _EditFakeLlmHandler(BaseHTTPRequestHandler):
    calls: list[dict] = []

    def log_message(self, *args) -> None:
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).calls.append(body)
        step = len(type(self).calls) - 1
        if step == 0:
            message = {
                "role": "assistant", "content": "",
                "tool_calls": [
                    {
                        "id": "call_read_case", "type": "function",
                        "function": {
                            "name": "read_case_script",
                            "arguments": json.dumps({"path": "mutate_case.py"}),
                        },
                    },
                    {
                        "id": "call_read_fw", "type": "function",
                        "function": {
                            "name": "read_firmware_file",
                            "arguments": json.dumps({"path": "src/main.c"}),
                        },
                    },
                ],
            }
        elif step == 1:
            message = {
                "role": "assistant", "content": "",
                "tool_calls": [
                    {
                        "id": "call_edit_case", "type": "function",
                        "function": {
                            "name": "edit_case_script",
                            "arguments": json.dumps({
                                "path": "mutate_case.py",
                                "old_text": "VALUE = 'baseline'",
                                "new_text": "VALUE = 'during-run'",
                            }),
                        },
                    },
                    {
                        "id": "call_edit_fw", "type": "function",
                        "function": {
                            "name": "edit_firmware_file",
                            "arguments": json.dumps({
                                "path": "src/main.c",
                                "old_text": "int main(){return 0;}",
                                "new_text": "int main(){return 1;}",
                            }),
                        },
                    },
                ],
            }
        else:
            message = {
                "role": "assistant",
                "content": json.dumps({
                    "root_cause": "用例脚本与固件逻辑存在待验证修改",
                    "summary": "已临时修改用例脚本和固件源码用于验证，运行结束自动还原",
                    "hypotheses": [{
                        "cause": "用例脚本与固件返回值不一致",
                        "evidence": "read/edit tools",
                        "suggestion": "根据补丁备份人工评审后正式修改",
                        "confidence": "medium",
                    }],
                    "analysis": "临时修改 cases/mutate_case.py 与固件 src/main.c；运行结束自动还原，未提交 git。",
                }, ensure_ascii=False),
            }
        data = json.dumps({"choices": [{"message": message}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_web_run_edit_patch_restore_without_commit(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws_root = tmp_path / "workspace"
    proj_root = ws_root / "projects" / "demo"
    (proj_root / "cases").mkdir(parents=True)
    (ws_root / "project.yaml").write_text("active: demo\n", encoding="utf-8")
    init_knowledge_dir(proj_root / "knowledge", project="demo")
    case_file = proj_root / "cases" / "mutate_case.py"
    case_file.write_text("VALUE = 'baseline'\n", encoding="utf-8")
    project = Project(name="demo", root=proj_root)
    import swarmtest.framework.project as proj_mod
    monkeypatch.setattr(proj_mod, "load_project", lambda *a, **k: project)

    fw_repo = tmp_path / "fw"
    _init_git_repo(fw_repo)
    (fw_repo / "src").mkdir()
    main_c = fw_repo / "src" / "main.c"
    main_c.write_text("int main(){return 0;}\n", encoding="utf-8")
    _git(fw_repo, "add", ".")
    _git(fw_repo, "commit", "-q", "-m", "baseline")
    head_before = _git(fw_repo, "rev-parse", "HEAD")

    class EditFailCase(TestCase):
        name = "EDIT_FAIL"
        title = "failing case for diagnosis edit"
        timeout = 5

        async def run(self) -> None:
            self.ctx.checks.record("temp", False, expected="ok", actual="bad", detail="forced failure")

    cfg = PlatformConfig(
        dut_id="EDIT-TEST",
        sim={"autostart": False},
        firmware=FirmwareConfig(repo_dir=str(fw_repo)),
    )
    cfg.run_policy["allow_diagnose_edits"] = True

    _EditFakeLlmHandler.calls = []
    llm_srv = ThreadingHTTPServer(("127.0.0.1", 0), _EditFakeLlmHandler)
    llm_port = llm_srv.server_address[1]
    threading.Thread(target=llm_srv.serve_forever, daemon=True).start()
    cfg.llm = {
        "base_url": f"http://127.0.0.1:{llm_port}/v1",
        "model": "fake-edit-model",
        "tool_loop": True,
    }

    reg = CaseRegistry(cases=[EditFailCase], by_name={EditFailCase.name: EditFailCase})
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
                      json={"cases": ["EDIT_FAIL"], "sim": False}, timeout=5)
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
        assert run["verdict"] == "fail"
        profile_meta = run["meta"]["permission_profile"]
        assert profile_meta["id"] == "operator_edit"
        assert "case_script_edit" in profile_meta["permissions"]
        assert "firmware_source_edit" in profile_meta["permissions"]
        assert "knowledge_write" not in profile_meta["permissions"]

        # Edits were made during diagnosis, then fully restored at run end.
        assert case_file.read_text(encoding="utf-8") == "VALUE = 'baseline'\n"
        assert main_c.read_text(encoding="utf-8") == "int main(){return 0;}\n"
        assert _git(fw_repo, "rev-parse", "HEAD") == head_before
        assert _git(fw_repo, "status", "--porcelain") == ""

        detail = s.get(f"{base}/api/agent/runs/{run_id}", timeout=5).json()
        case = detail["cases"][0]
        edits = case["diagnosis"]["edits"]
        assert len(edits) == 2
        assert {e["display"] for e in edits} == {
            "workspace/cases/mutate_case.py", "firmware/src/main.c",
        }
        patches = detail["patches"]
        assert len(patches) == 1
        patch = patches[0]
        assert patch["case_name"] == "EDIT_FAIL"
        assert patch["kind"] == "mixed"
        assert patch["restored"] is True
        assert patch["file_count"] == 2
        assert {(f["display"], f["action"]) for f in patch["files"]} == {
            ("workspace/cases/mutate_case.py", "modified"),
            ("firmware/src/main.c", "modified"),
        }
        patch_detail = s.get(
            f"{base}/api/agent/runs/{run_id}/patches/{patch['patch_id']}", timeout=5).json()
        diff = patch_detail["patch"]["diff"]
        assert "VALUE = 'during-run'" in diff and "VALUE = 'baseline'" in diff
        assert "int main(){return 1;}" in diff and "int main(){return 0;}" in diff
        assert patch_detail["patch"]["patch_file"] == patch["patch_file"]
        assert (service.data_dir / "runs" / run_id / "patches" /
                patch["patch_file"]).read_text(encoding="utf-8") == diff

        kinds = [ev["kind"] for ev in detail["events"]]
        assert kinds.count("code_edit") == 2
        assert "code_edit_summary" in kinds
        assert "patch_captured" in kinds and "restore_done" in kinds
        assert kinds.index("code_edit") < kinds.index("patch_captured") < kinds.index("restore_done")
        assert kinds.index("restore_done") < kinds.index("run_finish")

        # The LLM was offered both base and edit tools; no knowledge-write tools.
        offered = _tool_names(_EditFakeLlmHandler.calls[0]["tools"])
        assert {"read_case_script", "edit_case_script",
                "read_firmware_file", "edit_firmware_file"} <= offered
        assert not any("knowledge_write" in n or n.startswith("git") for n in offered)
        assert len(_EditFakeLlmHandler.calls) == 3
    finally:
        httpd.shutdown()
        httpd.server_close()
        llm_srv.shutdown()
        llm_srv.server_close()
        service.store.close()
