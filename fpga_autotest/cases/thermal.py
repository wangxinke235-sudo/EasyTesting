"""Thermal, DPM, UFS, pmc_stat, press and miscellaneous cases."""
from __future__ import annotations

import re

from .base import IpuCase


class ThermalReadTest(IpuCase):
    name = "THERMAL_READ_001"
    title = "thermal read ppu 传感器数据输出校验"
    tags = ("thermal",)

    async def run(self) -> None:
        body = await self.cmd("thermal read ppu", timeout=30)
        headers = [l for l in body if l.startswith("PPU_TOP(")]
        local = [l for l in body if l.startswith("Local Data:")]
        remote = [l for l in body if l.startswith("Remote ")]
        self.check(
            "thermal read ppu reports 8 PPUs with local+remote channels",
            len(headers) == 8 and len(local) == 8 and len(remote) == 8 * 7,
            expected="8 headers, 8 local, 56 remote",
            actual=f"{len(headers)} headers, {len(local)} local, {len(remote)} remote",
        )
        todo = await self.cmd("thermal read datamem")
        self.check(
            "thermal read datamem reports firmware TODO stub",
            any("todo" in l.lower() for l in todo),
            expected="todo",
            actual=todo[:2],
        )


class DpmInitTest(IpuCase):
    name = "DPM_INIT_001"
    title = "dpm init 配置初始化输出校验"
    tags = ("dpm",)

    async def run(self) -> None:
        body = await self.cmd("dpm init")
        joined = "\n".join(body)
        for marker in ("StaPwrInit OK", "DynPwrInit OK", "DpmCfgInit OK"):
            self.check(
                f"dpm init prints {marker}",
                marker in joined,
                expected=marker,
                actual=joined,
            )


class DpmScaleReadbackTest(IpuCase):
    name = "DPM_SCALE_001"
    title = "dpm sta scale / dyn scale / dyn param 写入 + md 寄存器回读"
    tags = ("dpm",)

    async def run(self) -> None:
        base = 0x04000000 + 0x03C00000
        await self.cmd("dpm sta scale 0 0x12345 0x678")
        md = await self.cmd(f"md .4 0x{base + 0x681C:x} 0x4")
        words = _parse(md)
        v = words[0] if words else 0
        self.check(
            "STA_REF_CFG ref=0x12345 offset=0x678",
            (v & 0xFFFFF) == 0x12345 and ((v >> 20) & 0xFFF) == 0x678,
            expected=(hex(0x12345), hex(0x678)),
            actual=(hex(v & 0xFFFFF), hex((v >> 20) & 0xFFF)),
        )
        await self.cmd("dpm dyn scale 0 0x4 0x2")
        md = await self.cmd(f"md .4 0x{base + 0x6808:x} 0x4")
        v = (_parse(md) or [0])[0]
        self.check(
            "DYN_COEFF_CFG scale=4 shift=2",
            (v & 0xFF) == 4 and ((v >> 8) & 0x7) == 2,
            expected=(4, 2),
            actual=(v & 0xFF, (v >> 8) & 0x7),
        )
        # 1650L pwr/clr are empty #if branches -> no output, must not error
        for cmd in ("dpm sta pwr 0", "dpm sta clr 0", "dpm dyn pwr 0", "dpm dyn totalpwr 0"):
            body = await self.cmd(cmd)
            self.check(
                f"{cmd} no error on 1650L",
                not any("ERR" in l for l in body),
                expected="no output/error",
                actual=body[:2],
            )


class UfsFreqTest(IpuCase):
    name = "UFS_FREQ_001"
    title = "ufs 0/1 uncore 频率读取与切换 (1650L 无 SRAM die 需确认行为)"
    tags = ("ufs", "dvfs")

    async def run(self) -> None:
        body = await self.cmd("ufs 0")
        cur = next((l for l in body if "cur uncore freq" in l), "")
        self.check(
            "ufs 0 prints current uncore freq",
            bool(cur),
            expected="cur uncore freq: <n>",
            actual=body,
        )
        body = await self.cmd("ufs 1 2000")
        self.check(
            "ufs 1 2000 accepted or reports input err",
            any(("old:" in l or "input err" in l or "not support" in l) for l in body),
            expected="old:.., desired:2000",
            actual=body,
        )
        body = await self.cmd("ufs 1 100")
        self.check(
            "ufs 1 out-of-range rejected",
            any("input err" in l for l in body),
            expected="input err, only support 0.4G - 2.35G",
            actual=body,
        )


class PmcStatTest(IpuCase):
    name = "PMC_STAT_001"
    title = "pmc_stat dump 计时统计输出校验"
    tags = ("pmc",)

    async def run(self) -> None:
        body = await self.cmd("pmc_stat", timeout=30)
        joined = "\n".join(body)
        self.check(
            "pmc_stat prints total time and all stage timings",
            "finish pmcdata dump statistic" in joined and "temp top ppu:" in joined
            and "amu:" in joined,
            expected="statistic block",
            actual=body[:3],
        )


class PmcScanTest(IpuCase):
    name = "PMC_SCAN_001"
    title = "pmc_scan 各模式与 dfs/io_warn_cnt 在 1650L 上的行为"
    tags = ("pmc",)

    async def run(self) -> None:
        body = await self.cmd("pmc_scan 1", timeout=30)
        self.check(
            "pmc_scan 1 prints total dump time",
            any("dump all memdata" in l for l in body),
            expected="pmcdata_scan_all, dump all memdata with ... ns!",
            actual=body[:3],
        )
        body = await self.cmd("pmc_scan dfs")
        self.check(
            "pmc_scan dfs returns no output on 1650L (no PMC_HARDLOGIC block)",
            body == [],
            expected=[],
            actual=body,
        )
        body = await self.cmd("pmc_scan -h")
        self.check(
            "pmc_scan -h prints usage",
            any("usage:" in l for l in body),
            expected="usage: ...",
            actual=body[:2],
        )


class CocopressTest(IpuCase):
    name = "COCO_PRESS_001"
    title = "coco_press showErr / check / 非法参数用法提示"
    tags = ("press",)

    async def run(self) -> None:
        body = await self.cmd("coco_press showErr")
        joined = "\n".join(body)
        self.check(
            "coco_press showErr prints 4 error counters",
            all(k in joined for k in ("coreDivErr", "uncoreDivErr", "ppuAssertErr", "rasErr")),
            expected="4 error counters",
            actual=body,
        )
        body = await self.cmd("coco_press bogus")
        self.check(
            "coco_press bogus prints usage",
            any("Usage:" in l for l in body),
            expected="Usage:",
            actual=body[:2],
        )


class X2StreamTest(IpuCase):
    name = "X2STREAM_001"
    title = "x2stream_test cmp ASMB/ConfigBus 寄存器读对比"
    tags = ("x2stream",)

    async def run(self) -> None:
        body = await self.cmd("x2stream_test cmp", timeout=60)
        joined = "\n".join(body)
        self.check(
            "x2stream_test cmp reports Test SUCCESS with no failure",
            "Test SUCCESS!" in joined and "fail" not in joined.lower(),
            expected="Test SUCCESS!",
            actual=body[-4:],
        )


class UfsUncoreTest(IpuCase):
    name = "UFS_INVALID_001"
    title = "ufs 非法命令字/缺参处理"
    tags = ("ufs",)

    async def run(self) -> None:
        body = await self.cmd("ufs 1")
        self.check(
            "ufs 1 without freq prints cmd err",
            any("cmd err" in l for l in body),
            expected="cmd err",
            actual=body,
        )


def _parse(lines: list[str]) -> list[int]:
    vals = []
    for line in lines:
        if not re.match(r"^\s*0x[0-9a-fA-F]+:\s", line):
            continue
        for tok in re.findall(r"0x[0-9a-fA-F]+", line.split("|")[0])[1:]:
            vals.append(int(tok, 16))
    return vals
