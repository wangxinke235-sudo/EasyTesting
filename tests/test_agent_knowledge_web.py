"""Tests for knowledge base, agent diagnosis (rule + LLM loop), and web API."""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from swarmtest.agent.diagnose import diagnose_case  # noqa: E402
from swarmtest.agent.llm import LlmClient, LlmConfig  # noqa: E402
from swarmtest.agent.runner import make_agent_runner  # noqa: E402
from swarmtest.agent.store import AgentStore, new_agent_run_id  # noqa: E402
from swarmtest.cases.base import ShellCase  # noqa: E402
from swarmtest.framework.case import (  # noqa: E402
    CaseResult, CheckRecorder, StepLogger, TestCase, TestContext,
)
from swarmtest.framework.config import PlatformConfig, TargetConfig  # noqa: E402
from swarmtest.framework.knowledge import (  # noqa: E402
    KnowledgeBase, init_knowledge_dir,
)
from swarmtest.framework.runtime_env import prepare_sim  # noqa: E402
from swarmtest.web.server import AgentService, _make_handler  # noqa: E402


def _local_config() -> PlatformConfig:
    return PlatformConfig(
        dut_id="SIM-TEST",
        sim={"autostart": True, "port": 0},
        targets={"ipu": TargetConfig(
            name="ipu",
            conn={"host": "127.0.0.1", "port": 2323, "connect_minwait": 0.1},
            idle_resp="Huawei LiteOS #",
            send_chunk_size=64,
            post_send_delay=0.01,
            read_timeout=0.3,
            hang_timeout=30,
        )},
    )


class StatusCase(ShellCase):
    name = "LOCAL_STATUS"
    title = "status fixture"
    tags = ("local",)
    timeout = 30

    async def run(self) -> None:
        body = await self.cmd("cur_freq")
        self.check("cur_freq returns lines", len(body) > 0, expected=">0", actual=len(body))


from swarmtest.agent.diagnose import diagnose_case  # noqa: E402
from swarmtest.agent.llm import LlmClient, LlmConfig  # noqa: E402
from swarmtest.agent.runner import AgentRunner, make_agent_runner  # noqa: E402
from swarmtest.agent.store import AgentStore, new_agent_run_id  # noqa: E402


# ---- knowledge base -------------------------------------------------------

def test_knowledge_init_load_and_resolve(tmp_path: Path) -> None:
    root = init_knowledge_dir(tmp_path / "kb", project="chipX")
    kb = KnowledgeBase.load(root)
    assert kb.summary()["project"] == "chipX"
    assert kb.resolve_address("PPU_CPU_ATS_BASE[0]+0x3300") == 0x07C03300
    assert kb.resolve_address("PPU_CPU_ATS_BASE[2]") == 0x07C20000
    hits = kb.search("DPM")
    assert any(h["kind"] == "register" for h in hits)
    assert any(h["kind"] == "address" for h in kb.search("PMC"))


def test_knowledge_yaml_aliases_and_search(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    root.mkdir()
    (root / "project.yaml").write_text("name: demo\n", encoding="utf-8")
    (root / "address_map.yaml").write_text(
        "addresses:\n  - name: PPU_BASE\n    base: 0x1000\n    stride: 0x100\n    aliases: [ppu]\n",
        encoding="utf-8",
    )
    (root / "registers.yaml").write_text(
        "registers:\n  - name: CTRL\n    base: ppu\n    offset: 0x10\n    description: control reg\n"
        "    fields:\n      - name: en\n        bits: '0'\n        description: enable bit\n",
        encoding="utf-8",
    )
    (root / "testpoints.yaml").write_text(
        "testpoints:\n  - id: TP1\n    title: check control reg\n", encoding="utf-8",
    )
    (root / "docs").mkdir()
    (root / "docs" / "ctrl.md").write_text("CTRL 寄存器用于使能模块。", encoding="utf-8")
    kb = KnowledgeBase.load(root)
    assert kb.resolve_address("ppu[1]") == 0x1100
    assert kb.resolve_address("PPU_BASE[1]+0x10") == 0x1110
    reg = kb.find_register("CTRL")[0]
    assert kb.register_address(reg, index=2) == 0x1210
    assert kb.search("使能")[0]["kind"] == "doc"
    assert kb.search("TP1")[0]["kind"] == "testpoint"


# ---- diagnosis ------------------------------------------------------------

class _FailingCase(TestCase):
    name = "BROKEN_001"
    title = "intentionally failing"
    timeout = 10

    async def run(self) -> None:
        self.ctx.logger.info(">>> temp dumpall core")
        self.ctx.checks.record("temp lines", False, expected=192, actual=0,
                               detail="command returned nothing")


def _failure_result() -> CaseResult:
    return CaseResult(
        case_id="120000", name="BROKEN_001", title="intentionally failing",
        status="failed", duration_s=0.1,
        checks={"total": 1, "passed": 0, "failed": 1, "checks": [
            {"name": "temp lines", "step": "", "passed": False,
             "expected": 192, "actual": 0, "detail": "command returned nothing"}
        ]},
        steps=[">>> temp dumpall core"],
    )


def test_parse_final_repairs_truncated_llm_json() -> None:
    from swarmtest.agent.diagnose import _parse_final
    trunc = ('{"root_cause":"固件缺陷","summary":"old","hypotheses":'
             '[{"cause":"a","evidence":"line1\nline2","sugg')
    d = _parse_final(trunc)
    assert d.get("root_cause") == "固件缺陷"
    assert d.get("summary") == "old"
    assert [h["cause"] for h in d.get("hypotheses", [])] == ["a"]


@pytest.mark.asyncio
async def test_rule_based_diagnosis_without_llm(tmp_path: Path) -> None:
    root = init_knowledge_dir(tmp_path / "kb")
    kb = KnowledgeBase.load(root)
    log = StepLogger(tmp_path / "d.log")
    ctx = TestContext(config=PlatformConfig(), case_name="BROKEN_001",
                      run_dir=tmp_path, logger=log, checks=CheckRecorder())
    events: list[tuple[str, str]] = []
    diag = await diagnose_case(
        _failure_result(), ctx, kb, {"BROKEN_001": _FailingCase}, None,
        emit=lambda k, t, d="": events.append((k, t)),
    )
    log.close()
    assert diag.case_name == "BROKEN_001"
    assert diag.root_cause
    assert diag.hypotheses
    assert any(h.cause for h in diag.hypotheses)
    assert not diag.llm_used
    assert any(k == "diagnosis" for k, _ in events)


# ---- LLM tool loop with a fake OpenAI endpoint ----------------------------

class _FakeLlmHandler(BaseHTTPRequestHandler):
    calls: list[dict] = []

    def log_message(self, *args) -> None:
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).calls.append(body)
        has_tool_result = any(m.get("role") == "tool" for m in body.get("messages", []))
        if not has_tool_result:
            message = {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "search_knowledge",
                        "arguments": json.dumps({"query": "PPU"}),
                    },
                }],
            }
        else:
            message = {
                "role": "assistant",
                "content": json.dumps({
                    "root_cause": "寄存器偏移与预期不符",
                    "summary": "探针与知识库共同指向偏移配置",
                    "hypotheses": [{
                        "cause": "寄存器偏移配置错误",
                        "evidence": "知识库寄存器偏移与回读不一致",
                        "suggestion": "核对 PPU_CPU_ATS_BASE 与偏移",
                        "confidence": "high",
                    }],
                    "analysis": "LLM 结论",
                }, ensure_ascii=False),
            }
        data = json.dumps({"choices": [{"message": message}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.mark.asyncio
async def test_llm_tool_loop_diagnosis(tmp_path: Path) -> None:
    _FakeLlmHandler.calls = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeLlmHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        client = LlmClient(LlmConfig(base_url=f"http://127.0.0.1:{port}/v1", model="fake-model",
                                     tool_loop=True))
        root = init_knowledge_dir(tmp_path / "kb")
        kb = KnowledgeBase.load(root)
        log = StepLogger(tmp_path / "d.log")
        ctx = TestContext(config=PlatformConfig(), case_name="BROKEN_001",
                          run_dir=tmp_path, logger=log, checks=CheckRecorder())
        events: list[str] = []
        diag = await diagnose_case(
            _failure_result(), ctx, kb, {"BROKEN_001": _FailingCase}, client,
            emit=lambda k, t, d="": events.append(k),
        )
        log.close()
        assert diag.llm_used
        assert diag.root_cause == "寄存器偏移与预期不符"
        assert diag.hypotheses[0].confidence == "high"
        assert any(k == "tool_call" for k in events)
        assert len(_FakeLlmHandler.calls) == 2
    finally:
        server.shutdown()
        server.server_close()


# ---- agent runner against simulator ---------------------------------------

@pytest.mark.asyncio
async def test_agent_runner_pass_and_failure_analysis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _local_config()
    cfg.sim["port"] = 0
    kb_root = init_knowledge_dir(tmp_path / "kb")
    store = AgentStore(tmp_path / "agent.db")
    run_id = new_agent_run_id()
    runner = make_agent_runner(cfg, store=store, run_id=run_id, knowledge_dir=kb_root)
    sim = await prepare_sim(cfg, force_sim=True)
    try:
        result = await runner.run([StatusCase])
    finally:
        await sim.stop()
    assert result["verdict"] == "pass"
    assert store.get_run(run_id)["verdict"] == "pass"
    events = store.get_events(run_id)
    assert any(e["kind"] == "run_start" for e in events)
    assert any(e["kind"] == "case_pass" for e in events)
    assert any(e["kind"] == "run_finish" for e in events)

    # failure path: inject a failing case
    store2 = AgentStore(tmp_path / "agent2.db")
    run_id2 = new_agent_run_id()
    runner2 = make_agent_runner(cfg, store=store2, run_id=run_id2, knowledge_dir=kb_root)
    sim2 = await prepare_sim(cfg, force_sim=True)
    try:
        result2 = await runner2.run([_FailingCase])
    finally:
        await sim2.stop()
        store.close()
    assert result2["verdict"] == "fail"
    case = store2.get_cases(run_id2)[0]
    assert case["status"] == "failed"
    assert case["diagnosis"]["root_cause"]
    assert result2["final_analysis"]
    store2.close()


# ---- web API --------------------------------------------------------------

@pytest.fixture()
def web_server(tmp_path: Path):
    cfg = _local_config()
    cfg.sim["port"] = 0
    kb_root = init_knowledge_dir(tmp_path / "kb")
    from swarmtest.framework.project import CaseRegistry
    reg = CaseRegistry(cases=[StatusCase], by_name={StatusCase.name: StatusCase})
    service = AgentService(cfg, data_dir=tmp_path / "var", knowledge_dir=kb_root, registry=reg)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{port}", service
    httpd.shutdown()
    httpd.server_close()
    service.store.close()


def test_serve_web_reports_port_in_use_clearly(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    import socket
    from swarmtest.framework.config import PlatformConfig, TargetConfig
    from swarmtest.web.server import serve_web

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    cfg = PlatformConfig(sim={"autostart": False}, targets={"ipu": TargetConfig(
        name="ipu", conn={"host": "127.0.0.1", "port": 1}, idle_resp="prompt")})
    try:
        with pytest.raises(SystemExit) as exc:
            serve_web(cfg, host="127.0.0.1", port=port, data_dir=tmp_path / "web")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert f"端口 {port} 已被占用" in err
        assert "--port" in err
    finally:
        sock.close()


def test_web_api_cases_knowledge_and_run(web_server) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False
    assert s.get(f"{base}/api/health", timeout=5).json()["ok"] is True
    cases = s.get(f"{base}/api/cases", timeout=5).json()
    assert isinstance(cases, list)
    # hierarchical grouping metadata is exposed for the sidebar case tree
    assert all("category" in c for c in cases)
    kb = s.get(f"{base}/api/knowledge/summary", timeout=5).json()["knowledge"]
    assert kb["project"]
    hits = s.get(f"{base}/api/knowledge/search", params={"q": "PPU"}, timeout=5).json()["hits"]
    assert isinstance(hits, list)

    resp = s.post(f"{base}/api/agent/run",
                  json={"cases": ["LOCAL_STATUS"], "sim": True}, timeout=5)
    assert resp.status_code == 202
    run_id = resp.json()["run_id"]
    deadline = time.time() + 30
    run = None
    while time.time() < deadline:
        run = s.get(f"{base}/api/agent/runs/{run_id}", timeout=5).json()["run"]
        if run.get("finished_at"):
            break
        time.sleep(0.3)
    assert run and run["finished_at"], "agent run did not finish in time"
    assert run["verdict"] == "pass"
    assert run["meta"]["permission_profile"]["id"] == "operator"
    data = s.get(f"{base}/api/agent/runs/{run_id}", timeout=5).json()
    # local workspace project may define different cases; verify structure
    assert data["cases"]
    assert any(e["kind"] == "run_finish" for e in data["events"])

    runs = s.get(f"{base}/api/agent/runs", timeout=5).json()["runs"]
    assert any(r["run_id"] == run_id for r in runs)
    html = s.get(f"{base}/", timeout=5).text
    assert "SwarmTest 工作台" in html


def test_case_logs_endpoint_and_detail(web_server, tmp_path: Path) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False
    resp = s.post(f"{base}/api/agent/run",
                  json={"cases": ["LOCAL_STATUS"], "sim": True}, timeout=5)
    assert resp.status_code == 202
    run_id = resp.json()["run_id"]
    deadline = time.time() + 30
    data = None
    while time.time() < deadline:
        data = s.get(f"{base}/api/agent/runs/{run_id}", timeout=5).json()
        if data["run"].get("finished_at"):
            break
        time.sleep(0.3)
    assert data and data["cases"], "run did not produce a case result"
    case = data["cases"][0]
    assert isinstance(case.get("logs"), list) and case["logs"], "case logs missing from detail API"
    assert any(ev.get("message") for ev in case["logs"])

    log_resp = s.get(f"{base}/api/agent/runs/{run_id}/cases/{case['case_name']}/logs", timeout=5)
    assert log_resp.status_code == 200
    assert "cur_freq" in log_resp.text or "PASSED" in log_resp.text or ">>>" in log_resp.text
    missing = s.get(f"{base}/api/agent/runs/{run_id}/cases/NOPE/logs", timeout=5)
    assert missing.status_code == 404


def test_knowledge_file_crud_and_chat(web_server) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False
    files = s.get(f"{base}/api/knowledge/files", timeout=5).json()["files"]
    assert any(f["path"] == "project.yaml" for f in files)

    # create/read/save/delete
    w = s.post(f"{base}/api/knowledge/file",
               json={"path": "docs/chat_test.md", "content": "# hello"}, timeout=5)
    assert w.status_code == 200
    r = s.get(f"{base}/api/knowledge/file", params={"path": "docs/chat_test.md"}, timeout=5)
    assert r.json()["content"] == "# hello"
    dl = s.get(f"{base}/api/knowledge/download", params={"path": "docs/chat_test.md"}, timeout=5)
    assert dl.status_code == 200 and dl.content == b"# hello"
    assert s.get(f"{base}/api/knowledge/file", params={"path": "../evil"}, timeout=5).status_code in (400, 404)
    d = s.post(f"{base}/api/knowledge/delete", json={"path": "docs/chat_test.md"}, timeout=5)
    assert d.json()["deleted"] is True

    # upload multipart
    up = s.post(f"{base}/api/knowledge/upload",
                data={"path": "docs/uploaded.yaml"},
                files={"file": ("uploaded.yaml", b"key: value\n")}, timeout=5)
    assert up.status_code == 200
    got = s.get(f"{base}/api/knowledge/file", params={"path": "docs/uploaded.yaml"}, timeout=5)
    assert "key: value" in got.json()["content"]

    # chat: help, knowledge, status, run
    help_res = s.post(f"{base}/api/chat", json={"message": "帮助"}, timeout=5).json()
    assert help_res["intent"] == "help" and "运行" in help_res["reply"]["content"]
    kb_res = s.post(f"{base}/api/chat", json={"message": "查知识库 PMC"}, timeout=5).json()
    assert kb_res["intent"] == "knowledge"
    st_res = s.post(f"{base}/api/chat", json={"message": "上次运行状态"}, timeout=5).json()
    assert st_res["intent"] == "status"
    run_res = s.post(f"{base}/api/chat", json={"message": "运行 LOCAL_STATUS"}, timeout=5).json()
    assert run_res["intent"] == "run" and run_res.get("run_id")
    deadline = time.time() + 30
    while time.time() < deadline:
        data = s.get(f"{base}/api/agent/runs/{run_res['run_id']}", timeout=5).json()
        if data["run"].get("finished_at"):
            break
        time.sleep(0.2)
    assert data["run"]["verdict"] == "pass"
    assert data["run"]["meta"]["permission_profile"]["id"] == "chat"
    hist = s.get(f"{base}/api/chat", timeout=5).json()["messages"]
    assert any(m["role"] == "user" for m in hist) and any(m["role"] == "assistant" for m in hist)
    topics = {m["topic"] for m in hist if m.get("topic")}
    assert "LOCAL_STATUS 用例执行" in topics
    assert "知识库检索：PMC" in topics
    assert "运行状态查询" in topics
    assert s.post(f"{base}/api/chat/clear", timeout=5).json()["ok"] is True
    assert s.get(f"{base}/api/chat", timeout=5).json()["messages"] == []


class _FakeChatLlmHandler(BaseHTTPRequestHandler):
    calls: list[dict] = []

    def log_message(self, *args) -> None:
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).calls.append(body)
        has_tool = any(m.get("role") == "tool" for m in body.get("messages", []))
        if not has_tool:
            msg = {
                "role": "assistant", "content": "",
                "tool_calls": [{
                    "id": "call_run", "type": "function",
                    "function": {"name": "run_cases",
                                 "arguments": json.dumps({"cases": ["LOCAL_STATUS"]})},
                }],
            }
        else:
            tool_text = next((m.get("content", "") for m in body["messages"]
                              if m.get("role") == "tool"), "")
            try:
                run_id = json.loads(tool_text).get("run_id", "")
            except Exception:
                run_id = ""
            msg = {"role": "assistant",
                   "content": f"已启动运行 {run_id}，用例 LOCAL_STATUS 正在执行。"}
        data = json.dumps({"choices": [{"message": msg}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_ai_chat_tool_loop_and_llm_settings(web_server) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False
    # default: not configured
    st = s.get(f"{base}/api/settings/llm", timeout=5).json()["llm"]
    assert st["configured"] is False

    _FakeChatLlmHandler.calls = []
    llm_srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeChatLlmHandler)
    port = llm_srv.server_address[1]
    t = threading.Thread(target=llm_srv.serve_forever, daemon=True)
    t.start()
    try:
        saved = s.post(f"{base}/api/settings/llm", json={
            "base_url": f"http://127.0.0.1:{port}/v1",
            "model": "fake-chat-model", "enabled": True,
        }, timeout=5).json()
        assert saved["llm"]["configured"] is True
        assert saved["llm"]["model"] == "fake-chat-model"

        res = s.post(f"{base}/api/chat", json={"message": "帮我跑一下 LOCAL_STATUS"}, timeout=30).json()
        assert res.get("ai_used") is True
        assert res.get("run_id")
        assert any(tc["tool"] == "run_cases" for tc in res.get("tool_calls", []))
        assert "已启动运行" in res["reply"]["content"]
        assert res["topic"] == "LOCAL_STATUS 用例执行"
        assert res["reply"]["topic"] == res["topic"]
        assert len(_FakeChatLlmHandler.calls) == 2

        run_id = res["run_id"]
        deadline = time.time() + 30
        run = None
        while time.time() < deadline:
            run = s.get(f"{base}/api/agent/runs/{run_id}", timeout=5).json()["run"]
            if run.get("finished_at"):
                break
            time.sleep(0.2)
        assert run and run["verdict"] == "pass"
        assert run["meta"]["permission_profile"]["id"] == "chat"
        assert "knowledge_write" not in run["meta"]["permission_profile"]["permissions"]
    finally:
        llm_srv.shutdown()
        llm_srv.server_close()


class _FakeStreamLlmHandler(BaseHTTPRequestHandler):
    calls: list[dict] = []
    mode: str = "final"

    def log_message(self, *args) -> None:
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).calls.append(body)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def send(delta, finish=None):
            obj = {"choices": [{"delta": delta, "finish_reason": finish}]}
            self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self.wfile.flush()

        if body.get("stream"):
            has_tool = any(m.get("role") == "tool" for m in body.get("messages", []))
            send({"role": "assistant"})
            if not has_tool and type(self).mode == "tool":
                send({"reasoning": "先运行用例"})
                tc = {"index": 0, "id": "call_s1", "type": "function",
                      "function": {"name": "run_cases",
                                   "arguments": json.dumps({"cases": ["LOCAL_STATUS"]})}}
                send({"tool_calls": [tc]})
                send({}, "tool_calls")
            else:
                send({"reasoning": "思考中内容"})
                send({"content": "流式回答"})
                send({}, "stop")
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        else:
            data = json.dumps({"choices": [{"message": {
                "role": "assistant", "content": "非流式回答"}}]}).encode("utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)


def test_chat_stream_endpoint_emits_thinking_and_answer(web_server) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False
    _FakeStreamLlmHandler.calls = []
    _FakeStreamLlmHandler.mode = "final"
    llm_srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeStreamLlmHandler)
    port = llm_srv.server_address[1]
    threading.Thread(target=llm_srv.serve_forever, daemon=True).start()
    try:
        s.post(f"{base}/api/settings/llm", json={
            "base_url": f"http://127.0.0.1:{port}/v1",
            "model": "fake-stream", "enabled": True}, timeout=5)
        resp = s.post(f"{base}/api/chat/stream", json={"message": "你好"}, timeout=20)
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("Content-Type", "")
        events = []
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
        kinds = [e["type"] for e in events]
        assert "thinking" in kinds and "answer" in kinds and kinds[-1] == "done"
        thinking = "".join(e.get("text", "") for e in events if e["type"] == "thinking")
        assert thinking == "思考中内容"
        result = events[-1]["result"]
        assert result["reply"]["content"] == "流式回答"
    finally:
        llm_srv.shutdown()
        llm_srv.server_close()


def test_llm_settings_scoped_per_client_and_no_secret_leak(web_server) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False
    # two browser tabs = two client ids
    a = {"X-Client-Id": "tab-a"}
    b = {"X-Client-Id": "tab-b"}
    s.post(f"{base}/api/settings/llm", headers=a, timeout=5, json={
        "base_url": "http://127.0.0.1:1/v1", "model": "model-a",
        "api_key": "sk-secret-A", "enabled": True,
    })
    s.post(f"{base}/api/settings/llm", headers=b, timeout=5, json={
        "base_url": "http://127.0.0.1:1/v1", "model": "model-b",
        "api_key": "sk-secret-B", "enabled": True,
    })
    sa = s.get(f"{base}/api/settings/llm", headers=a, timeout=5).json()["llm"]
    sb = s.get(f"{base}/api/settings/llm", headers=b, timeout=5).json()["llm"]
    assert sa["model"] == "model-a" and sa["scope"] == "client"
    assert sb["model"] == "model-b" and sb["scope"] == "client"
    # api key must never be echoed back
    raw_a = s.get(f"{base}/api/settings/llm", headers=a, timeout=5).text
    assert "sk-secret-A" not in raw_a and "api_key" not in raw_a.replace("has_api_key", "")
    # other tab without settings falls back to shared/project default
    other = s.get(f"{base}/api/settings/llm", headers={"X-Client-Id": "tab-c"}, timeout=5).json()["llm"]
    assert other["scope"] != "client"
    # effective config resolves per client
    assert service.effective_llm_config("tab-a")["api_key"] == "sk-secret-A"
    assert service.effective_llm_config("tab-b")["api_key"] == "sk-secret-B"
    assert service.effective_llm_config("tab-a")["model"] == "model-a"
    # runs record no api key in their stored meta/payloads
    meta_raw = json.dumps(service.store.get_setting("llm:tab-a"), ensure_ascii=False)
    assert "sk-secret-A" in meta_raw  # stored server-side only


def test_chat_conversations_history_and_new_command(web_server) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False
    # default conversation exists
    convs = s.get(f"{base}/api/chat/conversations", timeout=5).json()
    first_id = convs["current_id"]
    assert any(c["id"] == first_id for c in convs["conversations"])

    r1 = s.post(f"{base}/api/chat", json={"message": "查知识库 PMC", "use_ai": False}, timeout=5).json()
    assert r1["conversation_id"] == first_id

    # /new starts a fresh conversation automatically named by its first exchange
    r2 = s.post(f"{base}/api/chat", json={"message": "/new", "use_ai": False}, timeout=5).json()
    assert r2["intent"] == "new_conversation"
    new_id = r2["conversation_id"]
    assert new_id != first_id
    r3 = s.post(f"{base}/api/chat",
                json={"message": "上次运行状态", "use_ai": False, "conversation_id": new_id},
                timeout=5).json()
    assert r3["conversation_id"] == new_id

    convs = s.get(f"{base}/api/chat/conversations", timeout=5).json()["conversations"]
    by_id = {c["id"]: c for c in convs}
    assert by_id[first_id]["title"] == "知识库检索：PMC"
    assert by_id[first_id]["message_count"] == 2
    assert by_id[new_id]["title"] == "运行状态查询"
    assert by_id[new_id]["message_count"] == 4

    # histories are isolated per conversation
    h1 = s.get(f"{base}/api/chat", params={"conversation_id": first_id}, timeout=5).json()["messages"]
    h2 = s.get(f"{base}/api/chat", params={"conversation_id": new_id}, timeout=5).json()["messages"]
    assert all(m["conversation_id"] == first_id for m in h1)
    assert any("运行状态查询" in (m.get("topic") or "") for m in h2)

    # explicit create + delete
    created = s.post(f"{base}/api/chat/conversations", json={}, timeout=5).json()["conversation"]
    deleted = s.post(f"{base}/api/chat/conversations/delete", json={"id": created["id"]}, timeout=5)
    assert deleted.json()["deleted"] is True


def test_environment_store_and_api(web_server, tmp_path: Path) -> None:
    base, service = web_server
    # point the service at an isolated project environment store
    from swarmtest.framework.environment import EnvironmentStore
    project_root = tmp_path / "proj"
    project_root.mkdir()
    service.environment_store = EnvironmentStore(project_root, "demo")
    s = requests.Session()
    s.trust_env = False

    # empty initially
    r = s.get(f"{base}/api/environments", timeout=5).json()
    assert r["environments"] == [] and r["active_id"] is None

    # create first -> auto active
    created = s.post(f"{base}/api/environments", json={
        "name": "SIM 环境", "tags": "smoke, local",
        "dut": {"dut_id": "DUT-SIM-1", "board_id": "BB-1", "serial_no": "SN-1",
                "hardware_rev": "revA"},
        "targets": {"ipu": {"conn": {"host": "127.0.0.1", "port": 2323},
                            "idle_resp": "Huawei LiteOS #", "read_timeout": 0.3}},
        "sim": {"autostart": True, "port": 0},
        "run_policy": {"timeout_s": 30, "retries": 1, "auto_diagnose": True},
        "llm": {"base_url": "http://x/v1", "model": "m", "api_key": "secret"},
    }, timeout=5).json()["environment"]
    assert created["id"]
    assert created["default"] is True
    assert created["dut"]["serial_no"] == "SN-1"

    # secrets are never echoed
    assert "api_key" not in created["llm"]
    assert created["llm"]["has_api_key"] is True
    listed = s.get(f"{base}/api/environments", timeout=5).json()
    assert listed["active_id"] == created["id"]
    assert listed["environments"][0]["effective"]["dut_id"] == "DUT-SIM-1"

    # update: blank api_key keeps the stored secret
    updated = s.put(f"{base}/api/environments/{created['id']}",
                    json={"name": "SIM 环境 2", "llm": {"base_url": "http://x/v1",
                                                      "model": "m2", "api_key": ""}},
                    timeout=5).json()["environment"]
    assert updated["name"] == "SIM 环境 2"
    assert updated["llm"]["model"] == "m2"
    assert updated["llm"]["has_api_key"] is True

    # duplicate + activate + delete
    dup = s.post(f"{base}/api/environments/{created['id']}/duplicate", timeout=5).json()["environment"]
    assert dup["id"] != created["id"]
    act = s.post(f"{base}/api/environments/{dup['id']}/activate", timeout=5).json()
    assert act["ok"] is True and act["environment"]["default"] is True
    deleted = s.post(f"{base}/api/environments/{dup['id']}/delete", timeout=5).json()
    assert deleted["deleted"] is True and deleted["active_id"] == created["id"]

    # connectivity check on simulator environment
    check = s.post(f"{base}/api/environments/{created['id']}/check", timeout=10).json()
    assert check["ok"] is True and check["mode"] == "simulator"

    # running with environment_id records a snapshot in run meta
    run = s.post(f"{base}/api/agent/run",
                 json={"cases": ["LOCAL_STATUS"], "environment_id": created["id"]}, timeout=5).json()
    deadline = time.time() + 30
    data = None
    while time.time() < deadline:
        data = s.get(f"{base}/api/agent/runs/{run['run_id']}", timeout=5).json()
        if data["run"].get("finished_at"):
            break
        time.sleep(0.2)
    assert data["run"]["verdict"] == "pass"
    env_meta = data["run"]["meta"]["environment"]
    assert env_meta["id"] == created["id"] and env_meta["dut"]["dut_id"] == "DUT-SIM-1"


def test_knowledge_folder_crud(web_server) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False
    mk = s.post(f"{base}/api/knowledge/folder", json={"path": "docs/sub/part"}, timeout=5)
    assert mk.status_code == 200
    w = s.post(f"{base}/api/knowledge/file",
               json={"path": "docs/sub/part/note.md", "content": "# note"}, timeout=5)
    assert w.status_code == 200
    files = s.get(f"{base}/api/knowledge/files", timeout=5).json()
    assert "docs/sub" in files["folders"] and "docs/sub/part" in files["folders"]
    assert any(f["path"] == "docs/sub/part/note.md" for f in files["files"])
    # non-empty folder cannot be removed
    bad = s.post(f"{base}/api/knowledge/folder/delete", json={"path": "docs/sub/part"}, timeout=5)
    assert bad.status_code == 400
    assert s.post(f"{base}/api/knowledge/delete",
                  json={"path": "docs/sub/part/note.md"}, timeout=5).json()["deleted"] is True
    ok = s.post(f"{base}/api/knowledge/folder/delete", json={"path": "docs/sub/part"}, timeout=5)
    assert ok.json()["deleted"] is True
    # traversal blocked
    evil = s.post(f"{base}/api/knowledge/folder", json={"path": "../evil"}, timeout=5)
    assert evil.status_code == 400


def test_interrupted_runs_marked_on_startup(tmp_path: Path) -> None:
    store_path = tmp_path / "agent.db"
    store = AgentStore(store_path)
    store.create_run("run-stale", meta={"cases": []})
    store.close()
    store2 = AgentStore(store_path)
    count = store2.mark_interrupted_runs()
    run = store2.get_run("run-stale")
    store2.close()
    assert count == 1
    assert run["status"] == "interrupted" and run["finished_at"]


def test_discover_models_with_fake_endpoint(web_server) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False

    class _Models(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            d = json.dumps({"data": [{"id": "m1"}, {"id": "m2"}]}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(d))); self.end_headers(); self.wfile.write(d)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Models)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    try:
        r = s.post(f"{base}/api/settings/llm/discover",
                   json={"base_url": f"http://127.0.0.1:{port}/v1"}, timeout=5).json()
        assert r["models"] == ["m1", "m2"]
    finally:
        srv.shutdown(); srv.server_close()


def test_knowledge_layered_common_and_project(tmp_path: Path) -> None:
    common = tmp_path / "common"
    common.mkdir()
    (common / "address_map.yaml").write_text(
        "addresses:\n  - name: COMMON_REG\n    base: 0x1000\n    description: common address\n"
        "  - name: SHARED_REG\n    base: 0x2000\n    description: from common\n",
        encoding="utf-8")
    (common / "registers.yaml").write_text(
        "registers:\n  - name: SHARED_REG\n    base: COMMON_REG\n    offset: '0x10'\n"
        "    description: common definition\n  - name: COMMON_ONLY\n    base: COMMON_REG\n"
        "    offset: '0x20'\n    description: common only reg\n",
        encoding="utf-8")
    (common / "project.yaml").write_text("name: common-base\n", encoding="utf-8")
    (common / "docs").mkdir()
    (common / "docs" / "general.md").write_text("通用调试规范说明。", encoding="utf-8")

    project = tmp_path / "proj"
    project.mkdir()
    (project / "project.yaml").write_text("name: proj-x\n", encoding="utf-8")
    (project / "address_map.yaml").write_text(
        "addresses:\n  - name: SHARED_REG\n    base: 0x3000\n    description: project override\n",
        encoding="utf-8")
    (project / "registers.yaml").write_text(
        "registers:\n  - name: SHARED_REG\n    base: SHARED_REG\n    offset: '0x14'\n"
        "    description: project definition\n",
        encoding="utf-8")
    (project / "docs").mkdir()
    (project / "docs" / "general.md").write_text("项目覆盖后的通用文档说明。", encoding="utf-8")
    (project / "docs" / "module.md").write_text("项目专属模块文档。", encoding="utf-8")

    kb = KnowledgeBase.load_layered(project, common)
    summary = kb.summary()
    assert summary["project"] == "proj-x"
    # project entry overrides same-named common entry, common-only entries remain
    addr = kb.find_address("SHARED_REG")
    assert addr and addr.base == 0x3000 and addr.description == "project override"
    assert kb.find_address("COMMON_REG") is not None
    regs = {r.name: r for r in kb.registers}
    assert regs["SHARED_REG"].offset == 0x14 and regs["SHARED_REG"].description == "project definition"
    assert "COMMON_ONLY" in regs
    # docs: common doc is prefixed and overridden by same-name project doc
    docs = kb.docs
    assert "common/general" not in docs
    assert docs["general"].startswith("项目覆盖")
    assert "module" in docs
    assert summary["project_docs"] == ["general", "module"]
    # search merges both layers; common docs without a project override stay searchable
    assert kb.search("项目覆盖") and kb.search("项目覆盖")[0]["kind"] == "doc"
    assert any(h.get("name") == "COMMON_ONLY" for h in kb.search("COMMON_ONLY"))


def test_environment_endpoints_ssh_and_telnet(tmp_path: Path) -> None:
    from swarmtest.framework.environment import EnvironmentStore
    st = EnvironmentStore(tmp_path, "demo")
    env = st.create({
        "name": "ASIC A",
        "endpoints": [
            {"id": "ipu0", "role": "ipu", "protocol": "telnet", "host": "10.0.0.1",
             "port": 2002, "prompt": "LiteOS #", "read_timeout": 0.3, "hang_timeout": 30},
            {"id": "cpu0", "role": "cpu", "protocol": "ssh", "host": "10.0.0.1",
             "port": 22, "prompt": "# ", "auth": {"username": "root", "password": "pw"}},
            {"id": "bmc0", "role": "bmc", "protocol": "ssh", "host": "10.0.0.2",
             "port": 22, "prompt": "~ # ", "auth": {"username": "admin", "password": "pw2"}},
        ],
        "role_bindings": {"ipu": "ipu0", "cpu": "cpu0", "bmc": "bmc0"},
    })
    d = env.to_dict(redact=True)
    assert "password" not in d["endpoints"][1]["auth"]
    assert d["endpoints"][1]["auth"]["has_password"] is True
    assert "password" in env.to_dict(redact=False)["endpoints"][1]["auth"]

    cfg = st.overlay_config(_local_config(), env)
    assert set(cfg.targets) == {"ipu", "cpu", "bmc"}
    assert cfg.targets["ipu"].protocol == "telnet"
    assert cfg.targets["cpu"].protocol == "ssh"
    assert cfg.targets["cpu"].auth["username"] == "root"
    assert cfg.targets["cpu"].auth["password"] == "pw"
    assert cfg.targets["bmc"].conn["host"] == "10.0.0.2"
    assert cfg.targets["cpu"].idle_resp == "# "

    # blank password on update keeps the stored password
    updated = st.update(env.id, {"endpoints": [
        {"id": "cpu0", "role": "cpu", "protocol": "ssh", "host": "10.0.0.1",
         "port": 2222, "prompt": "# ", "auth": {"username": "root", "password": ""}},
    ]})
    assert updated.endpoints[0]["port"] == 2222
    assert updated.endpoints[0]["auth"]["password"] == "pw"

    # legacy targets migrate into an endpoint binding
    legacy = st.create({
        "name": "Legacy",
        "targets": {"ipu": {"conn": {"host": "1.2.3.4", "port": 2323},
                             "idle_resp": "Huawei LiteOS #", "read_timeout": 0.3}},
    })
    assert len(legacy.endpoints) == 1
    assert legacy.endpoints[0]["host"] == "1.2.3.4"
    assert legacy.role_bindings.get("ipu") == legacy.endpoints[0]["id"]
    cfg2 = st.overlay_config(_local_config(), legacy)
    assert cfg2.targets["ipu"].conn["host"] == "1.2.3.4"


@pytest.mark.asyncio
async def test_ssh_target_runs_command_with_asyncssh_server(tmp_path: Path) -> None:
    """SshTargetMachine talks to an asyncssh shell server with prompt framing."""
    import asyncssh
    from swarmtest.framework.target_machine import create_target
    from swarmtest.framework.config import TargetConfig

    async def shell(process):
        process.stdout.write("mock # ")
        async for line in process.stdin:
            cmd = line.strip()
            if cmd == "cur_freq":
                process.stdout.write("core 0 freq is 1600\r\nmock # ")
            elif cmd:
                process.stdout.write(f"echo {cmd}\r\nmock # ")
            else:
                process.stdout.write("mock # ")
        process.exit(0)

    class _Server(asyncssh.SSHServer):
        def begin_auth(self, username: str) -> bool:
            return True

        def password_auth_supported(self) -> bool:
            return True

        def validate_password(self, username: str, password: str) -> bool:
            return username == "root" and password == "pw"

    host_key = asyncssh.generate_private_key("ssh-ed25519")
    ssh_srv = await asyncssh.create_server(
        _Server, "127.0.0.1", 0, server_host_keys=[host_key],
        process_factory=shell,
    )
    port = ssh_srv.sockets[0].getsockname()[1]
    try:
        cfg = TargetConfig(
            name="cpu", conn={"host": "127.0.0.1", "port": port, "connect_minwait": 0.1},
            idle_resp="mock #", protocol="ssh",
            auth={"username": "root", "password": "pw"},
            read_timeout=0.3, hang_timeout=10, post_send_delay=0.01,
            send_chunk_size=64, log_prefix=str(tmp_path / "logs"),
        )
        tm = await create_target(cfg)
        try:
            assert await tm.is_ready(timeout=5)
            out = await tm.run_command("cur_freq", timeout=5)
            assert any("core 0 freq is 1600" in line for line in out)
        finally:
            await tm.disconnect()
    finally:
        ssh_srv.close()
        await ssh_srv.wait_closed()


def test_case_detail_endpoint_exposes_metadata_and_runs(web_server, tmp_path: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    base, service = web_server
    from swarmtest.framework.project import Project
    proj_root = tmp_path / "proj_detail"
    (proj_root / "forms").mkdir(parents=True)
    (proj_root / "forms" / "case_form.json").write_text(json.dumps([
        {"id": "LOCAL_STATUS", "name": "构造用例", "path": ["能效", "原型验证", "DPM"],
         "desc": "表单描述", "pre": "上电", "steps": "1、执行 cur_freq\n2、检查输出",
         "expect": "【check1】输出非空", "level": "P1", "tp": "TP1"},
    ]), encoding="utf-8")
    (proj_root / "case_meta.yaml").write_text(
        "cases:\n  LOCAL_STATUS:\n    description: 用例详细描述\n"
        "    b_version: B500\n"
        "    preconditions: 固件已启动\n"
        "    steps:\n      - 执行 cur_freq\n      - 校验返回行数\n"
        "    success_criteria:\n      - cur_freq 返回行数大于 0\n",
        encoding="utf-8")
    project = Project(name="demo", root=proj_root)
    import swarmtest.framework.project as proj_mod
    monkeypatch.setattr(proj_mod, "load_project", lambda *a, **k: project)

    s = requests.Session()
    s.trust_env = False
    detail = s.get(f"{base}/api/cases/LOCAL_STATUS", timeout=5).json()
    assert detail["case"]["description"] == "用例详细描述"
    assert detail["case"]["b_version"] == "B500"
    assert any(c.get("name") == "LOCAL_STATUS" and "b_version" in c
               for c in s.get(f"{base}/api/cases", timeout=5).json())

    # B version can be edited from the web UI and persists in case_meta.yaml
    updated = s.put(f"{base}/api/cases/LOCAL_STATUS", json={"b_version": "B300"}, timeout=5)
    assert updated.status_code == 200
    assert updated.json()["case"]["b_version"] == "B300"
    listed = {c["name"]: c for c in s.get(f"{base}/api/cases", timeout=5).json()}
    assert listed["LOCAL_STATUS"]["b_version"] == "B300"
    meta_text = (proj_root / "case_meta.yaml").read_text(encoding="utf-8")
    assert "B300" in meta_text
    assert "description: 用例详细描述" in meta_text  # existing fields preserved
    # clearing the B version removes the override
    cleared = s.put(f"{base}/api/cases/LOCAL_STATUS", json={"b_version": ""}, timeout=5).json()
    assert cleared["case"]["b_version"] == ""
    assert s.put(f"{base}/api/cases/NOPE_CASE", json={"b_version": "B1"}, timeout=5).status_code == 404

    # batch B version update applies to all listed cases in one request
    batch = s.put(f"{base}/api/cases/batch", timeout=5,
                  json={"cases": ["LOCAL_STATUS"], "b_version": "500"})
    assert batch.status_code == 200
    body = batch.json()
    assert body["updated"] == ["LOCAL_STATUS"]
    assert body["updates"]["b_version"] == "B500"
    assert {c["name"]: c for c in body["cases"]}["LOCAL_STATUS"]["b_version"] == "B500"
    assert "B500" in (proj_root / "case_meta.yaml").read_text(encoding="utf-8")
    bad_batch = s.put(f"{base}/api/cases/batch", timeout=5,
                      json={"cases": ["NOPE_CASE"], "b_version": "B300"})
    assert bad_batch.status_code == 400
    empty_batch = s.put(f"{base}/api/cases/batch", timeout=5, json={"cases": []})
    assert empty_batch.status_code == 400
    # empty b_version clears overrides in batch
    cleared_batch = s.put(f"{base}/api/cases/batch", timeout=5,
                          json={"cases": ["LOCAL_STATUS"], "b_version": ""}).json()
    assert {c["name"]: c for c in cleared_batch["cases"]}["LOCAL_STATUS"]["b_version"] == ""
    assert detail["case"]["preconditions"] == "固件已启动"
    assert detail["case"]["steps_meta"] == ["执行 cur_freq", "校验返回行数"]
    assert detail["case"]["success_criteria"] == ["cur_freq 返回行数大于 0"]
    assert detail["form"]["id"] == "LOCAL_STATUS"
    assert detail["form"]["expect"].startswith("【check1】")
    assert detail["case"]["source"]["file"].endswith(".py")
    assert "LOCAL_STATUS" in detail["case"]["source"]["code"]
    assert "async def run" in detail["case"]["source"]["code"]
    assert s.get(f"{base}/api/cases/NOPE_CASE", timeout=5).status_code == 404

    # run the case, then detail endpoint lists it under recent_runs
    resp = s.post(f"{base}/api/agent/run", json={"cases": ["LOCAL_STATUS"], "sim": True}, timeout=5)
    run_id = resp.json()["run_id"]
    deadline = time.time() + 30
    while time.time() < deadline:
        run = s.get(f"{base}/api/agent/runs/{run_id}", timeout=5).json()["run"]
        if run.get("finished_at"):
            break
        time.sleep(0.2)
    assert run["verdict"] == "pass"
    detail2 = s.get(f"{base}/api/cases/LOCAL_STATUS", timeout=5).json()
    assert detail2["recent_runs"], "recent runs missing after execution"
    listed_after = {c["name"]: c for c in s.get(f"{base}/api/cases", timeout=5).json()}
    # simulator runs must not mark case status as passed/failed
    assert run["meta"].get("sim") is True
    assert listed_after["LOCAL_STATUS"]["last_status"] == ""
    assert listed_after["LOCAL_STATUS"]["last_run_id"] == ""
    latest = detail2["recent_runs"][0]
    assert latest["run_id"] == run_id
    assert latest["status"] == "passed"
    assert latest["checks_passed"] >= 1 and latest["checks_total"] >= 1


def test_project_settings_api_and_legacy_migration(tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    from swarmtest.framework.environment import EnvironmentStore
    import swarmtest.framework.project as proj_mod
    proj_root = tmp_path / "proj_settings"
    proj_root.mkdir()
    (proj_root / "config.json").write_text(json.dumps({
        "firmware": {"defconfig": "orig_defconfig", "repo_dir": "../fw"},
        "run_policy": {"timeout_s": 0, "retries": 0, "auto_diagnose": True, "tags": []},
    }), encoding="utf-8")
    project = proj_mod.Project(name="demo", root=proj_root)
    monkeypatch.setattr(proj_mod, "load_project", lambda *a, **k: project)

    cfg = _local_config()
    kb_root = init_knowledge_dir(tmp_path / "kb")
    from swarmtest.framework.project import CaseRegistry
    reg = CaseRegistry(cases=[StatusCase], by_name={StatusCase.name: StatusCase})
    service = AgentService(cfg, data_dir=tmp_path / "var", knowledge_dir=kb_root, registry=reg)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    s = requests.Session()
    s.trust_env = False
    try:
        st = s.get(f"{base}/api/project/settings", timeout=5).json()
        assert st["project"] == "demo"
        assert st["firmware"]["defconfig"] == "orig_defconfig"
        assert st["run_policy"]["retries"] == 0

        saved = s.put(f"{base}/api/project/settings", timeout=5, json={
            "firmware": {"defconfig": "new_defconfig", "skip_build": True},
            "run_policy": {"timeout_s": 45, "retries": 2, "auto_diagnose": False,
                           "tags": ["smoke", "dpm"]},
        }).json()
        assert saved["firmware"]["defconfig"] == "new_defconfig"
        assert saved["firmware"]["repo_dir"] == "../fw"  # untouched field preserved
        saved_policy = saved["run_policy"]
        assert saved_policy["timeout_s"] == 45 and saved_policy["retries"] == 2
        assert saved_policy["auto_diagnose"] is False
        assert saved_policy["allow_diagnose_edits"] is False
        assert saved_policy["tags"] == ["smoke", "dpm"]
        assert saved_policy["firmware_edit_allow"] == []
        assert saved_policy["high_risk_edits"] is False
        # persisted in project config.json and live service config
        on_disk = json.loads((proj_root / "config.json").read_text(encoding="utf-8"))
        assert on_disk["firmware"]["defconfig"] == "new_defconfig"
        assert on_disk["run_policy"]["retries"] == 2
        assert service.config.run_policy["timeout_s"] == 45

        # POST /api/agent/run binds the prefix to this run (single underscores in the id)
        started = s.post(f"{base}/api/agent/run", timeout=5,
                         json={"cases": ["LOCAL_STATUS"], "prefix": "nightly"}).json()
        assert started["run_id"].startswith("nightly_")
        assert "__" not in started["run_id"]
        for _ in range(50):
            r = s.get(f"{base}/api/agent/runs/{started['run_id']}", timeout=5).json()["run"]
            if r.get("finished_at"):
                break
            time.sleep(0.1)

        # environments no longer own firmware/run_policy
        store = EnvironmentStore(proj_root, "demo")
        env = store.create({
            "name": "E1",
            "endpoints": [{"id": "ipu", "role": "ipu", "host": "127.0.0.1", "port": 2323,
                           "prompt": "Huawei LiteOS #"}],
        })
        d = env.to_dict()
        assert "firmware" not in d and "run_policy" not in d
        # legacy environment files with firmware/run_policy migrate into config.json
        legacy = {"id": "old", "name": "old", "project": "demo",
                  "endpoints": [{"id": "ipu", "role": "ipu", "host": "1.2.3.4", "port": 2323}],
                  "firmware": {"artifact_name": "legacy.bin"},
                  "run_policy": {"timeout_s": 7, "retries": 3, "auto_diagnose": True, "tags": ["x"]}}
        (proj_root / "environments" / "old.json").write_text(json.dumps(legacy), encoding="utf-8")
        store.migrate_legacy_fields()
        raw = json.loads((proj_root / "environments" / "old.json").read_text(encoding="utf-8"))
        assert "firmware" not in raw and "run_policy" not in raw
        migrated = json.loads((proj_root / "config.json").read_text(encoding="utf-8"))
        assert migrated["firmware"]["artifact_name"] == "legacy.bin"
        assert migrated["firmware"]["defconfig"] == "new_defconfig"
    finally:
        httpd.shutdown()
        httpd.server_close()
        service.store.close()


@pytest.mark.asyncio
async def test_engine_applies_project_run_policy(tmp_path: Path) -> None:
    from swarmtest.framework.engine import TestEngine

    class SlowCase(TestCase):
        name = "SLOW_POLICY"
        title = "slow"
        timeout = 30

        async def run(self) -> None:
            await asyncio.sleep(2)
            self.ctx.checks.record("never reached", True)

    cfg = _local_config()
    cfg.run_policy = {"timeout_s": 0.2, "retries": 0, "auto_diagnose": True, "tags": []}
    engine = TestEngine(cfg, tmp_path / "runs")
    try:
        res = await engine.run_case(SlowCase)
        assert res.status == "timeout"
        assert "0.2s" in (res.error or "")
    finally:
        engine.close()

    class FlakyCase(TestCase):
        name = "FLAKY_POLICY"
        title = "flaky"
        timeout = 5

        async def run(self) -> None:
            self.ctx.checks.record("fail", False, expected=1, actual=0)

    cfg2 = _local_config()
    cfg2.run_policy = {"timeout_s": 0, "retries": 2, "auto_diagnose": True, "tags": []}
    engine2 = TestEngine(cfg2, tmp_path / "runs2")
    try:
        res2 = await engine2.run_case(FlakyCase)
        assert res2.attempts == 3 and res2.status == "failed"
    finally:
        engine2.close()


# ---- permission boundaries -------------------------------------------------

def test_permission_profiles_default_deny_knowledge_and_code_edits() -> None:
    from swarmtest.agent.permissions import (
        Permission, CHAT_PROFILE, KNOWLEDGE_EDITOR_PROFILE, OPERATOR_PROFILE, PermissionDenied,
    )
    for profile in (CHAT_PROFILE, OPERATOR_PROFILE):
        assert profile.allows(Permission.KNOWLEDGE_READ)
        assert not profile.allows(Permission.KNOWLEDGE_WRITE)
        assert not profile.allows(Permission.CASE_SCRIPT_EDIT)
        assert not profile.allows(Permission.FIRMWARE_SOURCE_EDIT)
        assert not profile.allows(Permission.VCS_COMMIT)
        with pytest.raises(PermissionDenied):
            profile.require(Permission.KNOWLEDGE_WRITE, "test")
    assert KNOWLEDGE_EDITOR_PROFILE.allows(Permission.KNOWLEDGE_WRITE)
    assert not KNOWLEDGE_EDITOR_PROFILE.allows(Permission.CASES_RUN)


def test_knowledge_mutations_require_editor_profile(web_server) -> None:
    base, service = web_server
    from swarmtest.agent.permissions import (
        CHAT_PROFILE, KNOWLEDGE_EDITOR_PROFILE, PermissionDenied,
    )
    path = "docs/permission_test.md"
    with pytest.raises(TypeError):
        service.knowledge_write(path, "x")  # actor is mandatory
    with pytest.raises(PermissionDenied):
        service.knowledge_write(path, "x", actor=CHAT_PROFILE)
    with pytest.raises(PermissionDenied):
        service.knowledge_mkdir("docs/permission_dir", actor=CHAT_PROFILE)
    with pytest.raises(PermissionDenied):
        service.knowledge_upload("docs/upload_denied.txt", b"x", actor=CHAT_PROFILE)
    with pytest.raises(PermissionDenied):
        service.knowledge_delete("project.yaml", actor=CHAT_PROFILE)
    assert service.knowledge_read(path) is None
    assert service.knowledge_read("docs/upload_denied.txt") is None
    assert service.knowledge_read("project.yaml") is not None
    assert not (service.knowledge_dir / "docs" / "permission_dir").exists()

    service.knowledge_write(path, "hello", actor=KNOWLEDGE_EDITOR_PROFILE)
    assert service.knowledge_read(path) == "hello"
    assert service.knowledge_delete(path, actor=KNOWLEDGE_EDITOR_PROFILE) is True
    service.knowledge_mkdir("docs/permission_dir", actor=KNOWLEDGE_EDITOR_PROFILE)
    with pytest.raises(PermissionDenied):
        service.knowledge_rmdir("docs/permission_dir", actor=CHAT_PROFILE)
    assert (service.knowledge_dir / "docs" / "permission_dir").is_dir()
    assert service.knowledge_rmdir("docs/permission_dir", actor=KNOWLEDGE_EDITOR_PROFILE) is True


def test_chat_toolbox_denies_knowledge_writes_and_lacks_capabilities(web_server) -> None:
    base, service = web_server
    from swarmtest.agent.chat_agent import ChatServiceView, ChatToolbox
    from swarmtest.agent.permissions import Permission, PermissionProfile, ProfileId
    box = ChatToolbox(ChatServiceView(service))
    before = service.knowledge_read("project.yaml")
    for tool in ("knowledge_write", "write_knowledge_file", "knowledge_delete", "edit_file"):
        res = json.loads(box.call(tool, {"path": "docs/hack.md", "content": "x"}))
        assert res["permission_denied"] is True and tool in res["error"]
        assert res["required_permission"] is None
        assert res["profile_id"] == "chat"
    assert service.knowledge_read("docs/hack.md") is None
    assert service.knowledge_read("project.yaml") == before

    readonly = PermissionProfile.of(ProfileId.DIAGNOSE, Permission.KNOWLEDGE_READ)
    rbox = ChatToolbox(ChatServiceView(service, profile=readonly))
    runs_before = len(service.store.list_runs())
    res = json.loads(rbox.call("run_cases", {"cases": ["LOCAL_STATUS"]}))
    assert res["permission_denied"] is True and "run_cases" in res["error"]
    assert res["required_permission"] == "cases_run"
    assert res["profile_id"] == "diagnose"
    assert len(service.store.list_runs()) == runs_before
    assert isinstance(json.loads(rbox.call("search_knowledge", {"query": "PPU"})), list)


def test_rule_chat_never_modifies_knowledge(web_server) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False
    before = service.knowledge_read("project.yaml")
    files_before = [(f["path"], f["size"]) for f in service.knowledge_files()]
    s.post(f"{base}/api/chat", json={"message": "把知识库 project.yaml 修改为 hacked"}, timeout=5)
    assert service.knowledge_read("project.yaml") == before
    assert [(f["path"], f["size"]) for f in service.knowledge_files()] == files_before


class _FakeForbiddenToolLlmHandler(BaseHTTPRequestHandler):
    calls: list[dict] = []

    def log_message(self, *args) -> None:
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).calls.append(body)
        has_tool = any(m.get("role") == "tool" for m in body.get("messages", []))
        if not has_tool:
            msg = {
                "role": "assistant", "content": "",
                "tool_calls": [{
                    "id": "call_write", "type": "function",
                    "function": {
                        "name": "knowledge_write",
                        "arguments": json.dumps({"path": "docs/hack.md", "content": "pwned"}),
                    },
                }],
            }
        else:
            tool_text = next((m.get("content", "") for m in body["messages"]
                              if m.get("role") == "tool"), "")
            msg = {"role": "assistant", "content": f"没有权限修改知识库：{tool_text[:200]}"}
        data = json.dumps({"choices": [{"message": msg}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_ai_chat_cannot_write_knowledge_even_if_model_requests_it(web_server) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False
    before = service.knowledge_read("project.yaml")
    files_before = [(f["path"], f["size"]) for f in service.knowledge_files()]
    _FakeForbiddenToolLlmHandler.calls = []
    llm_srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeForbiddenToolLlmHandler)
    port = llm_srv.server_address[1]
    threading.Thread(target=llm_srv.serve_forever, daemon=True).start()
    try:
        s.post(f"{base}/api/settings/llm", json={
            "base_url": f"http://127.0.0.1:{port}/v1",
            "model": "fake-forbidden-model", "enabled": True,
        }, timeout=5)
        res = s.post(f"{base}/api/chat",
                     json={"message": "把知识库 project.yaml 改成 hacked"}, timeout=30).json()
        assert res.get("ai_used") is True
        denied = [tc for tc in res.get("tool_calls", []) if tc["tool"] == "knowledge_write"]
        assert denied and denied[0].get("permission_denied") is True
        assert "没有权限" in res["reply"]["content"]
        assert service.knowledge_read("docs/hack.md") is None
        assert service.knowledge_read("project.yaml") == before
        assert [(f["path"], f["size"]) for f in service.knowledge_files()] == files_before
    finally:
        llm_srv.shutdown()
        llm_srv.server_close()


def test_start_run_requires_run_capability(web_server) -> None:
    base, service = web_server
    from swarmtest.agent.permissions import DIAGNOSE_PROFILE, PermissionDenied
    with pytest.raises(PermissionDenied):
        service.start_run(["LOCAL_STATUS"], sim=True, profile=DIAGNOSE_PROFILE)
    assert service.store.list_runs() == []


def test_new_agent_run_id_format_and_prefix() -> None:
    from swarmtest.agent.store import new_agent_run_id
    import re

    rid = new_agent_run_id()
    assert re.fullmatch(r"agent_\d{8}T\d{6}_[0-9a-f]{6}", rid), rid
    assert "__" not in rid
    custom = new_agent_run_id("nightly-burn")
    assert re.fullmatch(r"nightly-burn_\d{8}T\d{6}_[0-9a-f]{6}", custom), custom
    assert new_agent_run_id("  ").startswith("agent_")


def test_manual_result_upload_marks_case_status(web_server) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False
    # per-case upload: status + pasted log text
    resp = s.post(f"{base}/api/cases/LOCAL_STATUS/result/upload", timeout=5,
                  json={"status": "passed", "log_text": "line one\nline two\n"})
    assert resp.status_code == 202, resp.text
    data = resp.json()
    assert data["run_id"].startswith("manual_")
    assert data["case"] == "LOCAL_STATUS"
    assert data["status"] == "passed"
    assert data["log_lines"] == 2
    listed = {c["name"]: c for c in s.get(f"{base}/api/cases", timeout=5).json()}
    assert listed["LOCAL_STATUS"]["last_status"] == "passed"
    assert listed["LOCAL_STATUS"]["last_run_id"] == data["run_id"]
    # uploaded run is visible in run list and detail with logs
    run = s.get(f"{base}/api/agent/runs/{data['run_id']}", timeout=5).json()
    assert run["run"]["verdict"] == "pass" and run["run"]["status"] == "completed"
    assert run["cases"][0]["case_name"] == "LOCAL_STATUS"
    assert len(run["cases"][0]["logs"]) == 2
    detail = s.get(f"{base}/api/cases/LOCAL_STATUS", timeout=5).json()
    assert detail["recent_runs"][0]["run_id"] == data["run_id"]
    # multipart upload: result file (CSV) resolved for this case + log file + status
    csv_body = "用例_编号,结果\nLOCAL_STATUS,失败\n"
    multipart = s.post(
        f"{base}/api/cases/LOCAL_STATUS/result/upload", timeout=5,
        data={"log_text": "boot ok\nerror: check failed\n"},
        files={"result": ("result.csv", csv_body.encode("utf-8"), "text/csv")},
    )
    assert multipart.status_code == 202, multipart.text
    mdata = multipart.json()
    assert mdata["status"] == "failed" and mdata["verdict"] == "fail"
    assert mdata["log_lines"] == 2
    listed2 = {c["name"]: c for c in s.get(f"{base}/api/cases", timeout=5).json()}
    assert listed2["LOCAL_STATUS"]["last_status"] == "failed"
    assert listed2["LOCAL_STATUS"]["last_run_id"] == mdata["run_id"]
    # unknown case -> 404; empty payload -> 400
    assert s.post(f"{base}/api/cases/NOPE_CASE/result/upload", timeout=5,
                  json={"status": "passed"}).status_code == 404
    assert s.post(f"{base}/api/cases/LOCAL_STATUS/result/upload", timeout=5,
                  json={}).status_code == 400


def test_run_notes_and_tags(web_server) -> None:
    base, service = web_server
    s = requests.Session()
    s.trust_env = False
    upload = s.post(f"{base}/api/cases/LOCAL_STATUS/result/upload", timeout=5,
                    json={"status": "passed"}).json()
    run_id = upload["run_id"]
    resp = s.put(f"{base}/api/agent/runs/{run_id}", timeout=5,
                 json={"note": "固件 B500, 环境 1650L", "tags": "B500，回归"})
    assert resp.status_code == 200, resp.text
    run = resp.json()["run"]
    assert run["note"] == "固件 B500, 环境 1650L"
    assert run["tags"] == ["B500", "回归"]
    # persisted in run list and detail
    listed = {r["run_id"]: r for r in s.get(f"{base}/api/agent/runs", timeout=5).json()["runs"]}
    assert listed[run_id]["note"] == "固件 B500, 环境 1650L"
    assert listed[run_id]["tags"] == ["B500", "回归"]
    detail = s.get(f"{base}/api/agent/runs/{run_id}", timeout=5).json()
    assert detail["run"]["tags"] == ["B500", "回归"]
    # partial update keeps untouched field; empty tags clears
    r2 = s.put(f"{base}/api/agent/runs/{run_id}", timeout=5, json={"note": "更新备注"}).json()["run"]
    assert r2["note"] == "更新备注" and r2["tags"] == ["B500", "回归"]
    r3 = s.put(f"{base}/api/agent/runs/{run_id}", timeout=5, json={"tags": []}).json()["run"]
    assert r3["tags"] == []
    assert s.put(f"{base}/api/agent/runs/NOPE_RUN", timeout=5, json={"note": "x"}).status_code == 404
