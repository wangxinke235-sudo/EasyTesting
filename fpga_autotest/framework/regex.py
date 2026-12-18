"""Regexes shared by parsers and checks (mirror firmware formats)."""
import re

# md .4 output: `0x<addr>: 0x........ 0x........ ... |text|`
MD_LINE_RE = re.compile(
    r"^\s*(?P<addr>0x[0-9a-fA-F]+):\s+(?P<values>(?:0x[0-9a-fA-F]+\s*)+)\|.*\|\s*$"
)
MD_VALUE_RE = re.compile(r"0x[0-9a-fA-F]+")

# dfs acg3 state line
DFS_STATE_RE = re.compile(
    r"Acg3DfsState (?P<status>OK|ERR), coreId:(?P<coreId>\d+), dfsDoneFlag:(?P<dfsDoneFlag>\d+), "
    r"dfsConflictFlag:(?P<dfsConflictFlag>\d+), acg2PwrConflict:(?P<acg2PwrConflict>\d+), "
    r"acg2Timeout:(?P<acg2Timeout>\d+)"
)
DFS_FREQ_RE = re.compile(
    r"PrvPpuFreqSet (?P<status>OK|ERR), coreId:(?P<coreId>\d+), freq:(?P<freq>\d+), "
    r"curAcg2FreqCfg:(?P<curAcg2FreqCfg>\d+), lpcCrgDivDone:(?P<lpcCrgDivDone>\d+), "
    r"curFreqCfg:(?P<curFreqCfg>\d+)"
)
DFS_DIV_RE = re.compile(
    r"PrvPpuFreqDiv (?P<status>OK|ERR), coreId:(?P<coreId>\d+), freq:(?P<freq>\d+), "
    r"lpcCrgDivDone:(?P<lpcCrgDivDone>\d+), curFreqCfg:(?P<curFreqCfg>\d+)"
)
CPPC_RE = re.compile(
    r"CppcRW_Test (?P<status>OK|ERR), coreId:(?P<coreId>\d+), ppuCppcId:(?P<ppuCppcId>\d+), "
    r"osCppcValue:(?P<value>0x[0-9a-fA-F]+)"
)

# `cur_freq`: `core %u freq is %u`
CUR_FREQ_RE = re.compile(r"core (?P<core>\d+) freq is (?P<freq>\d+)")
# `dpm_pwr`: `pcu%u dpm pwr is %u`
DPM_PWR_RE = re.compile(r"pcu(?P<pcu>\d+) dpm pwr is (?P<pwr>\d+)")
# `temp tempall core`: `core sensor %u temp is (-?%u.%u)`
TEMP_CORE_RE = re.compile(r"core sensor (?P<id>\d+) temp is (?P<temp>-?\d+\.\d+)")
# `temp dumpall core`: ` ppu%u remote%u temp is %u.%u`
TEMP_RAW_RE = re.compile(r"ppu(?P<ppu>\d+) remote(?P<remote>\d+) temp is (?P<temp>-?\d+\.\d+)")
# `temp max_history`: `<NAME> Atemp/Dtemp: ...`
TEMP_HIST_RE = re.compile(r"(?P<name>[A-Z_]+) (?P<kind>A|D)temp: (?P<temp>-?\d+\.\d+)")
# `amu read datamem`: ` ppu%u index%u amu is 0x...`
AMU_DATAMEM_RE = re.compile(
    r"ppu(?P<ppu>\d+) index(?P<index>\d+) amu is (?P<value>0x[0-9a-fA-F]+)"
)
# `amu read ppu`: `AMU<N> :   0x........;`
AMU_PPU_RE = re.compile(r"AMU(?P<idx>\d+)\s*:\s*(?P<value>0x[0-9a-fA-F]+);")

# `ppu dfx cpu`: `PPU0(0x40100000) DFX:`
PPU_DFX_HDR_RE = re.compile(r"PPU(?P<id>\d+)\((?P<addr>0x[0-9a-fA-F]+)\) DFX:")
PCU_DFX_HDR_RE = re.compile(r"PCU(?P<id>\d+)\((?P<addr>0x[0-9a-fA-F]+)\) DFX:")
DFX_FIELD_RE = re.compile(r"(?P<field>[A-Z0-9_>]+):\s*(?P<value>0x[0-9a-fA-F]+|\d+)")

# `md .4` default
MD_WIDTH_RE = re.compile(r"^\.(?P<width>\d+)$")
