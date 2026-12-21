"""Regression tests for the simulator-backed framework path."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fpga_autotest.cases.base import ShellCase  # noqa: E402
from fpga_autotest.framework.config import PlatformConfig, TargetConfig  # noqa: E402

_CFG = PlatformConfig(
    sim={"autostart": True, "port": 0},
    targets={"ipu": TargetConfig(
        name="ipu",
        conn={"host": "127.0.0.1", "port": 2323, "connect_minwait": 0.1},
        idle_resp="Huawei LiteOS #",
        send_chunk_size=64,
        read_timeout=0.3,
        hang_timeout=30,
    )},
)


class DfsPerCoreTest(ShellCase):
    name = "TEST_DFS_001"
    title = "local fixture DFS case"
    tags = ("dfs",)
    timeout = 30

    async def run(self) -> None:
        body = await self.cmd("dfs acg3 0 2000")
        line = next((l for l in body if "PrvPpuFreqSet" in l), "")
        self.check("dfs acg3 returns OK", "PrvPpuFreqSet OK" in line,
                   expected="PrvPpuFreqSet OK", actual=line)
        body = await self.cmd("cur_freq")
        freq = next((l for l in body if "core 0 freq is" in l), "")
        self.check("cur_freq reads back 2000", "core 0 freq is 2000" in freq,
                   expected="core 0 freq is 2000", actual=freq)

from fpga_autotest.framework import engine as engine_mod  # noqa: E402
from fpga_autotest.sim.server import SimServer  # noqa: E402


@pytest.mark.asyncio
async def test_long_reply_not_truncated(tmp_path: Path) -> None:
    """192-line reply must not lose a line to CRLF chunk boundaries."""
    cfg = _CFG
    async with SimServer(port=0) as srv:
        tc = cfg.targets["ipu"]
        tc.conn.update({"host": "127.0.0.1", "port": srv.port, "connect_minwait": 0.1})
        tc.read_timeout = 0.3
        tc.send_chunk_size = 64
        engine = engine_mod.TestEngine(cfg, tmp_path / "runs")
        ctx = None
        from fpga_autotest.framework.case import TestContext, StepLogger
        log = StepLogger(tmp_path / "run.log")
        ctx = TestContext(config=cfg, case_name="smoke", run_dir=tmp_path, logger=log)
        tm = await ctx.target("ipu")
        tm.set_idle_resp("Huawei LiteOS #")
        assert await tm.is_ready(timeout=5)
        lines = await tm.run_command("temp dumpall core", timeout=10)
        assert sum(1 for l in lines if " temp is " in l) == 192
        await ctx.close_targets()
        log.close()
        engine.close()


@pytest.mark.asyncio
async def test_dfs_case_passes_against_simulator(tmp_path: Path) -> None:
    cfg = _CFG
    async with SimServer(port=0) as srv:
        tc = cfg.targets["ipu"]
        tc.conn.update({"host": "127.0.0.1", "port": srv.port, "connect_minwait": 0.1})
        tc.read_timeout = 0.3
        tc.send_chunk_size = 64
        engine = engine_mod.TestEngine(cfg, tmp_path / "runs")
        try:
            result = await engine.run_case(DfsPerCoreTest)
        finally:
            engine.close()
        assert result.status == "passed", result.error
        assert result.checks["failed"] == 0
