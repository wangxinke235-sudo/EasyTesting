"""Register/memory model for the 1650L_1920 firmware simulator.

Address layout follows soc/1650L_1920/subsys_addr.h and the 1650L sections of
driver/ppu/ppu_pcu_t_reg.h, resmng/broadcast_addr, resmng/res_comm.c.
"""
from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass, field

# ---- 1650L address map (see subsys_addr.h) --------------------------------
CPUDIE0_CFGBUS = 0x04000000
CPUDIE1_CFGBUS = 0x14800000
PPU_CPU_ATS_BASE = CPUDIE0_CFGBUS + 0x03C00000           # CPUDIE_LINXCORE_PPU_S5(0,0)
PPU_CPU_STRIDE = 0x10000
PMC_CPU_BASE = 0x0A000000                                # GetPmcBase(0, PMC_CPU_Type)
PMC_CPU_PMC_REG_BASE = PMC_CPU_BASE + 0x01000000         # PMC_CPU_PMC_REG_OFFSET
PPU_CPU_ASMB_BASE = 0x7F120000                           # CPUDIE0_PMC_APB_START_S5 + CPU_PPU
PMC_CPU_APB_BASE = 0x7F020000                            # CPUDIE0_PMC_APB_START_S5
PMC_AI_GET_BASE = 0x4D020000                             # AIDIE_PMCTRL_WRAP_S5(0)
PMC_AI_PMC_REG_BASE = PMC_AI_GET_BASE + 0x01000000       # 0x4E020000
DEBUG_COM_BASE = 0x25000000                              # CPUDIE_DEBUG_COM_START_S5
DEBUG_COM_CORE_STRIDE = 0x200000
DIDT_REG_BASE = 0x160D00
TSENSOR_TOP_ATS_BASE = CPUDIE0_CFGBUS + 0x03D00000       # CPUDIE_TSENSOR_CLUSTER0_S5(0)
TSENSOR_WRAP_STRIDE = 0x10000
WDOG_BASE = 0x240000
WDOG_WCS = 0x0
WDOG_WOR0 = 0x8
WDOG_WRR = 0x10000
NUM_CORES = 8           # 1650L_1920_FPGA_defconfig: 8 good cores (0..7)
NUM_TOTAL_TOP_PPU = 48  # firmware pmcdata.h literal loop bounds
NUM_TOTAL_TOP_PCU = 48
NUM_TOTAL_TOP_BPPU = 6
PMCDATA_ADDR = 0x200000
CPPCS_PER_CORE = 21

# AVSBUS / PMBUS module bases (subsys_addr.h SUB_ADDR_*)
AVSBUS_BASES = (0x46040000, 0x46050000, 0x46060000)
PMBUS_BASE = 0x460C0000
# CPU ACG3 linear base (CPUDIE_ACG3_LINXCORE_S5(0,0)); AI die blocks are at
# AIDIE_CFGBUS_ATS_BASE_S5(0) + {0xa80000, 0xb00000, 0xb10000}.
ACG3_CPU_BASE = 0x08400000
ACG3_CPU_STRIDE = 0x10000
ACG3_AI_BASE = 0x31AA0000
ACG3_AI_CPUCLU_BASE = 0x31B20000
ACG3_AI_MISC_BASE = 0x31B30000
PPU_AI_BASE = 0x31DA0000
PPU_AI_CLUSTER_BASE = 0x31E40000
PPU_AI_STRIDE = 0x10000
PMC_AI_BASE = PMC_AI_GET_BASE
PMC_AI_PMC_REG_BASE = PMC_AI_GET_BASE + 0x01000000
R_ACG_PPU_PWRON_FLAG = 0x1818
ACG3_R_DFS_MON1 = 0x1008
ACG3_R_DFS_MON2 = 0x100C
ACG3_R_RAS_MASK = 0x1000
ACG3_R_RAS_ERR_INJECT = 0x1004
ACG3_R_RAS_STATUS_L = 0x2010
ACG3_R_REMAP_BASE = 0x0400
PMC_REG_SZ = 0x10000


# PPU register offsets (1650L section of ppu_pcu_t_reg.h)
R_PWR_MODE_DIS = 0x000C
R_DVFS_ARB_REQ = 0x0100
R_DVFS_LOCK_RLS = 0x010C
R_DVFS_ARB_ST = 0x0118
R_ACG_DYN_PD_EN = 0x020C
R_UPLOAD_EN = 0x0A00
R_PWR_UPLOAD_CNT = 0x0A08
R_AMU_UPLOAD_TIME = 0x0A0C
R_TH0_AMU0 = 0x0E20
R_TH1_AMU0 = 0x0E40
R_AMU_INFO_EN = 0x0EA4
R_ALERT_DIV_SET = 0x1008
R_ANALOG_TEMP_TH = 0x1100
R_ANALOG_TEMP_EN = 0x1200
R_PWR_ALERT_TH_LV1 = 0x1300
R_PWR_ALERT_TH_LV0 = 0x1304
R_CRG_DIV_SET1 = 0x1804
R_ACG_MODE_EN = 0x1824
R_CRG_FREQ_SET0 = 0x1918
R_CPPC0 = 0x1C00
R_CPPC11 = 0x1C3C
R_CUR_DIV_FREQ_CFG = 0x3300
R_SW_DFS_DONE = 0x3310
R_FREQ_CNT = 0x3510
R_TEMP_ANALOG_0 = 0x3700
R_CORE_AMU = 0x3900
R_POLLING_DFX = 0x3980
R_SEND_STATUS = 0x401C
R_PPU_INT = 0x5018
R_INT_ERR_INSERT_EN = 0x5500
R_sig_pwr_0 = 0x6030
R_DPM_CTRL_EN = 0x6000
R_CAPPING_STA = 0x6804
R_DYN_COEFF = 0x6808
R_STA_REF = 0x681C
R_SAFETY_RAWINT = 0x7000
R_DFX_SYS_STATUS = 0x9018

# DFX / state registers read by `ppu dfx cpu`
DFX_REG_OFFSETS = (
    0x3100, 0x3108, 0x3200, 0x3204, 0x3208, 0x320C, 0x3210, 0x3214,
    0x3314, 0x3300, 0x3510, 0x3310, 0x1000, 0x1804, 0x1008,
    0x9000, 0x9004, 0x9008, 0x900C, 0x9010, 0x9014, 0x9018, 0x401C,
)
DIDT_FIELDS = (
    "ICM_PDM_PMU_CTRL_EL1_LOW", "ICM_PDM_PMU_CTRL_EL1_HIGH",
    "ICM_PDM_SUM_ACD_EL1_LOW", "ICM_PDM_SUM_ACD_EL1_HIGH",
    "ICM_STALL_CTRL_EL3_LOW", "ICM_STALL_CTRL_EL3_HIGH",
)
DIDT_OFFSETS = {0x160D00: 0, 0x160D04: 1, 0x160D08: 2, 0x160D0C: 3, 0x160D10: 4, 0x160D14: 5}
TJ_MAX_OFFSETS = (0x9280, 0x9284, 0x9288, 0x928C, 0x9290, 0x9294, 0x9298)


def tsensor_transform(raw: int) -> tuple[int, int, bool]:
    """Mirror app/pmcdata/temp_test.c: returns (integer, decimal, negative)."""
    raw &= 0xFFFF
    if raw & 0x8000:
        v = ((~(raw & 0x7FFF)) + 1) & 0xFFFF
        return (v >> 8) & 0x7F, v & 0xFF, True
    return (raw >> 8) & 0x7F, raw & 0xFF, False


def celsius_to_raw(celsius: float) -> int:
    """Sensor encoding: sign bit 15, int[14:8], frac[7:0] (1/256 C)."""
    c = int(round(celsius * 256))
    if c < 0:
        c = -c
        return 0x8000 | (c & 0x7FFF)
    return c & 0xFFFF


@dataclass
class PpuCore:
    freq: int = 1600
    div: int = 0x100
    arb_granted: bool = False
    dfs_done: bool = True
    regs: dict[int, int] = field(default_factory=dict)
    cppc: list[int] = field(default_factory=lambda: [0] * CPPCS_PER_CORE)
    amu: list[int] = field(default_factory=lambda: [0] * 16)
    int_inject_armed: bool = False
    temp_analog: list[int | None] = field(default_factory=lambda: [None] * 16)

    def cppc_offset(self, idx: int) -> int:
        return R_CPPC0 + idx * 4 if idx < 11 else R_CPPC11 + (idx - 11) * 4

    def cppc_index(self, off: int) -> int | None:
        if R_CPPC0 <= off < R_CPPC0 + 11 * 4:
            return (off - R_CPPC0) // 4
        if R_CPPC11 <= off < R_CPPC11 + 10 * 4:
            return 11 + (off - R_CPPC11) // 4
        return None


class SimState:
    """Mutable device state; reset() recreates power-on defaults."""

    def __init__(self, *, core_count: int = NUM_CORES, seed: int = 0x1650) -> None:
        self.core_count = core_count
        self.rng = random.Random(seed)
        self.reset()

    def reset(self) -> None:
        self.avsbus_regs: dict[tuple[int, int], int] = {}
        self.pmbus_regs: dict[int, int] = {}
        self.pmc_regs: dict[int, int] = {}
        self.acg3_regs: dict[int, int] = {}
        self.ai_cores = [PpuCore(freq=1600) for _ in range(8)]
        self.ppu_ai_base = 0x31DA0000
        self.ppu_ai_cluster_base = 0x31E40000
        self.acg3_init_done: dict[int, bool] = {}
        self.dfs_monitor: list[tuple[int, int]] = []
        self.cores = [PpuCore() for _ in range(self.core_count)]
        # DPM counters / TCXO latch advance on each dpm command read
        self.dpm_tcxo = 0
        self.dpm_sta_acc = [0x1000] * self.core_count
        self.dpm_dyn_acc = [0x2000] * self.core_count
        self.dpm_totalpwr = 0x300
        self.other_regs: dict[int, int] = {}
        self.mem: dict[int, int] = {}
        self.didt: list[list[int]] = [[0] * 6 for _ in range(max(16, self.core_count))]
        self.tsensor_en: dict[int, int] = {}      # channel -> enable bitmask (default 0xFFFF)
        self.injected_temp_all: int | None = None
        self.channel_overrides: dict[tuple[int, int], int] = {}
        self.irq_insert_armed_global = False
        self.loaded_image: dict[str, object] = {}
        self.pmc_scan_times = 0
        self._amu_tick = 0
        # AP / Linux / BMC state modelled by the shared console simulator.
        self.ap_files: set[str] = set()
        self.ap_dirs: set[str] = {"/", "/test", "/opt", "/root", "/root/virt", "/usr", "/usr/lib64"}
        self.ap_cwd: str = "/"
        self.ap_cpu_online: dict[int, int] = {i: 1 for i in range(self.core_count)}
        self.lpi_disable: dict[int, int] = {1: 0, 2: 0}
        self.ap_mem: dict[int, int] = {}
        self.vm_sockets: set[int] = set()
        self.amu_event: list[str] = []
        self.amu_type: str = "default"
        self.amu_enabled: bool = True
        self.x2stream_running: bool = False
        self.wdog_starve: bool = False
        self.wdog_wcs: int = 0x1
        self.wdog_wor0: int = 0x00FFFFFF
        self.wdog_wrr_writes: int = 0
        self.core_suspended: set[int] = set()
        self.secure_mem: dict[int, int] = {}
        self.power_rails: dict[tuple[int, int], int] = {}
        self.reg32_values: dict[int, int] = {}
        self.ap_crashed: bool = False
        self.uart_dead: bool = False
        self.pcu_int_latched: bool = False
        # Optional firmware-bug emulation: PPU register offset -> (and_mask, or_mask).
        self.fault_masks: dict[int, tuple[int, int, str]] = {}
        self.fault_events: list[str] = []

    # ---- helpers ---------------------------------------------------------
    @staticmethod
    def ppu_core_for(addr: int) -> tuple[int, int] | None:
        for base in (PPU_CPU_ATS_BASE, PPU_CPU_ASMB_BASE):
            if base <= addr < base + NUM_CORES * PPU_CPU_STRIDE:
                off = addr - base
                return off // PPU_CPU_STRIDE, off % PPU_CPU_STRIDE
        if PPU_AI_BASE <= addr < PPU_AI_BASE + 8 * PPU_AI_STRIDE:
            off = addr - PPU_AI_BASE
            return off // PPU_AI_STRIDE, off % PPU_AI_STRIDE
        if PPU_AI_CLUSTER_BASE <= addr < PPU_AI_CLUSTER_BASE + PPU_AI_STRIDE:
            return 8, addr - PPU_AI_CLUSTER_BASE
        return None

    @staticmethod
    def avsbus_for(addr: int) -> tuple[int, int] | None:
        for idx, base in enumerate(AVSBUS_BASES):
            if base <= addr < base + 0x2000:
                return idx, addr - base
        return None

    @staticmethod
    def pmbus_for(addr: int) -> int | None:
        if PMBUS_BASE <= addr < PMBUS_BASE + 0x2000:
            return addr - PMBUS_BASE
        return None

    @staticmethod
    def acg3_for(addr: int) -> tuple[str, int, int] | None:
        if ACG3_CPU_BASE <= addr < ACG3_CPU_BASE + NUM_CORES * ACG3_CPU_STRIDE:
            off = addr - ACG3_CPU_BASE
            return "cpu", off // ACG3_CPU_STRIDE, off % ACG3_CPU_STRIDE
        for kind, base in (("aic", ACG3_AI_BASE), ("cpuclu", ACG3_AI_CPUCLU_BASE),
                           ("misc", ACG3_AI_MISC_BASE)):
            if base <= addr < base + 0x10000:
                return kind, 0, addr - base
        return None

    @staticmethod
    def pmc_reg_for(addr: int) -> int | None:
        for base in (PMC_CPU_PMC_REG_BASE, PMC_AI_PMC_REG_BASE):
            if base <= addr < base + PMC_REG_SZ:
                return addr - base
        return None

    @staticmethod
    def tsensor_for(addr: int) -> tuple[int, int] | None:
        if TSENSOR_TOP_ATS_BASE <= addr < TSENSOR_TOP_ATS_BASE + 4 * TSENSOR_WRAP_STRIDE:
            off = addr - TSENSOR_TOP_ATS_BASE
            return off // TSENSOR_WRAP_STRIDE, off % TSENSOR_WRAP_STRIDE
        return None

    @staticmethod
    def didt_for(addr: int) -> tuple[int, int] | None:
        if DEBUG_COM_BASE <= addr:
            off = addr - DEBUG_COM_BASE
            core = off // DEBUG_COM_CORE_STRIDE
            rem = off % DEBUG_COM_CORE_STRIDE
            if core < 16 and rem in DIDT_OFFSETS:
                return core, DIDT_OFFSETS[rem]
        return None

    @staticmethod
    def pmcdata_for(addr: int) -> int | None:
        if PMCDATA_ADDR <= addr < PMCDATA_ADDR + (17 * 1024 + 512):
            return addr - PMCDATA_ADDR
        return None

    def ai_core(self, core_id: int) -> PpuCore | None:
        return self.ai_cores[core_id] if 0 <= core_id < len(self.ai_cores) else None

    # ---- temperature -----------------------------------------------------
    def _channel_value(self, core_idx: int, ch: int) -> int:
        if not (self.tsensor_en.get(ch, 0xFFFF) & (1 << ch)):
            return celsius_to_raw(35.0)
        key = (core_idx, ch)
        if key in self.channel_overrides:
            return self.channel_overrides[key] & 0xFFFF
        for (c, _ch), val in self.channel_overrides.items():
            if c == core_idx:
                return val & 0xFFFF
        if self.injected_temp_all is not None:
            return self.injected_temp_all & 0xFFFF
        return celsius_to_raw(35.0)

    def inject_all_temp(self, raw: int) -> None:
        self.injected_temp_all = raw & 0xFFFF
        self.channel_overrides.clear()

    def inject_temp_channel(self, core_idx: int, ch: int, raw: int) -> None:
        if 0 <= core_idx < len(self.cores) and 0 <= ch < 16:
            self.channel_overrides[(core_idx, ch)] = raw & 0xFFFF

    # ---- register read/write --------------------------------------------
    def _apply_fault(self, addr: int, value: int) -> int:
        if not self.fault_masks:
            return value
        hit = self.ppu_core_for(addr)
        if hit is None or hit[1] not in self.fault_masks:
            return value
        and_mask, or_mask, _ = self.fault_masks[hit[1]]
        return (value & and_mask) | or_mask

    def read_word(self, addr: int) -> int:
        value = self._read_word_raw(addr)
        return self._apply_fault(addr, value)

    def _read_word_raw(self, addr: int) -> int:
        if addr == 0x069E7000:
            return 1 if self.pcu_int_latched else 0
        if WDOG_BASE <= addr < WDOG_BASE + 0x10004:
            off = addr - WDOG_BASE
            if off == WDOG_WCS:
                return self.wdog_wcs
            if off == WDOG_WOR0:
                return self.wdog_wor0
            if off == WDOG_WRR:
                return 0
            return 0
        hit = self.ppu_core_for(addr)
        if hit is not None:
            idx, off = hit
            cores = self.cores if idx < len(self.cores) else self.ai_cores
            if idx < len(cores):
                return self._read_ppu(cores[idx], idx, off)
            return 0
        av = self.avsbus_for(addr)
        if av is not None:
            return self._read_avsbus(av[0], av[1])
        pb = self.pmbus_for(addr)
        if pb is not None:
            return self._read_pmbus(pb)
        acg = self.acg3_for(addr)
        if acg is not None:
            return self._read_acg3(*acg)
        d = self.didt_for(addr)
        if d is not None and d[0] < len(self.didt):
            return self.didt[d[0]][d[1]]
        if self.tsensor_for(addr) is not None:
            return self.other_regs.get(addr, 0)
        pmc_off = self.pmc_reg_for(addr)
        if pmc_off is not None and pmc_off in TJ_MAX_OFFSETS:
            val = celsius_to_raw(45.0)
            if self.injected_temp_all is not None:
                val = self.injected_temp_all
            return (val << 16) | val
        if pmc_off is not None:
            return self._read_pmc_reg(pmc_off)
        pmc_off = self.pmcdata_for(addr)
        if pmc_off is not None:
            return self._read_pmcdata(pmc_off)
        return self._read_mem_word(addr)

    def _read_avsbus(self, idx: int, off: int) -> int:
        key = (idx, off)
        if key in self.avsbus_regs:
            return self.avsbus_regs[key]
        defaults = {
            0x0100: 0x4080282D, 0x0200: 0x00001414, 0x0240: 0x21,
            0x0244: 0x1, 0x0300: 0xC8, 0x0804: 0x0003003F,
            0x0814: 0x00030006, 0x0884: 0x000F0001, 0x0890: 0x0003003F,
        }
        if off in (0x0800, 0x0808, 0x0880, 0x0888, 0x0894, 0x0898):
            if idx in (0, 1):
                return self.avsbus_regs.get((idx, off), 0)
        if off in (0x080C, 0x088C, 0x089C):
            return 0
        return defaults.get(off, 0)

    def _write_avsbus(self, idx: int, off: int, val: int) -> None:
        val &= 0xFFFFFFFF
        if off in (0x080C, 0x088C, 0x089C):
            st = {0x080C: 0x0808, 0x088C: 0x0888, 0x089C: 0x0894}[off]
            cur = self.avsbus_regs.get((idx, st), 0)
            self.avsbus_regs[(idx, st)] = cur & ~val
            return
        if off == 0x0810:
            st = self.avsbus_regs.get((idx, 0x0808), 0)
            self.avsbus_regs[(idx, 0x0808)] = st | (val & 0x3FFFF)
            return
        self.avsbus_regs[(idx, off)] = val

    def _read_pmbus(self, off: int) -> int:
        if off == 0x808:
            raw = self.pmbus_regs.get(0x80C, 0)
            mask = self.pmbus_regs.get(0xA18, 0)
            return raw & ~mask
        if off == 0xA08:
            raw = self.pmbus_regs.get(0xA0C, 0)
            mask = self.pmbus_regs.get(0xA18, 0)
            return raw & ~mask
        defaults = {
            0xA00: 0x00000110, 0xA14: 0x1, 0xA1C: 0x03FFFFFF,
            0xA2C: 0x00100000, 0x830: 0x0003FFFF, 0x870: 0x7E6,
            0x87C: 1, 0x8A4: 1, 0x8B4: 1, 0x908: 0xFFFFFFFF,
            0x930: 0x7FFF,
        }
        return self.pmbus_regs.get(off, defaults.get(off, 0))

    def _write_pmbus(self, off: int, val: int) -> None:
        val &= 0xFFFFFFFF
        if off == 0xA10:
            self.pmbus_regs[0xA0C] = self.pmbus_regs.get(0xA0C, 0) & ~val
            self.pmbus_regs[0x80C] = self.pmbus_regs.get(0x80C, 0) & ~val
            return
        self.pmbus_regs[off] = val

    @staticmethod
    def _default_acg3(off: int) -> int:
        defaults = {
            0x0000: 0x00000408, 0x0004: 0x00114411, 0x0008: 0x0027F21F,
            0x000C: 0x0019F15F, 0x0010: 0x1F401F40, 0x0014: 0x44441210,
            0x0018: 0x44441210, 0x001C: 0x0027F21F, 0x0020: 0x0019F15F,
            0x002C: 0x003FF3FF, 0x0030: 0x00001003, 0x0034: 0x000F0E20,
            0x0038: 0x00001188, 0x030C: 0x20, 0x0310: 0x320,
            0x2000: 0x00162AA2, 0x03C4: 0x8000007F, 0x03C8: 0x8000007F,
            0x03CC: 0x8000007F, 0x03D4: 0x40050095, 0x03D8: 0x186A01F4,
            0x0320: 0x138801F4, 0x03A0: 0x000FF000, 0x03B8: 0xFFFFFFFF,
            0x03BC: 0xFFFFFFFF, 0x1010: 0x0000C87F,
        }
        return defaults.get(off, 0)

    def _read_acg3(self, kind: str, core: int, off: int) -> int:
        key = (kind, core, off)
        if kind == "cpu" and off == ACG3_R_DFS_MON1:
            cur, last, done = self.dfs_monitor[-1] if self.dfs_monitor else (0, 0, 0)
            en = self.acg3_regs.get(key, 0) & 1
            self.acg3_regs[key] = en
            return (done << 31) | ((cur & 0x3FF) << 11) | ((last & 0x3FF) << 1) | en
        if kind == "cpu" and off == ACG3_R_DFS_MON2:
            return 0x32 if self.dfs_monitor else 0
        if kind == "cpu" and off == ACG3_R_RAS_STATUS_L:
            return self.acg3_regs.get(key, 0)
        if off in (ACG3_R_RAS_ERR_INJECT, 0xF000):
            return self.acg3_regs.get(key, 0)
        if kind == "cpu" and off == 0x1818:
            return 1 if self.ap_cpu_online.get(core, 1) else 0
        return self.acg3_regs.get(key, self._default_acg3(off))

    def _write_acg3(self, kind: str, core: int, off: int, val: int) -> None:
        key = (kind, core, off)
        val &= 0xFFFFFFFF
        if kind == "cpu" and off == ACG3_R_RAS_STATUS_L:
            self.acg3_regs[key] = self.acg3_regs.get(key, 0) & ~val
            return
        if off == ACG3_R_RAS_ERR_INJECT:
            self.acg3_regs[key] = val
            code = val & 3
            cur = self.acg3_regs.get((kind, core, ACG3_R_RAS_STATUS_L), 0)
            if code == 0:
                self.acg3_regs[(kind, core, ACG3_R_RAS_STATUS_L)] = (0x03 << 8) | 0x23 | (0x2 << 20) | (1 << 31)
            elif code == 1:
                self.acg3_regs[(kind, core, ACG3_R_RAS_STATUS_L)] = (0x01 << 8) | 0x23 | (0x1 << 20) | (1 << 31)
            elif code == 2:
                self.acg3_regs[(kind, core, ACG3_R_RAS_STATUS_L)] = (0x02 << 8) | 0x23 | (0x1 << 20) | (1 << 31)
            elif code == 3:
                old_ierr = (cur >> 8) & 0xFF
                new_ierr = min(x for x in (old_ierr or 0x01, 0x01))
                self.acg3_regs[(kind, core, ACG3_R_RAS_STATUS_L)] = (new_ierr << 8) | 0x23 | (0x1 << 20) | (1 << 31)
            return
        self.acg3_regs[key] = val

    def _read_pmc_reg(self, off: int) -> int:
        if off in (0x5008, 0x5108, 0x5208, 0x5308):
            mask = self.pmc_regs.get(off - 8, 0)
            return self.pmc_regs.get(off, 0) & ~mask
        if off == 0x2000:
            temp = self._channel_value(0, 0)
            return ((temp & 0xFFFF) << 16) | (temp & 0xFFFF)
        if off == 0x2020:
            vals = [self._channel_value(i, 0) & 0xFFFF for i in range(min(8, len(self.cores)))]
            return (sum(vals) // max(1, len(vals))) & 0xFFFF
        if off == 0x2010:
            return self.pmc_regs.get(off, 0)
        return self.pmc_regs.get(off, 0)

    def _write_pmc_reg(self, off: int, val: int) -> None:
        val &= 0xFFFFFFFF
        if off in (0x5008, 0x5108, 0x5208, 0x5308):
            if val == 0xFFFFFFFF:
                self.pmc_regs[off] = 0
            else:
                self.pmc_regs[off] = self.pmc_regs.get(off, 0) | val
            return
        if off == 0x8204:
            # PMC_STARS_int_set: pulse source -> PMC interrupt raw status.
            if val & 1:
                self.pmc_regs[0x5008] = self.pmc_regs.get(0x5008, 0) | (1 << 6)
            if val & 2:
                self.pmc_regs[0x5008] = self.pmc_regs.get(0x5008, 0) | (1 << 7)
            return
        if off == 0x5700:
            if val & 1:
                self.pmc_regs[0x5008] = self.pmc_regs.get(0x5008, 0) | (1 << 6)
            if val & 2:
                self.pmc_regs[0x5008] = self.pmc_regs.get(0x5008, 0) | (1 << 7)
            return
        if off == 0x5804:
            self.pmc_regs[0x5804] = val
            self.pmc_regs[0x2010] = self.pmc_regs.get(0x2010, 0) | val
            return
        if off == 0x7008:
            if val:
                self.pmc_regs[0x5008] = self.pmc_regs.get(0x5008, 0) | 0x3
            return
        self.pmc_regs[off] = val

    def _read_ppu(self, core: PpuCore, idx: int, off: int) -> int:
        if off == R_CUR_DIV_FREQ_CFG:
            return (core.freq & 0xFFF) | ((core.div & 0x1FF) << 12) | (1 << 21)
        if off == R_SW_DFS_DONE:
            return 1 if core.dfs_done else 0
        if off == R_DVFS_ARB_ST:
            return 0x2 if core.arb_granted else 0x0
        if off == R_FREQ_CNT:
            return (core.freq * 10) & 0xFFFFFFFF
        if R_TEMP_ANALOG_0 <= off < R_TEMP_ANALOG_0 + 8 * 4:
            r = (off - R_TEMP_ANALOG_0) // 4
            ch0, ch1 = 2 * r, 2 * r + 1
            lo = self._channel_value(idx, ch0) if ch0 < 16 else 0
            hi = self._channel_value(idx, ch1) if ch1 < 16 else 0
            return ((hi & 0xFFFF) << 16) | (lo & 0xFFFF)
        if R_CORE_AMU <= off < R_CORE_AMU + 16 * 4:
            i = (off - R_CORE_AMU) // 4
            return core.amu[i]
        if off == R_POLLING_DFX:
            return 0
        if off == 0xF004:
            return 0x0000FFFF
        if off == 0x9008:
            return core.regs.get(off, 0)
        if off == 0x5008:
            return self._all_ints(core) & ~core.regs.get(0x5000, 0)
        if off == 0x5018:
            return core.regs.get(off, 0) & ~core.regs.get(0x5010, 0)
        if off == 0x802C:
            return core.regs.get(0x8024, 0) & ~core.regs.get(0x8028, 0)
        if off in (0x6120, 0x6900):
            delta = 0x10
            core.regs[off] = core.regs.get(off, 0) + delta
            return core.regs[off]
        if off == 0x6904:
            return (core.regs.get(0x6900, 0) >> 32) & 0xFFFFFFFF
        if off == 0x6908:
            return 0x20
        if off == 0x6124:
            return 0x40
        if off == 0x6828:
            return core.regs.get(off, 1)
        if off == 0x6830:
            return core.regs.get(off, 2)
        if off == 0x6834:
            return core.regs.get(off, 3)
        if off == R_ACG_PPU_PWRON_FLAG:
            return 1 if self.ap_cpu_online.get(idx, 1) else 0
        if off == 0x1818:
            return 1 if self.ap_cpu_online.get(idx, 1) else 0
        ci = core.cppc_index(off)
        if ci is not None:
            return core.cppc[ci]
        return core.regs.get(off, 0)

    @staticmethod
    def _all_ints(core: PpuCore) -> int:
        return (core.regs.get(0x5018, 0) | core.regs.get(0x5008, 0)
                | (core.regs.get(0x8024, 0) << 18))

    def _read_pmcdata(self, off: int) -> int:
        # TOP_PPU0_FREQ_STATE = 0x900, stride 4
        if 0x900 <= off < 0x900 + NUM_TOTAL_TOP_PPU * 4:
            i = (off - 0x900) // 4
            return self.cores[i].freq if i < len(self.cores) else 0
        # TOP_PPU0_TSENSOR = 0x00, 4 slots per PPU (8 bytes)
        if off < NUM_TOTAL_TOP_PPU * 8:
            ppu = off // 8
            slot = (off % 8) // 2
            if ppu < len(self.cores):
                ch = (slot * 2) if (off % 4) == 0 else (slot * 2 + 1)
                return self._channel_value(ppu, min(ch, 15))
            return celsius_to_raw(35.0)
        # AMU_PPU0 = 0xA80, 0x80 bytes per PPU
        if 0xA80 <= off < 0xA80 + NUM_TOTAL_TOP_PPU * 0x80:
            ppu = (off - 0xA80) // 0x80
            i = ((off - 0xA80) % 0x80) // 8
            if ppu < len(self.cores):
                return self.cores[ppu].amu[i]
            return 0
        # TOP_PCU0_TSENSOR = 0x3A80
        if 0x3A80 <= off < 0x3A80 + NUM_TOTAL_TOP_PCU * 4:
            return celsius_to_raw(35.0)
        # TOP_PCU0_DPM_PWR = 0x3CC0, 12 bytes per PCU
        if 0x3CC0 <= off < 0x3CC0 + NUM_TOTAL_TOP_PCU * 12:
            pcu = (off - 0x3CC0) // 12
            return 100 + pcu
        return 0

    def install_faults(self, faults: list[dict[str, Any]] | None) -> None:
        """Emulate firmware bugs by rewriting readback of a PPU register field.

        Supported kinds:
          - read_value {offset, value}: register always reads as `value`.
          - bit_clear {offset, bit}: status bit never gets set (firmware forgets it).
          - bit_set   {offset, bit}: status bit stuck at 1.
        """
        self.fault_masks.clear()
        self.fault_events.clear()
        for f in faults or []:
            kind = str(f.get("kind", "read_value"))
            off = int(str(f.get("offset", "0")), 0)
            if kind == "read_value":
                val = int(str(f.get("value", "0")), 0) & 0xFFFFFFFF
                self.fault_masks[off] = (0, val, f"read_value offset=0x{off:x} value=0x{val:x}")
            elif kind == "bit_clear":
                bit = int(f.get("bit", 0))
                and_mask = (~(1 << bit)) & 0xFFFFFFFF
                old = self.fault_masks.get(off, (0xFFFFFFFF, 0, ""))
                self.fault_masks[off] = (old[0] & and_mask, old[1],
                                         f"bit_clear offset=0x{off:x} bit={bit}")
            elif kind == "bit_set":
                bit = int(f.get("bit", 0))
                old = self.fault_masks.get(off, (0xFFFFFFFF, 0, ""))
                self.fault_masks[off] = (old[0], old[1] | (1 << bit),
                                         f"bit_set offset=0x{off:x} bit={bit}")
            elif kind == "field_stuck":
                # A register field always reads back as a fixed stale value.
                mask = int(str(f.get("mask", "0xffffffff")), 0) & 0xFFFFFFFF
                val = int(str(f.get("value", "0")), 0) & 0xFFFFFFFF
                old = self.fault_masks.get(off, (0xFFFFFFFF, 0, ""))
                self.fault_masks[off] = (old[0] & (~mask & 0xFFFFFFFF),
                                         (old[1] & (~mask & 0xFFFFFFFF)) | (val & mask),
                                         f"field_stuck offset=0x{off:x} mask=0x{mask:x} value=0x{val & mask:x}")
            else:
                continue
            self.fault_events.append(self.fault_masks[off][2])

    def write_word(self, addr: int, val: int) -> None:
        val &= 0xFFFFFFFF
        if WDOG_BASE <= addr < WDOG_BASE + 0x10004:
            off = addr - WDOG_BASE
            if off == WDOG_WCS:
                self.wdog_wcs = (self.wdog_wcs & ~0x1) | (val & 0x1)
                return
            if off == WDOG_WOR0:
                self.wdog_wor0 = val
                return
            if off == WDOG_WRR:
                if self.wdog_starve:
                    self.wdog_wcs = 0x1
                return
            return
        hit = self.ppu_core_for(addr)
        if hit is not None:
            idx, off = hit
            cores = self.cores if idx < len(self.cores) else self.ai_cores
            if idx < len(cores):
                self._write_ppu(cores[idx], idx, off, val)
            return
        av = self.avsbus_for(addr)
        if av is not None:
            self._write_avsbus(av[0], av[1], val)
            return
        pb = self.pmbus_for(addr)
        if pb is not None:
            self._write_pmbus(pb, val)
            return
        acg = self.acg3_for(addr)
        if acg is not None:
            self._write_acg3(*acg, val)
            return
        d = self.didt_for(addr)
        if d is not None and d[0] < len(self.didt):
            self.didt[d[0]][d[1]] = val
            return
        ts = self.tsensor_for(addr)
        if ts is not None:
            self._write_tsensor(addr, ts, val)
            return
        pmc_off = self.pmc_reg_for(addr)
        if pmc_off is not None:
            self._write_pmc_reg(pmc_off, val)
            return
        self._write_mem_word(addr, val)

    def _write_ppu(self, core: PpuCore, idx: int, off: int, val: int) -> None:
        if off == R_DVFS_ARB_REQ:
            core.arb_granted = True
            return
        if off == R_DVFS_LOCK_RLS:
            core.arb_granted = False
            return
        if off == R_CRG_FREQ_SET0:
            fbdiv = (val >> 3) & 0xFFF
            freq = fbdiv * 25
            if val & (1 << 21) and 400 <= freq <= 3000:
                core.freq = freq
                core.dfs_done = True
            core.regs[off] = val
            return
        if off == R_CRG_DIV_SET1:
            div = val & 0x1FF
            core.regs[off] = val
            if 0 <= div <= 256:
                core.div = div
                if div >= 0x20:
                    core.freq = max(400, min(3000, round(core.freq * 0x100 / div)))
            return
        if off == R_CRG_FREQ_SET0 + 0x4:  # FREQ_SET1 - not used on 1650L
            core.regs[off] = val
            return
        if off == R_INT_ERR_INSERT_EN:
            core.int_inject_armed = (val == 0x5A5AA5A5)
            return
        if off == R_PPU_INT:
            if core.int_inject_armed:
                # 1650L PPU_T_AlertThInject writes interrupt bits directly.
                core.regs[off] = val & 0xFFFFFFFF
                core.int_inject_armed = False
            else:
                core.regs[off] = core.regs.get(off, 0) & ~val
            return
        if off == 0x1024:
            # PPU_ALERT_INJECT: bit0 enable, bit1 max_temp, bit2 max_pwr, bit3 sve.
            if val & 1:
                core.regs[0x5018] = core.regs.get(0x5018, 0) | ((val >> 1) & 0x7)
            return
        if off == 0x5008:
            core.regs[0x5008] = core.regs.get(0x5008, 0) & ~val
            return
        if off == 0x7000:
            core.regs[0x7000] = core.regs.get(0x7000, 0) & ~val
            return
        if off == 0x7010:
            core.regs[0x7000] = core.regs.get(0x7000, 0) | val
            core.regs[0x7010] = core.regs.get(0x7010, 0) | val
            if val & 0x1B:
                core.regs[0x5018] = core.regs.get(0x5018, 0) | (1 << 8)
            return
        if off == 0x9024:
            core.regs[0x9200] = 0
            return
        if off == 0x8024:
            core.regs[0x8024] = val & 0xFFFFFFFF
            return
        if off == 0x8030:
            core.regs[0x8024] = core.regs.get(0x8024, 0) & ~val
            return
        if off == 0x8034:
            core.regs[0x8024] = core.regs.get(0x8024, 0) | val
            return
        if off == 0x5804:
            core.regs[0x5804] = val
            core.regs[0x8024] = core.regs.get(0x8024, 0) | val
            return
        ci = core.cppc_index(off)
        if ci is not None:
            core.cppc[ci] = val
            return
        if R_ANALOG_TEMP_EN <= off < R_ANALOG_TEMP_EN + 16 * 4:
            ch = (off - R_ANALOG_TEMP_EN) // 4
            self.tsensor_en[ch] = val & 0xFFFF
            core.regs[off] = val
            return
        if R_CORE_AMU <= off < R_CORE_AMU + 16 * 4:
            core.amu[(off - R_CORE_AMU) // 4] = val
            return
        core.regs[off] = val

    def _write_tsensor(self, addr: int, ts: tuple[int, int], val: int) -> None:
        wrap, off = ts
        self.other_regs[addr] = val
        if off != 0xA000:
            return
        raw = val & 0xFFFF
        ch_sel = (val >> 16) & 0x1F
        # 1650L TsensorTempInjV1/TsensorTempInjAllV1: program 0xA000 with raw temp
        if ch_sel == 0:
            # AllV1 / V1 ch 0: broadcast value to all PPU channels of this wrap.
            self.injected_temp_all = raw
        else:
            self.inject_temp_channel(wrap * 2, ch_sel, raw)

    def _read_mem_word(self, addr: int) -> int:
        return sum(self.mem.get(addr + i, 0) << (8 * i) for i in range(4))

    def _write_mem_word(self, addr: int, val: int) -> None:
        for i in range(4):
            self.mem[addr + i] = (val >> (8 * i)) & 0xFF

    # ---- firmware-level operations --------------------------------------
    def ppu_core(self, core_id: int) -> PpuCore | None:
        if 0 <= core_id < len(self.cores):
            return self.cores[core_id]
        return None

    def amu_tick(self) -> None:
        self._amu_tick += 1
        for i, c in enumerate(self.cores):
            for j in range(16):
                c.amu[j] = (c.amu[j] + 1 + i + j) & 0xFFFFFFFF

    def load_image(self, path: str, data: bytes | None = None) -> dict[str, object]:
        h = hashlib.sha256(data) if data is not None else hashlib.sha256(b"")
        size = len(data) if data is not None else 0
        self.loaded_image = {"path": path, "size": size, "sha256": h.hexdigest()}
        return dict(self.loaded_image)
