"""End-to-end test: exported standalone bundle runs a generated case offline.

Uses the local firmware simulator as a stand-in telnet DUT and executes the
exported single-file bundle from a temp directory without the swarmtest
package importable (PYTHONPATH cleared), proving platform independence.

The simulator is hosted in its own thread/loop: the bundle child runs via a
blocking subprocess.run, which would starve an in-test-loop SimServer and
delay its banner past the child's ready timeout.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from swarmtest.export import export_excel, export_python  # noqa: E402
from swarmtest.framework.project import Project  # noqa: E402

VENV_PY = sys.executable

CASE_SOURCE = '''from __future__ import annotations

from swarmtest.cases.iautos_compat import *
from swarmtest.cases.iautos_compat import IAutosCaseBase


class ExportSmokeCase(IAutosCaseBase):
    name = "EXPORT_SMOKE_001"
    title = "exported bundle smoke case"
    category = "能效/原型验证/EXPORT"
    timeout = 30

    async def precondition(self) -> None:
        lines = await self.ipu.run_command("cur_freq")
        self.check_assert(any("freq is" in l for l in lines), "cur_freq reports freq")

    async def procedure(self) -> None:
        lines = await self.ipu.run_command("md .4 0x6000")
        self.check_assert(any("0x6000" in l for l in lines), "md reads register")
        self.log_message(0, "export smoke finished")
'''

TIMEOUT_CASE_SOURCE = '''from __future__ import annotations

import asyncio

from swarmtest.cases.iautos_compat import *
from swarmtest.cases.iautos_compat import IAutosCaseBase


class ExportTimeoutCase(IAutosCaseBase):
    name = "EXPORT_TIMEOUT_001"
    title = "exported timeout case"
    category = "能效/原型验证/EXPORT"
    timeout = 0.05

    async def precondition(self) -> None:
        await asyncio.sleep(0.4)
        self.check_assert(True, "slept")
'''

_FORM_ROW = {
    "id": "EXPORT_SMOKE_001", "name": "exported bundle smoke case",
    "path": ["能效", "原型验证", "EXPORT"], "env": "SIM",
    "steps": "1、init\n2、cur_freq", "expect": "【check1】OK",
    "auto_type": "TRUE",
}


def _build_project(proj_root: Path) -> Project:
    (proj_root / "cases").mkdir(parents=True)
    (proj_root / "forms").mkdir()
    (proj_root / "cases" / "a_iautos_EXPORT_SMOKE_001.py").write_text(CASE_SOURCE, encoding="utf-8")
    (proj_root / "forms" / "case_form.json").write_text(json.dumps([_FORM_ROW], ensure_ascii=False),
                                                        encoding="utf-8")
    return Project(name="export_smoke", root=proj_root)


async def _start_sim_thread() -> tuple[threading.Thread, int]:
    from swarmtest.sim.server import SimServer

    port_holder: list[int] = []

    async def _serve() -> None:
        async with SimServer(port=0) as srv:
            port_holder.append(srv.port)
            await asyncio.Event().wait()

    thread = threading.Thread(target=lambda: asyncio.run(_serve()), daemon=True)
    thread.start()
    for _ in range(100):
        if port_holder:
            break
        await asyncio.sleep(0.05)
    assert port_holder, "simulator thread did not start"
    return thread, port_holder[0]


@pytest.mark.asyncio
async def test_standalone_bundle_runs_case_against_simulator(tmp_path: Path) -> None:
    thread, srv_port = await _start_sim_thread()
    try:
        proj_root = tmp_path / "proj"
        project = _build_project(proj_root)
        reg = project.load_cases()
        assert [c.name for c in reg.cases] == ["EXPORT_SMOKE_001"]

        out_dir = tmp_path / "standalone"
        export_python(reg.cases, out_dir, project=project)
        # layout: shared runtime/utils at TestScript root + CIDA per-case dirs
        testscript_root = out_dir / "TestScript"
        assert (testscript_root / "swarmtest_runtime.py").is_file()
        assert (testscript_root / "swarmtest_utils.py").is_file()
        case_dir = testscript_root / "能效" / "原型验证" / "EXPORT" / "EXPORT_SMOKE_001"
        case_script = case_dir / "script.py"
        config_script = case_dir / "testcase_config.py"
        assert case_script.is_file()
        assert config_script.is_file()
        assert "EXPORT_SMOKE_001" not in (testscript_root / "swarmtest_runtime.py").read_text(encoding="utf-8")

        config_values: dict[str, object] = {}
        exec(config_script.read_text(encoding="utf-8"), config_values)
        assert config_values["testcase_number"] == ["EXPORT_SMOKE_001"]
        assert config_values["testcase_name"] == "exported bundle smoke case"
        assert config_values["testcase_feature"] == "EXPORT"
        assert config_values["testcase_topology"] == 0
        assert config_values["testcase_parameter"] == [{"sub_testcase": "EXPORT_SMOKE_001"}]

        cfg = {
            "dut_id": "EXPORT-SIM",
            "targets": {"ipu": {
                "conn": {"host": "127.0.0.1", "port": srv_port, "connect_minwait": 0.1},
                "idle_resp": "Huawei LiteOS #",
                "send_chunk_size": 64,
                "post_send_delay": 0.01,
                "read_timeout": 0.3,
                "hang_timeout": 30,
            }},
        }
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONPATH", "SWARMTEST_WORKSPACE")}
        env["PYTHONNOUSERSITE"] = "1"
        report = tmp_path / "report.json"
        proc = subprocess.run(
            [str(VENV_PY), str(case_script), "--config", str(cfg_path),
             "--report", str(report),
             "--log-dir", str(tmp_path / "runs")],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
        )
        print(proc.stdout[-2000:] if proc.stdout else "")
        if proc.returncode != 0:
            print(proc.stderr[-2000:] if proc.stderr else "")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "[PASSED] EXPORT_SMOKE_001" in proc.stdout
        data = json.loads(report.read_text(encoding="utf-8"))
        assert data["results"][0]["status"] == "passed"
        assert data["results"][0]["checks"]["failed"] == 0

        # script body follows the CIDA async testcase layout
        body = case_script.read_text(encoding="utf-8")
        assert "from testcase_config import *" in body
        assert "class IAutosCase(IautosTestCaseFrame):" in body
        assert "async def precondition_async(self):" in body
        assert "async def procedure_async(self):" in body
        assert "async def postcondition_async(self):" in body
        assert "def failure(self):" in body
        assert "IAutosCase(testname=testcase_number[0]).startcase()" in body
        assert "_EXPORTED_CASE_SOURCE" not in body
        assert "_run_phase" not in body
        assert 'self.check_assert(any("freq is" in l for l in lines), "cur_freq reports freq")' in body
        assert 'self.check_assert(any("0x6000" in l for l in lines), "md reads register")' in body
    finally:
        # daemon thread; no clean stop needed for the test process
        assert thread.is_alive() or not thread.is_alive()


@pytest.mark.asyncio
async def test_cida_script_runs_with_lcm_config(tmp_path: Path) -> None:
    """The CIDA layout finds lcm_config from the script path and writes result.txt."""
    thread, srv_port = await _start_sim_thread()
    try:
        proj_root = tmp_path / "proj"
        project = _build_project(proj_root)
        reg = project.load_cases()
        out_dir = tmp_path / "cida_bundle"
        export_python(reg.cases, out_dir, project=project)
        case_script = (out_dir / "TestScript" / "能效" / "原型验证" / "EXPORT"
                       / "EXPORT_SMOKE_001" / "script.py")
        lcm_dir = out_dir / "TestConfig" / "lcm_config"
        lcm_dir.mkdir(parents=True)
        env_info = "{'ipu': {'conn': {'host': '127.0.0.1', 'port': '%d'}, " \
                   "'idle_resp': 'Huawei LiteOS #'}}" % srv_port
        (lcm_dir / "lcm_config.py").write_text(
            f"env_info = {env_info!r}\n"
            "ftp_info = \"{'host': '127.0.0.1', 'user': 'ftpuser', 'passwd': 'p'}\"\n"
            "env_dut_id = 'EXPORT-SIM'\n"
            "group_id = '001'\n",
            encoding="utf-8",
        )

        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONPATH", "SWARMTEST_WORKSPACE")}
        env["PYTHONNOUSERSITE"] = "1"
        proc = subprocess.run(
            [str(VENV_PY), str(case_script), str(out_dir)],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
        )
        print(proc.stdout[-2000:] if proc.stdout else "")
        if proc.returncode != 0:
            print(proc.stderr[-2000:] if proc.stderr else "")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "EXPORT_SMOKE_001 pass " in proc.stdout
        result_lines = (out_dir / "TestLog" / "result.txt").read_text(encoding="utf-8").splitlines()
        assert result_lines[-1].startswith("EXPORT_SMOKE_001 pass ")
        assert (tmp_path / "result.txt").is_file()
    finally:
        assert thread.is_alive() or not thread.is_alive()


@pytest.mark.asyncio
async def test_cida_script_script_max_runtime(tmp_path: Path) -> None:
    """CIDA script defaults to unlimited; lcm_config script_max_runtime enforces a limit."""
    thread, srv_port = await _start_sim_thread()
    try:
        proj_root = tmp_path / "timeout_proj"
        (proj_root / "cases").mkdir(parents=True)
        (proj_root / "cases" / "a_iautos_EXPORT_TIMEOUT_001.py").write_text(
            TIMEOUT_CASE_SOURCE, encoding="utf-8")
        project = Project(name="export_timeout", root=proj_root)
        reg = project.load_cases()
        assert [c.name for c in reg.cases] == ["EXPORT_TIMEOUT_001"]

        out_dir = tmp_path / "cida_timeout_bundle"
        export_python(reg.cases, out_dir, project=project)
        case_script = (out_dir / "TestScript" / "能效" / "原型验证" / "EXPORT"
                       / "EXPORT_TIMEOUT_001" / "script.py")
        lcm_dir = out_dir / "TestConfig" / "lcm_config"
        lcm_dir.mkdir(parents=True)
        env_info = "{'ipu': {'conn': {'host': '127.0.0.1', 'port': '%d'}, " \
                   "'idle_resp': 'Huawei LiteOS #'}}" % srv_port
        lcm_path = lcm_dir / "lcm_config.py"
        lcm_path.write_text(
            f"env_info = {env_info!r}\n"
            "env_dut_id = 'EXPORT-SIM'\n",
            encoding="utf-8",
        )

        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONPATH", "SWARMTEST_WORKSPACE")}
        env["PYTHONNOUSERSITE"] = "1"

        def _run_script() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(VENV_PY), str(case_script), str(out_dir)],
                cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
            )

        proc = _run_script()
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "EXPORT_TIMEOUT_001 pass " in proc.stdout

        with lcm_path.open("a", encoding="utf-8") as fp:
            fp.write("script_max_runtime = 0.1\n")
        proc = _run_script()
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "EXPORT_TIMEOUT_001 fail " in proc.stdout
        result_lines = (out_dir / "TestLog" / "result.txt").read_text(encoding="utf-8").splitlines()
        assert result_lines[-1].startswith("EXPORT_TIMEOUT_001 fail ")
        run_logs = list((out_dir / "TestLog" / "runs").glob("*/run.log"))
        assert any("case exceeded timeout 0.1s" in p.read_text(encoding="utf-8")
                   for p in run_logs)
    finally:
        assert thread.is_alive() or not thread.is_alive()


def test_export_excel_from_project_with_form(tmp_path: Path) -> None:
    proj_root = tmp_path / "proj2"
    project = _build_project(proj_root)
    reg = project.load_cases()
    out = tmp_path / "cases.xlsx"
    export_excel(reg.cases, out, project=project)
    from swarmtest.export import read_xlsx_rows
    rows = read_xlsx_rows(out)
    assert rows[0]["用例_编号"] == "EXPORT_SMOKE_001"
    assert rows[0]["用例_测试环境类型"] == "SIM"
