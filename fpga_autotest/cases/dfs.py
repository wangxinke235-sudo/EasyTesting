"""DFS / CRG / CPPC cases for 1650L_1920."""
from __future__ import annotations

import re

from .base import IpuCase, parse_int_after

PPU_CPU_ATS0 = 0x04000000 + 0x03C00000
PPU_CPU_STRIDE = 0x10000
R_CUR_DIV_FREQ_CFG = 0x3300
PPU_CUR_FREQ_RE = re.compile(r"PrvPpuFreqSet (OK|ERR), coreId:(\d+), freq:(\d+), curFreqCfg:(\d+), lpcCrgDivDone:(\d+)")
DFS_STATE_RE = re.compile(
    r"Acg3DfsState (OK|ERR), coreId:(\d+), dfsDoneFlag:(\d+), dfsConflictFlag:(\d+), "
    r"acg2PwrConflict:(\d+), acg2Timeout:(\d+)"
)


class IpuBaseFreq(IpuCase):
    async def read_freqs(self) -> dict[int, int]:
        body = await self.cmd("cur_freq")
        out = {}
        for line in body:
            m = re.search(r"core (\d+) freq is (\d+)", line)
            if m:
                out[int(m.group(1))] = int(m.group(2))
        return out

    async def read_ppu_cur_freq_cfg(self, core: int) -> int:
        addr = PPU_CPU_ATS0 + core * PPU_CPU_STRIDE + R_CUR_DIV_FREQ_CFG
        body = await self.cmd(f"md .4 0x{addr:x} 0x4")
        for line in body:
            m = re.search(r"0x[0-9a-fA-F]+:\s+(0x[0-9a-fA-F]+)", line)
            if m:
                return int(m.group(1), 16)
        return -1

    async def read_dfs_state(self, core: int) -> dict[str, int] | None:
        body = await self.cmd(f"dfs acg3 state {core}")
        for line in body:
            m = DFS_STATE_RE.search(line)
            if m:
                return {
                    "ok": int(m.group(1) == "OK"),
                    "dfsDoneFlag": int(m.group(3)),
                    "dfsConflictFlag": int(m.group(4)),
                    "acg2PwrConflict": int(m.group(5)),
                    "acg2Timeout": int(m.group(6)),
                }
        return None


class DfsPerCoreTest(IpuBaseFreq):
    name = "DVFS_DFS_001"
    title = "单核 ACG3 调频 + cur_freq / PPU 寄存器回读"
    tags = ("dfs", "dvfs")

    async def run(self) -> None:
        core = int(self.ctx.options.get("core", 0))
        for freq in (2000, 1600, 2600, 1200, 3000):
            body = await self.cmd(f"dfs acg3 {core} {freq}")
            line = next((l for l in body if "PrvPpuFreqSet" in l), "")
            m = PPU_CUR_FREQ_RE.search(line)
            self.check(
                f"dfs acg3 {core} {freq} -> OK",
                bool(m and m.group(1) == "OK"),
                expected="PrvPpuFreqSet OK",
                actual=line,
            )
            if m:
                self.check(
                    f"freq readback core{core}={freq}",
                    abs(int(m.group(4)) - freq) < 25,
                    expected=freq,
                    actual=int(m.group(4)),
                    detail=f"lpcCrgDivDone={m.group(5)}",
                )
            freqs = await self.read_freqs()
            self.check(
                f"cur_freq core{core} matches {freq}",
                abs(freqs.get(core, -1) - freq) < 25,
                expected=freq,
                actual=freqs.get(core),
            )
            reg = await self.read_ppu_cur_freq_cfg(core)
            reg_freq = reg & 0xFFF if reg >= 0 else -1
            self.check(
                f"PPU CUR_DIV_FREQ_CFG core{core} matches {freq}",
                abs(reg_freq - freq) < 25,
                expected=freq,
                actual=reg_freq,
                detail=f"raw=0x{reg & 0xFFFFFFFF:x}" if reg >= 0 else "no md line",
            )


class DfsStateTest(IpuBaseFreq):
    name = "DVFS_DFS_002"
    title = "DFS 状态查询 (dfs acg3 state) + 状态位回读"
    tags = ("dfs", "dvfs")

    async def run(self) -> None:
        core = int(self.ctx.options.get("core", 0))
        await self.cmd(f"dfs acg3 {core} 2000")
        st = await self.read_dfs_state(core)
        self.check(
            "dfs acg3 state OK with no conflict/timeout",
            bool(st and st["ok"] == 1 and st["dfsConflictFlag"] == 0
                 and st["acg2PwrConflict"] == 0 and st["acg2Timeout"] == 0),
            expected={"OK": 1, "conflict": 0, "timeout": 0},
            actual=st,
        )


class DfsTraverseTest(IpuBaseFreq):
    name = "DVFS_DFS_003"
    title = "全核 ACG3 扫频 (traverse) + 各核最终频率回读"
    tags = ("dfs", "dvfs")

    async def run(self) -> None:
        lo, hi, step = 1600, 2000, 200
        body = await self.cmd(f"dfs acg3 traverse {lo} {hi} {step}", timeout=60)
        ok_lines = [l for l in body if "PrvPpuFreqSet OK" in l]
        err_lines = [l for l in body if "PrvPpuFreqSet ERR" in l]
        cores = len(self.ctx.options.get("cores", list(range(8))))
        expected_count = ((hi - lo) // step + 1) * cores
        self.check(
            "traverse reports OK for every step/core",
            len(ok_lines) == expected_count and not err_lines,
            expected=expected_count,
            actual=len(ok_lines),
            detail=f"err_lines={len(err_lines)}",
        )
        freqs = await self.read_freqs()
        self.check(
            "all cores at final traverse frequency",
            bool(freqs) and all(abs(v - hi) < 25 for v in freqs.values()),
            expected=hi,
            actual=freqs,
        )


class DfsCppcTest(IpuBaseFreq):
    name = "DVFS_CPPC_001"
    title = "CPPC 寄存器读写测试 (dfs cppc rw)"
    tags = ("dfs", "cppc")

    async def run(self) -> None:
        body = await self.cmd("dfs cppc rw", timeout=30)
        ok = [l for l in body if "CppcRW_Test OK" in l]
        err = [l for l in body if "CppcRW_Test ERR" in l]
        cores = int(self.ctx.options.get("core_count", 8))
        expected = cores * 21
        self.check(
            "all CPPC regs read back written value",
            len(ok) == expected and not err,
            expected=expected,
            actual=len(ok),
            detail=f"err={len(err)}",
        )


class DfsCrgDivTest(IpuBaseFreq):
    name = "DVFS_CRG_001"
    title = "CRG 扣脉冲分频 (dfs crg div) 与频率回读"
    tags = ("dfs", "crg")

    async def run(self) -> None:
        core = int(self.ctx.options.get("core", 0))
        await self.cmd(f"dfs acg3 {core} 2000")
        body = await self.cmd(f"dfs crg div {core} 128")
        # verify via md: lpc_crg_cpll_tar_div_sys bits [8:0] at CRG_DIV_SET1 (0x1804)
        addr = PPU_CPU_ATS0 + core * PPU_CPU_STRIDE + 0x1804
        md = await self.cmd(f"md .4 0x{addr:x} 0x4")
        val = -1
        for line in md:
            m = re.search(r"0x[0-9a-fA-F]+:\s+(0x[0-9a-fA-F]+)", line)
            if m:
                val = int(m.group(1), 16) & 0x1FF
        self.check(
            "CRG_DIV_SET1 readback == 128",
            val == 128,
            expected=128,
            actual=val,
            detail=" | ".join(body[:1]),
        )
