"""Command-line runner for the FPGA low-power automated test platform.

Subcommands:
  run     run test cases (optionally auto-starting the local firmware simulator)
  sim     start the local firmware simulator and block
  build   build firmware (defconfig + make)
  list    list registered test cases
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Type

from .cases.base import IpuCase
from .cases.dfs import (
    DfsCppcTest, DfsCrgDivTest, DfsPerCoreTest, DfsStateTest, DfsTraverseTest,
)
from .cases.ppu import (
    AlertInjectTest, AlertRegTest, AmuReadPpuTest, DidtCfgTest, MdMfillTest,
    PpuDfxTest, PpuPwrModeEnTest,
)
from .cases.temp import (
    TempInjectChannelTest, TempInjectFixedTest, TempInjectRandomTest,
    TempMaxHistoryTest, TempReadAllTest, TsensorPartEnTest,
)
from .cases.thermal import (
    CocopressTest, DpmInitTest, DpmScaleReadbackTest, PmcScanTest, PmcStatTest,
    ThermalReadTest, UfsFreqTest, UfsUncoreTest, X2StreamTest,
)
from .framework.config import PlatformConfig
from .framework.engine import TestEngine
from .framework.firmware import FirmwareWorkflow
from .framework.report import write_reports
from .sim.server import SimServer

ALL_CASES: list[Type[IpuCase]] = [
    DfsPerCoreTest, DfsStateTest, DfsTraverseTest, DfsCppcTest, DfsCrgDivTest,
    TempReadAllTest, TempInjectFixedTest, TempInjectChannelTest,
    TempInjectRandomTest, TempMaxHistoryTest, TsensorPartEnTest,
    AmuReadPpuTest, PpuDfxTest, PpuPwrModeEnTest, DidtCfgTest, AlertRegTest,
    AlertInjectTest, MdMfillTest, ThermalReadTest, DpmInitTest,
    DpmScaleReadbackTest, UfsFreqTest, PmcStatTest, PmcScanTest, CocopressTest,
    X2StreamTest, UfsUncoreTest,
]
CASE_BY_NAME = {c.name: c for c in ALL_CASES}


def _load_config(path: str | None) -> tuple[PlatformConfig, Path]:
    cfg_path = Path(path) if path else Path(__file__).resolve().parents[1] / "configs" / "local.json"
    return PlatformConfig.load(cfg_path), cfg_path.parent


async def _run(args: argparse.Namespace) -> int:
    cfg, _ = _load_config(args.config)
    cases = [CASE_BY_NAME[n] for n in args.cases] if args.cases else ALL_CASES
    if args.tag:
        cases = [c for c in cases if args.tag in c.tags]
    run_root = Path(args.out) if args.out else Path("runs")

    sim: SimServer | None = None
    if args.sim or cfg.sim.get("autostart"):
        port = int(cfg.sim.get("port", 2323))
        sim = SimServer(host="127.0.0.1", port=port)
        await sim.start()
        # Point configured targets at the simulator port.
        for tc in cfg.targets.values():
            tc.conn["host"] = "127.0.0.1"
            tc.conn["port"] = sim.port
            tc.conn.setdefault("connect_minwait", 0.1)
            tc.read_timeout = min(tc.read_timeout, 0.4)
            tc.post_send_delay = min(tc.post_send_delay, 0.01)
            tc.send_chunk_size = max(tc.send_chunk_size, 64)

    engine = TestEngine(cfg, run_root)
    try:
        results = await engine.run_cases(cases)
        env = {
            "dut_id": cfg.dut_id,
            "mode": "simulator" if sim else "hardware",
            "targets": {n: tc.conn for n, tc in cfg.targets.items()},
            "firmware_repo": cfg.firmware.repo_dir,
            "defconfig": cfg.firmware.defconfig,
        }
        json_path, md_path = write_reports(engine.run_dir, engine.run_id, results, env)
    finally:
        engine.close()
        if sim is not None:
            await sim.stop()

    passed = sum(1 for r in results if r.status == "passed")
    print(f"\nSummary: {passed}/{len(results)} passed")
    print(f"Report: {md_path}")
    print(f"JSON:   {json_path}")
    return 0 if passed == len(results) else 1


def _build(args: argparse.Namespace) -> int:
    cfg, _ = _load_config(args.config)
    wf = FirmwareWorkflow(cfg.firmware)
    img = wf.build(defconfig=args.defconfig)
    print(f"Built: {img.path} size={img.size} sha256={img.sha256}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fpga_autotest")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="run test cases")
    p_run.add_argument("--config", default=None)
    p_run.add_argument("--cases", nargs="*", default=None, help="case names")
    p_run.add_argument("--tag", default=None, help="run cases with this tag")
    p_run.add_argument("--sim", action="store_true", help="force local simulator")
    p_run.add_argument("--out", default=None, help="run output root (default: runs)")
    p_run.set_defaults(func=lambda a: asyncio.run(_run(a)))

    p_build = sub.add_parser("build", help="build the 1650L_1920 firmware")
    p_build.add_argument("--config", default=None)
    p_build.add_argument("--defconfig", default=None)
    p_build.set_defaults(func=_build)

    p_sim = sub.add_parser("sim", help="start the local firmware simulator")
    p_sim.add_argument("--host", default="127.0.0.1")
    p_sim.add_argument("--port", type=int, default=2323)
    p_sim.set_defaults(func=_sim)

    p_list = sub.add_parser("list", help="list test cases")
    p_list.set_defaults(func=_list)

    args = parser.parse_args(argv)
    return args.func(args)


def _list(args: argparse.Namespace) -> int:
    for c in ALL_CASES:
        print(f"{c.name:22s} [{','.join(c.tags)}] {c.title}")
    return 0


def _sim(args: argparse.Namespace) -> int:
    asyncio.run(_serve_sim(args.host, args.port))
    return 0


async def _serve_sim(host: str, port: int) -> None:
    srv = SimServer(host, port)
    await srv.start()
    print(f"FPGA 1650L_1920 firmware simulator listening on {host}:{srv.port}")
    try:
        await asyncio.Event().wait()
    finally:
        await srv.stop()


if __name__ == "__main__":
    sys.exit(main())
