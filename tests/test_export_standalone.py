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
        # layout: shared runtime + utils + one script per case
        assert (out_dir / "swarmtest_runtime.py").is_file()
        assert (out_dir / "swarmtest_utils.py").is_file()
        case_script = out_dir / "EXPORT_SMOKE_001.py"
        assert case_script.is_file()
        assert "EXPORT_SMOKE_001" not in (out_dir / "swarmtest_runtime.py").read_text(encoding="utf-8")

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

        # script body is flat: no arg-parsing noise in the setup path, just config + run
        body = case_script.read_text(encoding="utf-8")
        assert "resolve_config_or_exit()" in body
        assert "asyncio.run(run_cases(CASES, ['EXPORT_SMOKE_001'], config" in body
        assert "for _name in sorted(_CASES)" not in body
        assert "if _args.list" not in body
    finally:
        # daemon thread; no clean stop needed for the test process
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
