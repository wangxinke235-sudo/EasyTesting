"""Regression tests for the simulator-backed framework path."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fpga_autotest.cases.dfs import DfsPerCoreTest  # noqa: E402
from fpga_autotest.framework.config import PlatformConfig  # noqa: E402
from fpga_autotest.framework import engine as engine_mod  # noqa: E402
from fpga_autotest.sim.server import SimServer  # noqa: E402


@pytest.mark.asyncio
async def test_long_reply_not_truncated(tmp_path: Path) -> None:
    """192-line reply must not lose a line to CRLF chunk boundaries."""
    cfg = PlatformConfig.load(ROOT / "configs" / "local.json")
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
    cfg = PlatformConfig.load(ROOT / "configs" / "local.json")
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
