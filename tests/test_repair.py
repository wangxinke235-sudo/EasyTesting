import json
import threading
from http.server import ThreadingHTTPServer

import pytest
import requests

from fpga_autotest.agent import repair, archive
from fpga_autotest.agent.access import Denied, authenticate
from fpga_autotest.agent.baseline import sha, snapshot, MutationGateway, manifest
from fpga_autotest.framework.config import PlatformConfig
from fpga_autotest.sim.demo import create
from fpga_autotest.web.server import AgentService, _make_handler


@pytest.fixture
def demo(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "demo"
    project = create(root, enable=True)
    monkeypatch.setenv("FPGA_AUTOTEST_WORKSPACE", str(root / "workspace"))
    monkeypatch.setenv("EASYTESTING_ACCESS_FILE", str(root / "access.json"))
    svc = AgentService(PlatformConfig.load(project / "config.json"), data_dir=root / "var")
    client = requests.Session()
    client.trust_env = False
    client.headers["Authorization"] = "Bearer " + (root / "password").read_text()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(svc))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/api/agent/"
    try:
        yield url, svc, client
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        for t in svc._threads.values():
            t.join(35)
        svc.store.close()
        client.close()


SCOPE = dict(case_id="SIM_INCREMENT", sim=True, targets=["case", "firmware"])


def submit(demo, source=None):
    url, svc, client = demo
    if source:
        response = client.post(url + "runs/" + source + "/repair", json=SCOPE)
    else:
        response = client.post(url + "run", json=dict(cases=["SIM_INCREMENT"], sim=True))
    assert response.status_code == 202, response.text
    rid = response.json()["run_id"]
    svc._threads[rid].join(25)
    assert not svc._threads[rid].is_alive()
    data = client.get(url + "runs/" + rid).json()
    assert data["run"]["finished_at"], data
    if not source:
        assert data["run"]["status"] == "completed", data["run"]["diagnostics"]["error"]
        assert data["run"]["verdict"] == "fail"
    return rid, data


def test_T17_gates(demo, monkeypatch):
    url, svc, client = demo
    rid, _ = submit(demo)
    endpoint = url + "runs/" + rid + "/repair"
    policy = repair.policy(svc)
    policy["enabled"] = False
    assert client.post(endpoint, json=SCOPE).json()["error"] == "REPAIR_DISABLED"
    policy["enabled"] = True
    assert client.post(endpoint, json=dict(SCOPE, sim=False)).status_code == 403
    assert client.post(endpoint, json=dict(SCOPE, case_id="other")).status_code == 403
    assert client.post(endpoint, json=dict(SCOPE, targets=["all"])).status_code == 403
    invalid = requests.Session()
    invalid.trust_env = False
    assert invalid.post(endpoint, json=SCOPE).status_code == 401
    chat = authenticate("demo", client.headers["Authorization"]).narrow("chat")
    with pytest.raises(Denied):
        svc.start_repair(rid, chat, SCOPE)
    assert client.post(url.replace("agent/", "chat"), json={"message": "隔离修复并复测"}).json()["error"] == "REPAIR_DENIED"
    policy["provider"] = "model"
    assert client.post(endpoint, json=SCOPE).json()["error"] == "MODEL_LOOP_DISABLED"
    policy["provider"] = "typo"
    svc.config.llm = dict(model="fixture", base_url="http://127.0.0.1", tool_loop=True)
    assert client.post(endpoint, json=SCOPE).json()["error"] == "MODEL_LOOP_DISABLED"
    policy["provider"] = "demo"
    monkeypatch.setattr("fpga_autotest.agent.sandbox.shutil.which", lambda _: None)
    assert client.post(endpoint, json=SCOPE).json()["error"] == "ISOLATION_UNAVAILABLE"
    assert len(svc.store.list_runs()) == 1


def test_T18_end_to_end(demo, tmp_path):
    import subprocess
    import shutil
    url, svc, client = demo
    original, first = submit(demo)
    assert first["cases"][0]["checks"]["checks"][0]["actual"] == 2
    rid, result = submit(demo, original)
    run = result["run"]
    assert run["status"] == "completed", result
    assert rid != original and run["verdict"] == "fail"
    assert run["meta"]["source_run_id"] == original
    assert run["meta"]["access"]["source"] == "repair"
    assert result["cases"][0]["status"] == "failed"
    stream = client.get(url + "runs/" + rid + "/stream", timeout=5)
    assert "event: done" in stream.text and "patch_ready" in stream.text
    assert [e["data"]["actual"] for e in result["events"] if e["kind"] == "reproduced"] == [2, 2]
    summary = run["diagnostics"]
    assert summary["count"] == 2 and summary["resources"]["hardware"] == "not_applicable"
    assert summary["resources"]["simulator"] == "verified"
    assert [a["verdict"] for a in summary["attempts"]] == ["failed", "passed"]
    assert client.get(url + "runs/" + original).json() == first
    info, base = archive.get_baseline(svc.store, run["meta"]["baseline_id"])
    for number, attempt in enumerate(summary["attempts"]):
        patch, = attempt["patches"]
        assert patch["target"] == ("firmware" if number else "case")
        reply = client.get(url + f"runs/{rid}/patches/{patch['patch_id']}/download")
        assert sha(reply.content) == patch["sha256"]
        dest = tmp_path / str(number)
        shutil.copytree(base, dest)
        subprocess.run(["git", "apply", "--check", "-"], input=reply.content, cwd=dest / patch["target"], check=True)
        subprocess.run(["git", "apply", "-"], input=reply.content, cwd=dest / patch["target"], check=True)
        ticket = authenticate(svc.project, client.headers["Authorization"]).narrow("repair", task=rid)
        evidence = repair.observe(dest, info, manifest(snapshot(dest)), lambda: False, ticket)
        assert evidence == attempt["evidence"] and evidence["actual"] == (4 if number else 2)
        assert evidence["file"] == "case/example.py"
        assert (evidence["image"] == info["failure"]["image"]) == (number == 0)
    print("EVIDENCE", json.dumps(dict(source=original, repair=rid, result=summary), ensure_ascii=False))
    _, rerun = submit(demo)
    assert rerun["cases"][0]["checks"] == first["cases"][0]["checks"]


def test_T19_oracle(demo, monkeypatch):
    url, svc, client = demo
    original, result = submit(demo)
    info, src = archive.get_baseline(svc.store, result["run"]["meta"]["baseline_id"])
    ticket = authenticate("demo", client.headers["Authorization"]).narrow("repair")
    gateway = MutationGateway(ticket, info, src)
    for line in ("    expected = 2", "", "    async def run(self): pass"):
        proposal = repair.demo_proposal(1, info, src)["changes"]
        proposal[0]["content"] = proposal[0]["content"].replace("    expected = 4", line)
        with pytest.raises(Denied, match="REVIEW_REQUIRED"):
            gateway.propose(proposal, src.parent / "bad")
    with pytest.raises(Denied, match="REVIEW_REQUIRED"):
        repair.verify({}, {"actual": 4})
    monkeypatch.setattr(repair, "observe", lambda *args: dict(info["failure"], actual=4))
    rid, data = submit(demo, original)
    assert data["run"]["diagnostics"]["error"] == "BASELINE_NOT_REPRODUCED"
    assert not data["run"]["diagnostics"]["attempts"]


def test_T20_quarantine(demo, monkeypatch):
    url, svc, client = demo
    original, _ = submit(demo)
    monkeypatch.setattr(repair.Experiment, "restore", lambda _: False)
    rid, data = submit(demo, original)
    summary = data["run"]["diagnostics"]
    assert summary["resources"]["simulator"] == "quarantined"
    assert summary["attempts"][1]["verdict"] == "passed"
    endpoint = url + "runs/" + original + "/repair"
    assert client.post(endpoint, json=SCOPE).status_code == 409
    repair.policy(svc)["enabled"] = False
    assert client.post(endpoint, json=SCOPE).json()["error"] == "REPAIR_DISABLED"
    pid = summary["attempts"][1]["patches"][0]["patch_id"]
    assert client.get(url + f"runs/{rid}/patches/{pid}/download").ok
    assert not list((svc.data_dir / "diagnostics/work").iterdir())


def test_T17_model_contract_and_T11_external_edit(demo, monkeypatch):
    url, svc, client = demo
    source, _ = submit(demo)
    repair.policy(svc)["provider"] = "model"
    svc.config.llm = dict(model="fixture", base_url="http://127.0.0.1", tool_loop=True)
    live = svc.workspace.root / "sim_firmware/logic.py"
    live.write_text("# external revision")
    seen = []

    def suggest(self, system, user, **options):
        data = json.loads(user)
        assert not any(k in user for k in ["api_key", "base_url", str(svc.data_dir)])
        seen.append(data["attempt"])
        start = data["files"]["firmware/logic.py"]
        assert "return x - 1" in start["content"]
        return dict(purpose="外部编辑保留", changes=[
            dict(target="firmware", path="logic.py", action="modify", old=start["old"],
                 content=start["content"].replace("x - 1", "x + 1"))])
    monkeypatch.setattr(repair.LlmClient, "complete_json", suggest)
    rid, result = submit(demo, source)
    assert seen == [1] and live.read_text() == "# external revision"
    assert result["run"]["diagnostics"]["resources"]["source"] == "review"
    assert result["run"]["diagnostics"]["attempts"][0]["verdict"] == "passed"
    assert any(e["kind"] == "baseline_changed" for e in result["events"])


def test_T09_cancel_after_archive(demo, monkeypatch):
    url, svc, client = demo
    original, _ = submit(demo)
    publish = archive.publish
    ready = threading.Event()
    resume = threading.Event()

    def pause(job):
        publish(job)
        ready.set()
        resume.wait(10)
        return True

    monkeypatch.setattr(archive, "publish", pause)
    response = client.post(url + "runs/" + original + "/repair", json=SCOPE)
    rid = response.json()["run_id"]
    assert ready.wait(10)
    try:
        assert client.post(url + "runs/" + rid + "/cancel").json()["cancelled"]
    finally:
        resume.set()
    svc._threads[rid].join(10)
    data = client.get(url + "runs/" + rid).json()["run"]
    assert data["status"] == "cancelled"
    assert data["diagnostics"]["attempts"][0]["verdict"] == "cancelled"
    assert data["diagnostics"]["count"] == 1
    assert not list((svc.data_dir / "diagnostics/work").iterdir())
