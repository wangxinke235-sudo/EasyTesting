"""Central registry of built-in test cases (avoids circular imports)."""
from __future__ import annotations

from typing import Type

from .base import IpuCase
from .dfs import (
    DfsCppcTest, DfsCrgDivTest, DfsPerCoreTest, DfsStateTest, DfsTraverseTest,
)
from .ppu import (
    AlertInjectTest, AlertRegTest, AmuReadPpuTest, DidtCfgTest, MdMfillTest,
    PpuDfxTest, PpuPwrModeEnTest,
)
from .temp import (
    TempInjectChannelTest, TempInjectFixedTest, TempInjectRandomTest,
    TempMaxHistoryTest, TempReadAllTest, TsensorPartEnTest,
)
from .thermal import (
    CocopressTest, DpmInitTest, DpmScaleReadbackTest, PmcScanTest, PmcStatTest,
    ThermalReadTest, UfsFreqTest, UfsUncoreTest, X2StreamTest,
)

ALL_CASES: list[Type[IpuCase]] = [
    DfsPerCoreTest, DfsStateTest, DfsTraverseTest, DfsCppcTest, DfsCrgDivTest,
    TempReadAllTest, TempInjectFixedTest, TempInjectChannelTest,
    TempInjectRandomTest, TempMaxHistoryTest, TsensorPartEnTest,
    AmuReadPpuTest, PpuDfxTest, PpuPwrModeEnTest, DidtCfgTest, AlertRegTest,
    AlertInjectTest, MdMfillTest, ThermalReadTest, DpmInitTest,
    DpmScaleReadbackTest, UfsFreqTest, PmcStatTest, PmcScanTest, CocopressTest,
    X2StreamTest, UfsUncoreTest,
]
CASE_BY_NAME: dict[str, Type[IpuCase]] = {c.name: c for c in ALL_CASES}
