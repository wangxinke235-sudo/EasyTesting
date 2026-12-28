"""Tests for the CIDA/TEPManager executor integration."""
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

from swarmtest.agent.store import AgentStore  # noqa: E402
from swarmtest.cases.base import ShellCase  # noqa: E402
from swarmtest.cida.agent import CidaAgent  # noqa: E402
from swarmtest.cida.protocol import (  # noqa: E402
    CidaTask, CidaTestCase, build_result_item, clip_text, map_case_status,
    redact_payload,
)
from swarmtest.cida.runner import CidaTaskRunner, resolve_case  # noqa: E402
from swarmtest.cida.speculate import (  # noqa: E402
    speculate_not_found, speculate_result, speculate_setup_error, speculate_stop,
)
from swarmtest.framework.case import TestCase  # noqa: E402
from swarmtest.framework.engine import TestEngine  # noqa: E402
from swarmtest.framework.project import CaseRegistry  # noqa: E402
from swarmtest.framework.config import PlatformConfig  # noqa: E402

SAMPLE_TASK = Path(
    "/home/y30064459/cida/iautos/001/001/xcloud/workspace/"
    "3331650799730688000/20260127094506/task.json"
)

CASES_SOURCE = '''\
import asyncio

from swarmtest.cases.base import ShellCase


class PmbusWriteCase(ShellCase):
    name = "PMBUS_001"
    title = "PMBUS写电压"
    tags = ("pmbus",)
    timeout = 15

    async def run(self):
        body = await self.cmd("cur_freq")
        self.check("cur_freq returns lines", len(body) > 0, expected=">0", actual=len(body))


class FailingCase(ShellCase):
    name = "FAIL_001"
    title = "失败用例"
    tags = ("fixture",)
    timeout = 15

    async def run(self):
        await self.cmd("cur_freq")
        self.check("intentional mismatch", False, expected="ok", actual="bad")


class SlowCase(ShellCase):
    name = "SLOW_001"
    title = "慢用例"
    tags = ("fixture",)
    timeout = 60

    async def run(self):
        self.check("started", True)
        await asyncio.sleep(30)
'''


def _task_payload(
    *,
    task_id: str = "TASK-1",
    cases: list[dict] | None = None,
    request_id: str = "req-1",
    extra: dict | None = None,
) -> dict:
    if cases is None:
        cases = [{"uri": "/u/1", "number": "pwr_241", "name": "PMBUS写电压"}]
    fields = {
        "taskID": task_id,
        "taskName": "CIDA test task",
        "schedulerBlockID": "SCHED-1",
        "testcaseBlockID": "TCBLOCK-1",
        "round": "1",
        "groupId": "GROUP-1",
        "tepId": "127.0.0.1:1024",
        "environment": {
            "envID": "ENV-1",
            "envName": "sim-env",
            "envType": "virtual",
            "envData": (
                '<property name="dut_id">DUT-1</property>'
                '<property name="HostIP">127.0.0.1</property>'
            ),
        },
        "testcase": cases,
    }
    if extra:
        fields.update(extra)
    return {"param": fields, "header": {"requestID": request_id}}


def _wait_until(predicate, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class MockManager:
    """Local stand-in for CIDA/TEPManager endpoints used by CidaAgent."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, list] = {
            "register": [], "keepalive": [], "unregister": [], "upload": [], "complete": [],
        }
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # noqa: N802
                pass

            def _send(self, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b""
                return json.loads(raw.decode("utf-8")) if raw else None

            def do_POST(self):  # noqa: N802
                body = self._body()
                if self.path == "/hutaf-tep/v1/teps":
                    outer._record("register", body)
                    self._send({"param": {"status": "ok", "result": [{"id": "tep-reg-1"}]},
                                "header": {}})
                elif self.path == "/hutaf-tep/v1/teps/actions/alivetime":
                    outer._record("keepalive", body)
                    self._send({"status": "ok", "result": None})
                elif self.path == "/hutaf-tc/v1/upload":
                    outer._record("upload", body)
                    self._send({"param": {"status": "ok", "result": None}, "header": {}})
                elif self.path == "/hutaf-tc/v1/complete":
                    outer._record("complete", body)
                    self._send({"param": {"status": "ok", "result": None}, "header": {}})
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_DELETE(self):  # noqa: N802
                body = self._body()
                outer._record("unregister", {"path": self.path, "body": body})
                self._send({"status": "ok", "result": None})

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def _record(self, kind: str, body) -> None:
        with self._lock:
            self._records[kind].append(body)

    def records(self, kind: str) -> list:
        with self._lock:
            return list(self._records[kind])

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def cida_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    ws = tmp_path / "ws"
    pdir = ws / "projects" / "cidaproj"
    (pdir / "cases").mkdir(parents=True)
    (pdir / "knowledge").mkdir()
    (pdir / "cases" / "smoke.py").write_text(CASES_SOURCE, encoding="utf-8")
    (ws / "project.yaml").write_text("active: cidaproj\n", encoding="utf-8")
    cfg = {
        "dut_id": "CIDA-SIM",
        "sim": {"autostart": True, "port": 0},
        "targets": {
            "ipu": {
                "conn": {"host": "127.0.0.1", "port": 2323, "connect_minwait": 0.1},
                "idle_resp": "Huawei LiteOS #",
                "send_chunk_size": 64,
                "post_send_delay": 0.01,
                "read_timeout": 0.3,
                "hang_timeout": 30,
            }
        },
        "firmware": {},
        "run_policy": {"timeout_s": 0, "retries": 0},
        "cida": {
            "host": "127.0.0.1",
            "port": 0,
            "registration": {"productId": "CIDA-PRODUCT-TEST"},
            "case_aliases": {"PWR_ALIAS": "PMBUS_001"},
        },
    }
    (pdir / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("SWARMTEST_WORKSPACE", str(ws))
    return pdir, ws


# ---- protocol / parsing / redaction --------------------------------------

def test_task_payload_parses_single_and_double_wrapper() -> None:
    single = CidaTask.from_payload(_task_payload(request_id="req-single"))
    assert single.task_id == "TASK-1"
    assert single.request_id == "req-single"
    assert single.testcase_block_id == "TCBLOCK-1"
    assert single.env_dut_id == "DUT-1"
    assert single.env_host_ip == "127.0.0.1"
    assert single.env_type == "virtual"
    assert single.testcases[0].number == "pwr_241"
    assert single.testcases[0].name == "PMBUS写电压"

    wrapped = {
        "param": {"param": _task_payload(task_id="TASK-2", request_id="inner")["param"],
                  "header": {"requestID": "inner"}},
        "header": {"requestID": "outer"},
    }
    double = CidaTask.from_payload(wrapped)
    assert double.task_id == "TASK-2"
    assert double.request_id == "outer"


def test_task_payload_rejects_missing_required_fields() -> None:
    with pytest.raises(ValueError):
        CidaTask.from_payload({"param": {"taskID": "T", "testcase": "bad"}, "header": {}})
    with pytest.raises(ValueError):
        CidaTask.from_payload({"param": {"testcase": []}, "header": {}})


def test_redaction_masks_credentials_including_embedded_json() -> None:
    raw = {
        "userExtendContent": '{"git_password":"supersecret","foo":"bar"}',
        "svninfo": {"password": "pw", "user": "u"},
        "tmss": {"tmssPassword": "x"},
        "topokey": "toposecret",
        "blockKey": "keep-me",
        "nested": [{"api_key": "k", "name": "n"}],
    }
    redacted = redact_payload(raw)
    text = json.dumps(redacted, ensure_ascii=False)
    assert "supersecret" not in text
    assert "pw" not in text.split('"password":')[1][:10]
    assert "toposecret" not in text
    assert "keep-me" in text
    assert redacted["blockKey"] == "keep-me"
    assert redacted["nested"][0]["api_key"] == "***"
    assert redacted["nested"][0]["name"] == "n"


def test_result_item_schema_and_truncation() -> None:
    tc = CidaTestCase(tcid="/u/1", number="n1", name="n")
    item = build_result_item(
        tc, code="1", begin_ms=10, end_ms=20,
        error_reason="e" * 600, failure_cause="c" * 600, detail_info="d" * 5000,
    )
    assert set(item) == {
        "tcid", "number", "Result", "BeginTime", "EndTime",
        "errorReason", "failureCause", "DetailInfo", "caseLogUri",
    }
    assert item["Result"] == "1"
    assert item["tcid"] == "/u/1" and item["number"] == "n1"
    assert item["BeginTime"] == 10 and item["EndTime"] == 20
    assert len(item["errorReason"]) <= 500
    assert len(item["failureCause"]) <= 500
    assert len(item["DetailInfo"]) <= 4000
    assert clip_text("abcdef", 5).endswith("...")


def test_map_case_status_codes() -> None:
    assert map_case_status("passed") == "0"
    assert map_case_status("failed") == "1"
    assert map_case_status("timeout") == "3"
    assert map_case_status("error") == "3"
    assert map_case_status("cancelled") == "4"
    assert map_case_status("blocked") == "4"
    assert map_case_status("unknown") == "4"


# ---- case mapping ---------------------------------------------------------

class _StubPmbus(ShellCase):
    name = "PMBUS_001"
    title = "PMBUS写电压"

    async def run(self) -> None:
        pass


class _StubOther(ShellCase):
    name = "OTHER_001"
    title = "其他用例"

    async def run(self) -> None:
        pass


class _StubDupA(ShellCase):
    name = "DUP_A"
    title = "重复标题"

    async def run(self) -> None:
        pass


class _StubDupB(ShellCase):
    name = "DUP_B"
    title = "重复标题"

    async def run(self) -> None:
        pass


def test_resolve_case_alias_name_title_and_ambiguity() -> None:
    registry = CaseRegistry(
        cases=[_StubPmbus, _StubOther, _StubDupA, _StubDupB],
        by_name={c.name: c for c in [_StubPmbus, _StubOther, _StubDupA, _StubDupB]},
    )
    tc = CidaTestCase(tcid="/u/1", number="pwr_241", name="PMBUS写电压")
    cls, by, _ = resolve_case(tc, registry, {})
    assert cls is _StubPmbus and by == "title"

    tc_name = CidaTestCase(tcid="/u/2", number="pmbus_001", name="whatever")
    cls, by, _ = resolve_case(tc_name, registry, {})
    assert cls is _StubPmbus and by == "name"

    tc_alias = CidaTestCase(tcid="/u/3", number="PWR_ALIAS", name="nope")
    cls, by, _ = resolve_case(tc_alias, registry, {"PWR_ALIAS": "OTHER_001"})
    assert cls is _StubOther and by == "alias"

    tc_dup = CidaTestCase(tcid="/u/4", number="x", name="重复标题")
    cls, _, detail = resolve_case(tc_dup, registry, {})
    assert cls is None and "多个用例" in detail

    tc_unknown = CidaTestCase(tcid="/u/5", number="nope", name="nope")
    cls, _, detail = resolve_case(tc_unknown, registry, {})
    assert cls is None and detail


def test_sample_task_payload_maps_to_pmbus_case() -> None:
    if not SAMPLE_TASK.is_file():
        pytest.skip("local CIDA sample task.json not present")
    payload = json.loads(SAMPLE_TASK.read_text(encoding="utf-8"))
    task = CidaTask.from_payload(payload)
    assert task.task_id
    assert task.testcases
    tc = task.testcases[0]
    assert tc.number == "pwr_241"
    assert tc.name == "PMBUS写电压"
    registry = CaseRegistry(cases=[_StubPmbus], by_name={_StubPmbus.name: _StubPmbus})
    cls, by, detail = resolve_case(tc, registry, {})
    assert cls is _StubPmbus and by == "title", detail
    summary = json.dumps(task.to_safe_summary(), ensure_ascii=False)
    assert "userExtendContent" not in summary
    assert "topokey" not in summary.lower()
    assert "envData" not in summary


# ---- speculation ----------------------------------------------------------

def test_speculate_classifications_and_diagnosis_shape() -> None:
    tc = CidaTestCase(tcid="/u/1", number="n1", name="name1")
    passed = speculate_result(tc=tc, case_name="C", status="passed")
    assert passed.empty

    timeout = speculate_result(
        tc=tc, case_name="C", status="timeout", duration_s=1.0,
        error="case exceeded timeout 5s",
    )
    assert timeout.error_reason.startswith("用例执行超时：")
    assert "超时" in timeout.failure_cause
    assert timeout.failure_cause.startswith("初步推测：")

    conn = speculate_result(tc=tc, case_name="C", status="error", error="Connection refused")
    assert "无法连接" in conn.failure_cause

    cmd = speculate_result(
        tc=tc, case_name="C", status="error", error="sh: xyz: command not found",
    )
    assert "不支持该命令" in cmd.failure_cause

    checks = {
        "passed": 1, "total": 2, "failed": 1,
        "checks": [{"name": "readback", "passed": False, "expected": "a", "actual": "b"}],
    }
    failed = speculate_result(
        tc=tc, case_name="C", status="failed", checks=checks,
        log_events=[{"ts": "t", "message": "FAIL readback"}],
    )
    assert failed.error_reason.startswith("用例失败：")
    assert "检查点" in failed.failure_cause
    assert "readback" in failed.detail_info
    assert "日志尾部" in failed.detail_info and "FAIL readback" in failed.detail_info
    diagnosis = failed.to_diagnosis(case_name="C", tc=tc, status="failed")
    assert diagnosis["preliminary"] is True
    assert diagnosis["blocked"] is False
    assert diagnosis["llm_used"] is False
    assert diagnosis["hypotheses"][0]["cause"] == failed.root_cause
    assert diagnosis["cida_number"] == "n1"

    generic = speculate_result(tc=tc, case_name="C", status="error", error="weird boom")
    assert generic.failure_cause.startswith("初步推测：")

    not_found = speculate_not_found(tc=tc, case_name="C", project="p", detail="no match")
    assert not_found.blocked and "未找到" in not_found.error_reason
    setup = speculate_setup_error(tc=tc, case_name="C", reason="bad config")
    assert setup.blocked and "任务准备失败" in setup.error_reason
    stop_started = speculate_stop(tc=tc, case_name="C", started=True)
    assert not stop_started.blocked and "stopTEP" in stop_started.error_reason
    stop_pending = speculate_stop(tc=tc, case_name="C", started=False)
    assert stop_pending.blocked and "未开始" in stop_pending.error_reason


# ---- engine cancellation --------------------------------------------------

@pytest.mark.asyncio
async def test_engine_cancel_event_stops_slow_case_without_retry(tmp_path: Path) -> None:
    cancel = threading.Event()

    class SlowCancelCase(TestCase):
        name = "SLOW_CANCEL"
        title = "slow cancel fixture"
        timeout = 30

        async def run(self) -> None:
            await asyncio.sleep(30)

    cfg = PlatformConfig(case_options={"SLOW_CANCEL": {"retries": 2}})
    engine = TestEngine(cfg, tmp_path / "runs", cancel_event=cancel)

    async def trigger() -> None:
        await asyncio.sleep(0.25)
        cancel.set()

    try:
        started = time.monotonic()
        result, _ = await asyncio.gather(engine.run_case(SlowCancelCase), trigger())
        elapsed = time.monotonic() - started
    finally:
        engine.close()
    assert result.status == "cancelled"
    assert result.error == "case cancelled"
    assert result.attempts == 1
    assert elapsed < 5.0


@pytest.mark.asyncio
async def test_cida_runner_script_max_runtime(cida_project, tmp_path: Path) -> None:
    """Default CIDA runtime is unlimited; cida.script_max_runtime enforces a limit."""
    pdir, _ = cida_project
    (pdir / "cases" / "runtime_limit.py").write_text(
        "import asyncio\n"
        "from swarmtest.cases.base import ShellCase\n\n"
        "class RuntimeLimitCase(ShellCase):\n"
        "    name = 'RUNTIME_001'\n"
        "    title = 'script runtime limit'\n"
        "    timeout = 0.05\n\n"
        "    async def run(self):\n"
        "        await self.cmd('cur_freq')\n"
        "        await asyncio.sleep(0.4)\n"
        "        self.check('finished', True)\n",
        encoding="utf-8",
    )
    store = AgentStore(tmp_path / "agent.db")
    try:
        runner = CidaTaskRunner(store=store, project="cidaproj", run_root=tmp_path / "runs")
        payload = _task_payload(
            task_id="TASK-RUNTIME-DEFAULT",
            request_id="req-runtime-default",
            cases=[{"uri": "/u/rt", "number": "RUNTIME_001", "name": "script runtime limit"}],
        )
        outcome = await runner.execute(CidaTask.from_payload(payload))
        assert outcome.cases[0].status == "passed"

        cfg_path = pdir / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["cida"]["script_max_runtime"] = 0.15
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        payload = _task_payload(
            task_id="TASK-RUNTIME-LIMIT",
            request_id="req-runtime-limit",
            cases=[{"uri": "/u/rt", "number": "RUNTIME_001", "name": "script runtime limit"}],
        )
        outcome = await runner.execute(CidaTask.from_payload(payload))
        assert outcome.cases[0].status == "timeout"
        assert "0.15" in outcome.cases[0].error_reason
    finally:
        store.close()


# ---- agent end-to-end with mock manager -----------------------------------

def test_agent_requires_project_product_id_for_registration(cida_project, tmp_path: Path) -> None:
    pdir, _ = cida_project
    cfg_path = pdir / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["cida"].pop("registration", None)
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match=r"cida\.registration\.productId"):
        CidaAgent(
            data_dir=tmp_path / "data",
            project="cidaproj",
            manager_url="http://127.0.0.1:1",
            advertise_host="127.0.0.1",
        )


def test_agent_send_tc_uploads_results_and_persists_db(cida_project, tmp_path: Path) -> None:
    manager = MockManager()
    agent = CidaAgent(
        data_dir=tmp_path / "data",
        project="cidaproj",
        run_root=tmp_path / "runs",
        manager_url=manager.url,
        advertise_host="127.0.0.1",
        keepalive_interval_s=0.2,
        request_timeout_s=2.0,
        request_retries=1,
        request_retry_delay_s=0.0,
    )
    try:
        port = agent.start()
        assert _wait_until(lambda: bool(manager.records("register")))
        reg = manager.records("register")[0][0]
        assert reg["name"] == agent.tep_id
        assert reg["url"] == f"http://{agent.tep_id}"
        assert reg["status"] == "idle"
        assert reg["productId"] == "CIDA-PRODUCT-TEST"

        payload = _task_payload(
            task_id="TASK-E2E",
            request_id="req-e2e",
            cases=[
                {"uri": "/u/1", "number": "pwr_241", "name": "PMBUS写电压"},
                {"uri": "/u/2", "number": "NO_SUCH", "name": "不存在的用例"},
                {"uri": "/u/3", "number": "FAIL_001", "name": "失败用例"},
            ],
            extra={
                "userExtendContent": '{"git_password":"cidasecret123","foo":"bar"}',
                "topokey": "toposecret456",
            },
        )
        resp = requests.post(
            f"http://127.0.0.1:{port}/agent/hutaf-tc/v1/sendTC", json=payload, timeout=3,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["param"] == {"status": "ok", "result": "success"}
        assert data["header"]["request_id"] == "req-e2e"

        assert _wait_until(lambda: bool(manager.records("complete")), timeout=25)

        completes = manager.records("complete")
        assert len(completes) == 1
        complete = completes[0]
        assert complete == {
            "taskID": "TASK-E2E",
            "schedulerID": "SCHED-1",
            "tcBlockID": "TCBLOCK-1",
            "groupID": agent.tep_id,
            "result": "complete",
            "exceptionReason": "",
        }

        uploads = manager.records("upload")
        results = [r for upload in uploads for r in upload["param"]["results"]]
        assert len(results) == 3
        for upload in uploads:
            assert upload["param"]["result"] == "executing"
            assert upload["param"]["round"] == "1"
            assert upload["param"]["tepID"] == agent.tep_id
            assert upload["param"]["testcaseBlockID"] == "TCBLOCK-1"
        by_number = {r["number"]: r for r in results}
        assert by_number["pwr_241"]["Result"] == "0"
        assert by_number["pwr_241"]["errorReason"] == ""
        assert by_number["pwr_241"]["failureCause"] == ""
        assert by_number["pwr_241"]["DetailInfo"] == ""
        assert by_number["NO_SUCH"]["Result"] == "4"
        assert "未找到" in by_number["NO_SUCH"]["errorReason"]
        assert by_number["NO_SUCH"]["failureCause"].startswith("初步推测：")
        assert by_number["FAIL_001"]["Result"] == "1"
        assert "检查点" in by_number["FAIL_001"]["failureCause"]
        assert "FAIL_001" in by_number["FAIL_001"]["DetailInfo"]
        for item in results:
            assert item["tcid"].startswith("/u/")
            assert isinstance(item["BeginTime"], int) and isinstance(item["EndTime"], int)
            assert item["BeginTime"] <= item["EndTime"]
            assert len(item["errorReason"]) <= 500
            assert len(item["failureCause"]) <= 500
            assert len(item["DetailInfo"]) <= 4000

        runs = agent.store.list_runs()
        assert len(runs) == 1
        run = runs[0]
        run_id = run["run_id"]
        assert run["status"] == "completed"
        assert run["verdict"] == "partial"
        assert run["meta"]["source"] == "cida"
        assert run["meta"]["project"] == "cidaproj"
        assert [c["swarmtest_case"] for c in run["meta"]["cases"]] == [
            "PMBUS_001", "", "FAIL_001",
        ]
        assert run["meta"]["cases"][0]["match"] == "title"
        run_text = json.dumps(run, ensure_ascii=False)
        assert "cidasecret123" not in run_text
        assert "toposecret456" not in run_text
        assert "userExtendContent" not in run_text

        cases = agent.store.get_cases(run_id)
        by_case = {c["case_name"]: c for c in cases}
        assert by_case["PMBUS_001"]["status"] == "passed"
        assert by_case["PMBUS_001"]["diagnosis"] is None
        assert by_case["FAIL_001"]["status"] == "failed"
        assert by_case["FAIL_001"]["diagnosis"]["preliminary"] is True
        assert by_case["FAIL_001"]["diagnosis"]["hypotheses"][0]["cause"]
        assert by_case["NO_SUCH"]["status"] == "error"
        assert by_case["NO_SUCH"]["diagnosis"]["blocked"] is True

        events = agent.store.get_events(run_id)
        kinds = [ev["kind"] for ev in events]
        for expected in ("run_start", "case_start", "case_pass", "case_fail",
                         "diagnosis_result", "run_finish", "cida_upload", "cida_complete"):
            assert expected in kinds
        events_text = json.dumps(events, ensure_ascii=False)
        assert "cidasecret123" not in events_text
        assert "toposecret456" not in events_text
    finally:
        agent.shutdown()
        manager.close()


def test_agent_stop_tep_cancels_running_case(cida_project, tmp_path: Path) -> None:
    manager = MockManager()
    agent = CidaAgent(
        data_dir=tmp_path / "data",
        project="cidaproj",
        run_root=tmp_path / "runs",
        manager_url=manager.url,
        advertise_host="127.0.0.1",
        keepalive_interval_s=0.2,
        request_timeout_s=2.0,
        request_retries=1,
        request_retry_delay_s=0.0,
    )
    try:
        port = agent.start()
        assert _wait_until(lambda: bool(manager.records("register")))
        payload = _task_payload(
            task_id="TASK-STOP",
            request_id="req-stop-task",
            cases=[{"uri": "/u/slow", "number": "SLOW_001", "name": "慢用例"}],
        )
        resp = requests.post(
            f"http://127.0.0.1:{port}/agent/hutaf-tc/v1/sendTC", json=payload, timeout=3,
        )
        assert resp.status_code == 200
        assert _wait_until(
            lambda: any(
                ev["kind"] == "case_start"
                for run in agent.store.list_runs()
                for ev in agent.store.get_events(run["run_id"])
            ),
            timeout=10,
        )
        stop_resp = requests.post(
            f"http://127.0.0.1:{port}/agent/hutaf-tc/v1/stopTEP",
            json={"param": {"taskID": "TASK-STOP"}, "header": {"requestID": "req-stop"}},
            timeout=3,
        )
        assert stop_resp.status_code == 200
        assert stop_resp.json()["param"] == {"status": "ok", "result": "success"}
        assert stop_resp.json()["header"]["request_id"] == "req-stop"

        assert _wait_until(lambda: bool(manager.records("complete")), timeout=15)
        complete = manager.records("complete")[0]
        assert complete["result"] == "complete"
        assert complete["exceptionReason"] == "Receive stop"
        uploads = manager.records("upload")
        results = [r for upload in uploads for r in upload["param"]["results"]]
        assert results[0]["Result"] == "4"
        assert "stopTEP" in results[0]["errorReason"]

        runs = agent.store.list_runs()
        assert len(runs) == 1
        assert runs[0]["status"] == "cancelled"
        assert runs[0]["verdict"] == "fail"
        cases = agent.store.get_cases(runs[0]["run_id"])
        assert cases[0]["status"] == "cancelled"
    finally:
        agent.shutdown()
        manager.close()


def test_agent_setup_error_blocks_cases_and_completes_error(cida_project, tmp_path: Path) -> None:
    manager = MockManager()
    agent = CidaAgent(
        data_dir=tmp_path / "data",
        project="cidaproj",
        run_root=tmp_path / "runs",
        environment_id="missing-env",
        manager_url=manager.url,
        advertise_host="127.0.0.1",
        request_timeout_s=2.0,
        request_retries=1,
        request_retry_delay_s=0.0,
    )
    try:
        port = agent.start()
        assert _wait_until(lambda: bool(manager.records("register")))
        payload = _task_payload(
            task_id="TASK-ERR",
            request_id="req-err",
            cases=[{"uri": "/u/1", "number": "pwr_241", "name": "PMBUS写电压"}],
        )
        resp = requests.post(
            f"http://127.0.0.1:{port}/agent/hutaf-tc/v1/sendTC", json=payload, timeout=3,
        )
        assert resp.status_code == 200
        assert _wait_until(lambda: bool(manager.records("complete")), timeout=15)

        complete = manager.records("complete")[0]
        assert complete["result"] == "error"
        assert complete["exceptionReason"].startswith("Run task error. Error message:")
        assert "missing-env" in complete["exceptionReason"]

        uploads = manager.records("upload")
        results = [r for upload in uploads for r in upload["param"]["results"]]
        assert len(results) == 1
        assert results[0]["Result"] == "4"
        assert "任务准备失败" in results[0]["errorReason"]

        runs = agent.store.list_runs()
        assert runs[0]["status"] == "failed"
        assert runs[0]["verdict"] == "fail"
        cases = agent.store.get_cases(runs[0]["run_id"])
        assert cases[0]["status"] == "error"
        assert cases[0]["diagnosis"]["blocked"] is True
    finally:
        agent.shutdown()
        manager.close()


def test_agent_without_manager_runs_and_skips_upload(cida_project, tmp_path: Path) -> None:
    agent = CidaAgent(
        data_dir=tmp_path / "data",
        project="cidaproj",
        run_root=tmp_path / "runs",
        register=False,
        advertise_host="127.0.0.1",
    )
    try:
        port = agent.start()
        payload = _task_payload(
            task_id="TASK-LOCAL",
            request_id="req-local",
            cases=[{"uri": "/u/1", "number": "pwr_241", "name": "PMBUS写电压"}],
        )
        resp = requests.post(
            f"http://127.0.0.1:{port}/agent/hutaf-tc/v1/sendTC", json=payload, timeout=3,
        )
        assert resp.status_code == 200
        assert _wait_until(
            lambda: bool(agent.store.list_runs())
            and agent.store.list_runs()[0]["status"] == "completed",
            timeout=20,
        )
        run = agent.store.list_runs()[0]
        cases = agent.store.get_cases(run["run_id"])
        assert cases[0]["status"] == "passed"
        events = agent.store.get_events(run["run_id"])
        assert any(ev["kind"] == "cida_skip" for ev in events)
        bad = requests.post(
            f"http://127.0.0.1:{port}/agent/hutaf-tc/v1/sendTC",
            json={"param": {"testcase": []}, "header": {"requestID": "bad"}}, timeout=3,
        )
        assert bad.status_code == 400
        assert bad.json()["param"]["status"] == "error"
    finally:
        agent.shutdown()
