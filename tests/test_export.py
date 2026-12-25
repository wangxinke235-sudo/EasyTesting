"""Tests for Excel + standalone Python case export."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from swarmtest.export import (  # noqa: E402
    FORM_HEADERS, case_row, export_excel, export_python, form_index,
    read_xlsx_rows, write_xlsx,
)
from swarmtest.framework.project import Project  # noqa: E402
from swarmtest.web.server import AgentService, _make_handler  # noqa: E402

VENV_PY = Path(sys.executable)
IFORM_HEADERS = list(FORM_HEADERS)


class _DummyCase:
    """Stands in for a loaded TestCase subclass without executing case code."""
    name = "AMU_001"
    title = "AMU 计数读取"
    description = "读取 AMU 计数并检查非零"
    category = "能效/原型验证/性能"
    tags = ()
    timeout = 120
    preconditions = "目标环境已启动"
    steps = ("1、读取 AMU 计数", "2、校验非零")
    success_criteria = ("【check1】AMU 计数非零",)


def _write_form_json(proj_root: Path) -> None:
    (proj_root / "forms").mkdir(parents=True, exist_ok=True)
    (proj_root / "forms" / "case_form.json").write_text(json.dumps([
        {"id": "AMU_001", "name": "AMU 计数读取", "path": ["能效", "原型验证", "性能"],
         "feature": "性能", "feature_code": "FT-9", "env": "FPGA",
         "desc": "表单设计描述", "pre": "表单预置条件",
         "steps": "1、表单步骤", "expect": "【check1】表单预期",
         "level": "P1", "auto_type": "TRUE", "tp": "TP-7", "ver": "V100R001", "owner": "张三"},
    ], ensure_ascii=False), encoding="utf-8")


def test_roundtrip_xlsx_writer_and_reader(tmp_path: Path) -> None:
    rows = [["a<1&2", "line1\nline2", ""], ["x", "y", "z"]]
    out = tmp_path / "out" / "t.xlsx"
    write_xlsx(out, ["h1", "h2", "h3"], rows)
    with zipfile.ZipFile(out) as zf:
        assert "xl/worksheets/sheet1.xml" in zf.namelist()
    back = read_xlsx_rows(out)
    assert back[0] == {"h1": "a<1&2", "h2": "line1\nline2", "h3": ""}
    assert back[1] == {"h1": "x", "h2": "y", "h3": "z"}


def test_form_index_reads_uploaded_xlsx() -> None:
    p = Path("/home/y30064459/.paseo/uploads/upload_fc23a625-150b-4a67-bc8a-78afc14813b2/TestCase_Export_20261223095456.xlsx")
    if not p.is_file():
        pytest.skip("uploaded form xlsx not available")
    rows = form_index(p)
    assert "PERF_001" in rows
    row = rows["PERF_001"]
    assert row["用例_名称"] == "AVSBUS查询时延"
    assert row["用例_测试环境组网"] == "FPGA"
    assert row["用例_自动化类型(原型)"] == "TRUE"
    assert row["用例_逻辑用例责任人"] == "杨震宇"
    # 21 canonical columns, uploaded workbook had 452 unique case ids
    assert all(h in row for h in IFORM_HEADERS)


def test_export_excel_merges_form_row_case_and_meta(tmp_path: Path) -> None:
    proj_root = tmp_path / "proj"
    proj_root.mkdir()
    _write_form_json(proj_root)
    project = Project(name="demo", root=proj_root)
    out = tmp_path / "cases.xlsx"
    export_excel([_DummyCase], out, project=project)
    back = read_xlsx_rows(out)
    assert len(back) == 1
    row = back[0]
    assert row["用例_编号"] == "AMU_001"
    assert row["用例_名称"] == "AMU 计数读取"
    # form values win over case attrs; missing form values fall back to case attrs
    assert row["用例_预置条件"] == "表单预置条件"
    assert row["用例_测试环境组网"] == "FPGA"
    assert row["用例_测试环境类型"] == "FPGA"
    assert row["用例_测试点"] == "TP-7"
    assert row["用例_所属版本"] == "V100R001"
    assert row["用例_逻辑用例责任人"] == "张三"
    assert row["用例_自动化脚本/路径"]


def test_export_excel_falls_back_to_case_attrs_without_form(tmp_path: Path) -> None:
    proj_root = tmp_path / "proj"
    proj_root.mkdir()
    project = Project(name="demo", root=proj_root)
    out = tmp_path / "cases.xlsx"
    export_excel([_DummyCase], out, project=project)
    back = read_xlsx_rows(out)
    row = back[0]
    assert row["用例_编号"] == "AMU_001"
    assert row["用例_设计描述"] == "读取 AMU 计数并检查非零"
    assert row["用例_预置条件"] == "目标环境已启动"
    assert row["用例_测试步骤"].startswith("1、读取 AMU 计数")
    assert row["用例_预期结果"] == "【check1】AMU 计数非零"


def _web_server(tmp_path: Path):
    from swarmtest.framework.config import PlatformConfig, TargetConfig
    from swarmtest.framework.project import CaseRegistry
    proj_root = tmp_path / "proj"
    proj_root.mkdir()
    _write_form_json(proj_root)
    project = Project(name="demo", root=proj_root)

    import swarmtest.framework.project as proj_mod
    orig_load = proj_mod.load_project
    proj_mod.load_project = lambda *a, **k: project

    reg = CaseRegistry(cases=[_DummyCase], by_name={"AMU_001": _DummyCase})
    cfg = PlatformConfig(
        dut_id="SIM-TEST",
        targets={"ipu": TargetConfig(name="ipu", conn={"host": "127.0.0.1", "port": 2323},
                                     idle_resp="Huawei LiteOS #")},
    )
    service = AgentService(cfg, data_dir=tmp_path / "var", registry=reg)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(service))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}", httpd, proj_mod, orig_load


def test_web_export_endpoints(tmp_path: Path) -> None:
    import requests
    base, httpd, proj_mod, orig_load = _web_server(tmp_path)
    s = requests.Session()
    s.trust_env = False
    try:
        r = s.get(f"{base}/api/export/excel", timeout=5)
        assert r.status_code == 200
        assert r.headers["Content-Disposition"].endswith('.xlsx"')
        out = tmp_path / "web.xlsx"
        out.write_bytes(r.content)
        back = read_xlsx_rows(out)
        assert [row["用例_编号"] for row in back] == ["AMU_001"]

        r2 = s.get(f"{base}/api/export/python?cases=AMU_001", timeout=5)
        assert r2.status_code == 200
        assert r2.headers["Content-Disposition"].endswith('.zip"')
        import io as _io
        import zipfile as _zip
        zf = _zip.ZipFile(_io.BytesIO(r2.content))
        names = zf.namelist()
        case_prefix = "TestScript/能效/原型验证/性能/AMU_001/"
        assert case_prefix + "script.py" in names
        assert case_prefix + "testcase_config.py" in names
        assert "TestScript/swarmtest_runtime.py" in names
        assert "TestScript/swarmtest_utils.py" in names
        assert "_EXPORTED_COMPAT_SOURCE" in zf.read("TestScript/swarmtest_runtime.py").decode("utf-8")
        cfg: dict[str, object] = {}
        exec(zf.read(case_prefix + "testcase_config.py").decode("utf-8"), cfg)
        assert cfg["testcase_number"] == ["AMU_001"]
        assert cfg["testcase_name"] == "AMU 计数读取"
        assert cfg["testcase_feature"] == "性能"
        zf.close()

        r3 = s.get(f"{base}/api/export/excel?cases=NOPE_999", timeout=5)
        assert r3.status_code == 404
    finally:
        httpd.shutdown()
        proj_mod.load_project = orig_load
