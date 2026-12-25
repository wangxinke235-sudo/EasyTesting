"""Regression tests for the simulator-backed framework path."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from swarmtest.cases.base import ShellCase  # noqa: E402
from swarmtest.framework.config import PlatformConfig, TargetConfig  # noqa: E402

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

from swarmtest.framework import engine as engine_mod  # noqa: E402
from swarmtest.sim.server import SimServer  # noqa: E402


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
        from swarmtest.framework.case import TestContext, StepLogger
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


@pytest.mark.asyncio
async def test_firmware_fault_injection_breaks_register_readback(tmp_path: Path) -> None:
    """Field-stuck fault emulates a firmware bug: command OK but register stale."""
    from swarmtest.sim.state import PPU_CPU_ATS_BASE

    cfg = PlatformConfig(
        sim={"autostart": True, "port": 0},
        targets={"ipu": TargetConfig(
            name="ipu",
            conn={"host": "127.0.0.1", "port": 0, "connect_minwait": 0.1},
            idle_resp="Huawei LiteOS #",
            send_chunk_size=64,
            read_timeout=0.3,
            hang_timeout=30,
        )},
    )
    faults = [{"kind": "field_stuck", "offset": "0x3300", "mask": "0xfff", "value": "1600"}]
    sim = SimServer(port=0, faults=faults)
    await sim.start()
    try:
        cfg.targets["ipu"].conn.update({"host": "127.0.0.1", "port": sim.port})
        addr = PPU_CPU_ATS_BASE + 0x3300

        class RegStaleCase(ShellCase):
            name = "TEST_FW_BUG_001"
            timeout = 20

            async def run(self) -> None:
                body = await self.cmd("dfs acg3 0 2000")
                self.check("cmd ok", any("PrvPpuFreqSet OK" in l for l in body))
                md = await self.cmd(f"md .4 0x{addr:x} 0x4")
                reg = -1
                for line in md:
                    if ": 0x" in line:
                        reg = int(line.split(": 0x", 1)[1].split()[0], 16)
                        break
                self.check("reg freq_cfg 2000", (reg & 0xFFF) == 2000,
                           expected=2000, actual=reg & 0xFFF if reg >= 0 else -1)

        engine = engine_mod.TestEngine(cfg, tmp_path / "runs")
        try:
            result = await engine.run_case(RegStaleCase)
        finally:
            engine.close()
        assert result.status == "failed"
        assert result.checks["passed"] == 1 and result.checks["total"] == 2
    finally:
        await sim.stop()


def test_firmware_sim_new_power_cases_support() -> None:
    """Cover the simulator hooks added for newly ported 1650L power cases."""
    from swarmtest.sim.server import FirmwareSim

    sim = FirmwareSim()
    assert sim.handle("pcu test tsensorPartEn cpu 0 1") == ["Success"]
    assert sim.handle("pcu test tsensorPartEn sram 0 1") == ["Success"]
    assert sim.handle("send 1 switch_sec_shell") == []
    assert sim.handle("md .4 0x069e7000 0x4") == ["0x69e7000: 0x00000000 |....|"]
    assert sim.handle("dvs broadcast 1000") == []
    assert sim.handle("md .4 0x069e7000 0x4") == ["0x69e7000: 0x00000001 |....|"]
