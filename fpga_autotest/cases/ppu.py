"""PPU DFX, AMU, DIDT, alert, register R/W cases for 1650L_1920."""
from __future__ import annotations

import re

from .base import IpuCase

AMU_DMEM_RE = re.compile(r"ppu(\d+) index(\d+) amu is 0x([0-9a-fA-F]+)")
DFX_LINE_RE = re.compile(r"^([A-Z0-9_>]+):\s*0x([0-9a-fA-F]+)")
DFX_HDR_RE = re.compile(r"^PPU(\d+)\(0x([0-9a-fA-F]+)\) DFX:")
DIDT_OK_RE = re.compile(r"PmcDidtSet OK, coreId:(\d+)")
CPPC_VAL0 = 0x04000000 + 0x03C00000


def _parse_md_words(lines: list[str]) -> list[int]:
    vals: list[int] = []
    for line in lines:
        if not re.match(r"^\s*0x[0-9a-fA-F]+:\s", line):
            continue
        for tok in re.findall(r"0x[0-9a-fA-F]+", line.split("|")[0])[1:]:
            vals.append(int(tok, 16))
    return vals


class AmuReadPpuTest(IpuCase):
    name = "AMU_READ_001"
    title = "amu read ppu / amu read datamem 全核回读 + ctrl 使能"
    tags = ("amu",)

    async def run(self) -> None:
        body = await self.cmd("amu read ppu", timeout=30)
        amu_lines = [l for l in body if l.startswith("AMU") and ":" in l]
        headers = [l for l in body if l.startswith("PPU_TOP(")]
        self.check(
            "amu read ppu reports 8 cores x 8 rows (AMU0..AMU15)",
            len(headers) == 8 and len(amu_lines) == 8 * 8,
            expected="8 headers, 64 AMU rows",
            actual=f"{len(headers)} headers, {len(amu_lines)} rows",
        )
        # ctrl off/on and check readback still works
        await self.cmd("amu ctrl all 1")
        await self.cmd("amu ctrl all 0")
        await self.cmd("amu ctrl all 1")
        dmem = await self.cmd("amu read datamem", timeout=30)
        rows = [m for m in (AMU_DMEM_RE.search(l) for l in dmem) if m]
        self.check(
            "amu read datamem reports 48 PPU x 16 indexes",
            len(rows) == 48 * 16,
            expected=48 * 16,
            actual=len(rows),
        )
        core0 = [int(m.group(3), 16) for m in rows if int(m.group(1)) == 0]
        self.check(
            "core0 datamem AMU values non-zero after ctrl enable",
            bool(core0) and any(v != 0 for v in core0),
            expected="any non-zero",
            actual=core0[:4],
        )


class PpuDfxTest(IpuCase):
    name = "PPU_DFX_001"
    title = "ppu dfx cpu 全核 DFX 输出解析与关键字段检查"
    tags = ("ppu", "dfx")

    async def run(self) -> None:
        body = await self.cmd("ppu dfx cpu", timeout=30)
        headers = [DFX_HDR_RE.search(l) for l in body]
        headers = [m for m in headers if m]
        self.check(
            "ppu dfx cpu reports 8 cores",
            len(headers) == 8,
            expected=8,
            actual=len(headers),
        )
        fields = {}
        for line in body:
            m = DFX_LINE_RE.match(line)
            if m:
                fields.setdefault(m.group(1), []).append(int(m.group(2), 16))
        required = [
            "TOP_PPU_CORE_PCH_PEEK", "TOP_PPU_CORE_PCH_FSM", "TOP_PPU_PCSM_ST",
            "TOP_PPU_CRG_DIV_SET1", "TOP_PPU_SW_DFS_DONE", "TOP_PPU_FREQ_CNT",
            "TOP_PPU_CUR_FREQ_CFG", "TOP_PPU_DFX_SYS_STATUS", "TOP_PPU_SEND_STATUS",
        ]
        missing = [f for f in required if f not in fields]
        self.check(
            "ppu dfx cpu includes all key DFX fields",
            not missing,
            expected=required,
            actual=missing or "all present",
        )
        # per-core CUR_FREQ_CFG should reflect real freq after DFS
        await self.cmd("dfs acg3 0 2200")
        body2 = await self.cmd("ppu dfx cpu 0")
        cf = next((DFX_LINE_RE.match(l) for l in body2 if l.startswith("TOP_PPU_CUR_FREQ_CFG")), None)
        val = int(cf.group(2), 16) & 0xFFF if cf else -1
        self.check(
            "ppu dfx cpu 0 CUR_FREQ_CFG matches 2200 after DFS",
            abs(val - 2200) < 25,
            expected=2200,
            actual=val,
        )


class PpuPwrModeEnTest(IpuCase):
    name = "PPU_PWRMODE_001"
    title = "ppu pwrModeEn 命令执行与 DFX 状态稳定"
    tags = ("ppu",)

    async def run(self) -> None:
        body = await self.cmd("ppu pwrModeEn")
        self.check(
            "ppu pwrModeEn produces no error",
            not any("ERR" in l for l in body),
            expected="no ERR",
            actual=body[:3],
        )
        dfx = await self.cmd("ppu dfx cpu 0")
        self.check(
            "ppu dfx cpu 0 works after pwrModeEn",
            any(l.startswith("PPU0(") for l in dfx),
            expected="PPU0(...) DFX:",
            actual=dfx[:2],
        )


class DidtCfgTest(IpuCase):
    name = "DIDT_CFG_001"
    title = "didt cfg 单核/全核参数写入与回读 (firmware PmcDidtSet)"
    tags = ("didt",)

    async def run(self) -> None:
        vals = "0xfdb98642 0x101270 0xaf300000 0x9e0000d9 0x9d 0x0"
        body = await self.cmd(f"didt cfg 0 {vals}")
        line = next((l for l in body if "PmcDidtSet" in l), "")
        self.check(
            "didt cfg core0 reports OK",
            "PmcDidtSet OK, coreId:0" in line,
            expected="PmcDidtSet OK, coreId:0",
            actual=line,
        )
        body_all = await self.cmd(f"didt cfg all {vals}", timeout=30)
        oks = [m for m in (DIDT_OK_RE.search(l) for l in body_all) if m]
        self.check(
            "didt cfg all reports OK for all 8 cores",
            len(oks) == 8,
            expected=8,
            actual=len(oks),
        )


class AlertRegTest(IpuCase):
    name = "ALERT_CFG_001"
    title = "alert 阈值/分频寄存器写入 + md 回读校验"
    tags = ("alert",)

    async def run(self) -> None:
        core = 0
        base = CPPC_VAL0 + core * 0x10000
        # alert temp th tppu 0 0x6400 -> ANALOG_TEMP_TH + 0..4*4, threshold in bits [15:8]
        await self.cmd("alert temp th tppu 0 0x64")
        md = await self.cmd(f"md .4 0x{base + 0x1100:x} 0x14")
        words = _parse_md_words(md)
        self.check(
            "ANALOG_TEMP_TH[0..4] == 0x6400 (threshold 0x64 in bits[15:8])",
            len(words) == 5 and all(w == 0x6400 for w in words),
            expected=[0x6400] * 5,
            actual=[hex(w) for w in words],
        )
        # pwr th -> LV1=0x1300, LV0=0x1304
        await self.cmd("alert pwr th 0 0x12345678 0x1000")
        md = await self.cmd(f"md .4 0x{base + 0x1300:x} 0x8")
        words = _parse_md_words(md)
        self.check(
            "PWR_ALERT_TH_LV1/LV0 written and read back",
            words == [0x12345678, 0x1000],
            expected=[0x12345678, 0x1000],
            actual=[hex(w) for w in words],
        )
        # alert temp div / pwr div / sve div -> ALERT_DIV_SET (0x1008)
        await self.cmd("alert temp div 0 192")
        await self.cmd("alert pwr div 0 128")
        await self.cmd("alert sve div 0 256")
        md = await self.cmd(f"md .4 0x{base + 0x1008:x} 0x4")
        words = _parse_md_words(md)
        v = words[0] if words else 0
        temp_div = v & 0x1FF
        pwr_div = (v >> 9) & 0x1FF
        sve_div = (v >> 18) & 0x1FF
        self.check(
            "ALERT_DIV_SET fields match temp=0xC0 pwr=0x80 sve=0x100",
            (temp_div, pwr_div, sve_div) == (0xC0, 0x80, 0x100),
            expected=(0xC0, 0x80, 0x100),
            actual=(hex(temp_div), hex(pwr_div), hex(sve_div)),
        )


class AlertInjectTest(IpuCase):
    name = "ALERT_INJ_001"
    title = "inj alert 超温/超功耗/SVE 注入 + PPU_INT (0x5018) 回读"
    tags = ("alert", "inject")

    async def run(self) -> None:
        core = 0
        base = CPPC_VAL0 + core * 0x10000
        # inj alert tmp tppu 0 1: after fix, int_max_temp_alert (bit0) set
        await self.cmd("inj alert tmp tppu 0 1")
        md = await self.cmd(f"md .4 0x{base + 0x5018:x} 0x4")
        w = (_parse_md_words(md) or [0])[0]
        self.check(
            "inj alert tmp sets int_max_temp_alert bit0",
            bool(w & 0x1),
            expected="bit0=1",
            actual=f"0x{w:x}",
        )
        # clear by writing 0 then inject pwr
        await self.cmd(f"mfill .4 0x{base + 0x5018:x} 0x4 0x0")
        await self.cmd("inj alert pwr 0 1")
        md = await self.cmd(f"md .4 0x{base + 0x5018:x} 0x4")
        w = (_parse_md_words(md) or [0])[0]
        self.check(
            "inj alert pwr sets int_max_pwr_alert bit1",
            bool(w & 0x2),
            expected="bit1=1",
            actual=f"0x{w:x}",
        )
        await self.cmd(f"mfill .4 0x{base + 0x5018:x} 0x4 0x0")
        await self.cmd("inj alert sve 0 1")
        md = await self.cmd(f"md .4 0x{base + 0x5018:x} 0x4")
        w = (_parse_md_words(md) or [0])[0]
        self.check(
            "inj alert sve sets int_core_sve_alert bit2",
            bool(w & 0x4),
            expected="bit2=1",
            actual=f"0x{w:x}",
        )


class MdMfillTest(IpuCase):
    name = "REG_RW_001"
    title = "md/mfill 寄存器读写回读 (mfill .4 写入后 md .4 校验)"
    tags = ("reg",)

    async def run(self) -> None:
        # reserved scratch inside AXI SRAM region not touched by firmware
        addr = 0x20000000 + 0x100
        for val in (0xDEADBEEF, 0x12345678, 0xFFFFFFFF):
            await self.cmd(f"mfill .4 0x{addr:x} 0x4 0x{val:x}")
            md = await self.cmd(f"md .4 0x{addr:x} 0x4")
            words = _parse_md_words(md)
            self.check(
                f"md/mfill .4 roundtrip 0x{val:08x}",
                words == [val],
                expected=hex(val),
                actual=[hex(w) for w in words],
            )
