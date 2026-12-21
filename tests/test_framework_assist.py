"""Tests for framework capabilities: case-form ingestion, engine retries/fail-fast/steps,
and the configurable real-FPGA flash path."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fpga_autotest.framework import engine as engine_mod  # noqa: E402
from fpga_autotest.framework.case import TestCase  # noqa: E402
from fpga_autotest.framework.config import FirmwareConfig, PlatformConfig  # noqa: E402
from fpga_autotest.framework.firmware import FirmwareError, FirmwareImage, FirmwareWorkflow  # noqa: E402
from fpga_autotest.framework.form import (  # noqa: E402
    build_scripted_cases,
    load_form,
    render_plan,
)


def _minimal_config() -> PlatformConfig:
    return PlatformConfig()


# ---- case-form ingestion --------------------------------------------------

def test_form_markdown_parses_commands_and_renders_plan(tmp_path: Path) -> None:
    form = tmp_path / "form.md"
    form.write_text(
        "| id | module | title | steps | commands | expected | tags |\n"
        "| --- | --- | --- | --- | --- | --- | --- |\n"
        "| DFS_001 | DFS | 单核调频 | 调频到2000 | dfs acg3 0 2000 => PrvPpuFreqSet OK; cur_freq => re:core 0 freq | 调频成功 | dfs,dvfs |\n"
        "| DOC_001 | 功耗 | 文档项 | - | | 人工确认 | |\n",
        encoding="utf-8",
    )
    cases = load_form(form)
    assert [c.id for c in cases] == ["DFS_001", "DOC_001"]
    assert cases[0].commands[0].command == "dfs acg3 0 2000"
    assert cases[0].commands[0].expect == "PrvPpuFreqSet OK"
    assert cases[0].commands[1].expect == "re:core 0 freq"
    assert cases[0].tags == ["dfs", "dvfs"]
    assert cases[1].commands == []

    plan = render_plan(cases, module_doc="模块说明", source=str(form))
    assert "DFS_001" in plan and "模块说明" in plan and "调频成功" in plan

    scripted = build_scripted_cases(cases)
    assert [c.name for c in scripted] == ["DFS_001"]


def test_form_csv_and_yaml(tmp_path: Path) -> None:
    csv_path = tmp_path / "f.csv"
    csv_path.write_text(
        "id,title,command,expect\n"
        "T1,测试,md 0x0 => 0x00000000,ok\n",
        encoding="utf-8",
    )
    cases = load_form(csv_path)
    assert cases[0].id == "T1"
    assert cases[0].commands[0].command == "md 0x0"
    assert cases[0].commands[0].expect == "0x00000000"

    yaml_path = tmp_path / "f.yaml"
    yaml_path.write_text(
        "cases:\n"
        "  - id: Y1\n"
        "    title: yaml case\n"
        "    commands: |\n"
        "      temp dumpall core => re:temp is\n",
        encoding="utf-8",
    )
    yaml_cases = load_form(yaml_path)
    assert yaml_cases[0].id == "Y1"
    assert yaml_cases[0].commands[0].expect == "re:temp is"


# ---- engine options -------------------------------------------------------

class _FlakyCase(TestCase):
    name = "FLAKY"
    title = "fails once then passes"
    timeout = 10
    calls = 0

    async def run(self) -> None:
        type(self).calls += 1
        self.ctx.logger.step("doing work")
        self.ctx.checks.record("ok", type(self).calls >= 2)


class _AlwaysFail(TestCase):
    name = "ALWAYS_FAIL"
    title = "always fails"
    timeout = 10

    async def run(self) -> None:
        self.ctx.checks.record("bad", False)


class _SecondCase(TestCase):
    name = "SECOND"
    title = "should be skipped by fail-fast"
    timeout = 10

    async def run(self) -> None:
        self.ctx.checks.record("ok", True)


@pytest.mark.asyncio
async def test_engine_records_steps_and_retries(tmp_path: Path) -> None:
    cfg = _minimal_config()
    cfg.case_options = {"FLAKY": {"retries": 1}}
    engine = engine_mod.TestEngine(cfg, tmp_path)
    try:
        result = await engine.run_case(_FlakyCase)
    finally:
        engine.close()
    assert result.status == "passed"
    assert result.attempts == 2
    assert any("doing work" in s for s in result.steps)
    assert result.to_dict()["steps"] == result.steps
    assert (engine.run_dir / "FLAKY" / "result.json").is_file()


@pytest.mark.asyncio
async def test_engine_fail_fast_stops_run(tmp_path: Path) -> None:
    cfg = _minimal_config()
    cfg.case_options = {"fail_fast": True}
    engine = engine_mod.TestEngine(cfg, tmp_path)
    try:
        results = await engine.run_cases([_AlwaysFail, _SecondCase])
    finally:
        engine.close()
    assert [r.name for r in results] == ["ALWAYS_FAIL"]
    assert results[0].status == "failed"


# ---- real FPGA flash path -------------------------------------------------

class _FakeTarget:
    def __init__(self, replies: dict[str, list[str]]) -> None:
        self.replies = replies
        self.commands: list[str] = []

    async def run_command(self, command: str, **kwargs) -> list[str]:
        self.commands.append(command)
        return self.replies.get(command, ["NO_MATCH"])


@pytest.mark.asyncio
async def test_real_flash_ftp_load_and_readback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    image_path = tmp_path / "KP920G_IPU.bin"
    image_path.write_bytes(b"\x00" * 64)
    img = FirmwareImage(image_path, 64, "abcd1234" * 8)

    cfg = FirmwareConfig(
        load_command="loadfile {remote} {addr}",
        verify_command="crc {addr}",
        verify_expect="abcd1234abcd1234",
        load_timeout=60,
    )
    wf = FirmwareWorkflow(cfg, repo_root=tmp_path)
    uploaded: list[tuple[Path, str, dict[str, str]]] = []
    monkeypatch.setattr(
        FirmwareWorkflow, "_ftp_upload",
        staticmethod(lambda local, remote, ftp: uploaded.append((local, remote, ftp))),
    )
    target = _FakeTarget({
        "simctl info": ["simctl:command not found"],
        "loadfile /home/ftpuser/KP920G_IPU.bin 0x20000000": ["OK"],
        "crc 0x20000000": ["CRC abcd1234abcd1234"],
    })
    res = await wf.flash(target, img, ftp={"host": "10.0.0.1", "user": "u", "passwd": "p"})
    assert res["mode"] == "fpga"
    assert uploaded and uploaded[0][1] == "/home/ftpuser/KP920G_IPU.bin"
    assert res["readback"] == "CRC abcd1234abcd1234"
    assert target.commands[-2:] == [
        "loadfile /home/ftpuser/KP920G_IPU.bin 0x20000000",
        "crc 0x20000000",
    ]


@pytest.mark.asyncio
async def test_real_flash_readback_mismatch_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    image_path = tmp_path / "KP920G_IPU.bin"
    image_path.write_bytes(b"\x00" * 64)
    img = FirmwareImage(image_path, 64, "abcd1234" * 8)
    cfg = FirmwareConfig(
        load_command="loadfile {remote} {addr}",
        verify_command="crc {addr}",
        verify_expect="deadbeef",
    )
    wf = FirmwareWorkflow(cfg, repo_root=tmp_path)
    monkeypatch.setattr(FirmwareWorkflow, "_ftp_upload", staticmethod(lambda *a, **k: None))
    target = _FakeTarget({
        "simctl info": ["simctl:command not found"],
        "loadfile /home/ftpuser/KP920G_IPU.bin 0x20000000": ["OK"],
        "crc 0x20000000": ["CRC abcd1234abcd1234"],
    })
    with pytest.raises(FirmwareError, match="readback mismatch"):
        await wf.flash(target, img, ftp={"host": "10.0.0.1"})


@pytest.mark.asyncio
async def test_real_flash_requires_load_command(tmp_path: Path) -> None:
    image_path = tmp_path / "KP920G_IPU.bin"
    image_path.write_bytes(b"\x00" * 64)
    img = FirmwareImage(image_path, 64, "abcd1234" * 8)
    wf = FirmwareWorkflow(FirmwareConfig(), repo_root=tmp_path)
    target = _FakeTarget({"simctl info": ["simctl:command not found"]})
    with pytest.raises(FirmwareError, match="load_command"):
        await wf.flash(target, img, ftp={"host": "10.0.0.1"})
