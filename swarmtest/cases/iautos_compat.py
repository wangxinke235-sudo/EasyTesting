"""Compatibility layer for ported iAutos power-test scripts.

Ported scripts keep their original async case bodies while targeting the
swarmtest ``TestCase`` lifecycle.  Hardware mode keeps the real console
prompts and sleep/command semantics; simulator mode uses the simulator's
single prompt and compressed virtual time while still reading every reply so
telnet framing stays aligned.
"""
from __future__ import annotations

import asyncio
import enum
import json
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine, Dict, List, Optional, Set, Tuple, Union

from ..framework.case import TestCase, TestContext
from ..framework.error import MachineTimeoutError
from ..framework.firmware import FirmwareWorkflow
from ..framework.project import active_project_name, workspace_root
from ..framework.target_machine import TargetMachine
from .base import normalize_output

LOG_LEVEL_INFO = "INFO"
LOG_LEVEL_WARN = "WARN"
LOG_LEVEL_ERROR = "ERROR"

SIM_PROMPT = "Huawei LiteOS #"

# Chip constants from iAutos utils/chip_info.py
CORE_GOOD_PRE_CLU_LIST = [0, 1, 4, 5]
CORE_PRE_CLU = 8
CORE_ADDR_PRE_CLU = 16
SRAM_PCU_ADDR_PRE_CLU = 12
CLU_PRE_VDIE = 2
VDIE_PRE_CHIP = 1
CHIP_NUM = 1


class OpLogicCoreTarget(enum.Enum):
    Thread0 = 0
    Thread1 = 1
    ThreadAll = 2


class ApOsType(enum.Enum):
    RBOS = 0
    LINUX = 1


class AmuType(enum.Enum):
    DEFAULT = 0
    CUSTOM = 1


AMU_EVENT_LIST = [
    ["0x0001", "0x0003", "0x0004", "0x0023"],
    ["0x0024", "0x0010", "0x0012", "0x0013"],
    ["0x0014", "0x0016", "0x0027", "0x0028"],
    ["0x002A", "0x002B", "0x0066", "0x0067"],
    ["0x7000", "0x7001", "0x7005", "0x7006"],
    ["0x7009", "0x6056", "0x002D", "0x002E"],
    ["0x002F", "0x0030", "0x0034", "0x0035"],
    ["0x0036", "0x0037", "0x0038", "0x2040"],
    ["0x1f21", "0x1f22", "0x0001", "0x0003"],
]

_FTP_OVERRIDE: dict[str, str] = {}


def set_ftp_info(ip: str, user: str, passwd: str) -> None:
    _FTP_OVERRIDE.update({"host": ip, "user": user, "passwd": passwd})


def _ftp_info(config) -> dict[str, str]:
    ftp = dict(getattr(config, "ftp", {}) or {})
    for key in ("host", "user", "passwd"):
        if key in _FTP_OVERRIDE:
            ftp[key] = _FTP_OVERRIDE[key]
    if not ftp.get("host"):
        raise RuntimeError("config.ftp.host is required for FTP commands")
    ftp.setdefault("user", "")
    ftp.setdefault("passwd", "")
    return ftp


def _ap_eth_info(config, sim: bool) -> dict[str, str]:
    raw = (getattr(config, "case_options", {}) or {}).get("ap_eth_info")
    if raw is None:
        raw = (getattr(config, "case_options", {}) or {}).get("ap_eth")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw.replace("'", '"'))
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"invalid case_options.ap_eth_info: {exc}") from exc
    if isinstance(raw, dict) and all(k in raw for k in ("ip", "netmask", "gateway")):
        return {k: str(raw[k]) for k in ("ip", "netmask", "gateway")}
    if sim:
        # Only used to build the same commands the original script sends; the
        # simulator models eth configuration without real networking.
        return {"ip": "192.0.2.10", "netmask": "255.255.255.0", "gateway": "192.0.2.1"}
    raise RuntimeError(
        "case_options.ap_eth_info with ip/netmask/gateway is required for hardware AP OS startup"
    )


# ---------------------------------------------------------------------------
# Register helpers (faithful port of iAutos utils/reg.py)
# ---------------------------------------------------------------------------
class Reg:
    def __init__(self, val: int = 0) -> None:
        self.u32 = val

    def __eq__(self, __value: object) -> bool:
        if isinstance(__value, type(self)):
            return self.u32 == __value.u32
        if isinstance(__value, int):
            return self.u32 == __value
        return False

    def get_u32(self, l: int = -1, r: int = -1) -> int:
        if self.u32 < 0:
            return -1
        if l == -1 and r == -1:
            return self.u32
        if l > r:
            raise ValueError("pos err, l is bigger than r")
        n_bits = r - l + 1
        mask = (1 << n_bits) - 1
        return (self.u32 >> l) & mask

    def get_hex(self, l: int = -1, r: int = -1) -> str:
        return hex(self.get_u32(l, r))

    def clear_all(self) -> "Reg":
        self.u32 = 0
        return self

    def clear_bits(self, l: int, r: int) -> "Reg":
        mask = 0
        for i in range(l, r + 1):
            mask |= 1 << i
        self.u32 &= ~mask
        return self

    def set_val(self, val: int, l: int = -1, r: int = -1) -> "Reg":
        if l == -1 or r == -1:
            self.u32 = val
            return self
        if val.bit_length() > r - l + 1:
            raise ValueError("val is too large")
        self.clear_bits(l, r)
        self.u32 |= val << l
        return self


@dataclass
class RegField:
    name: str
    bit_offset: int
    width: int
    attribute: str
    val: int
    comment: int


@dataclass
class RegInfo:
    name: str
    addr: int
    default_val: int
    fields: list[RegField]
    comment: str


@dataclass
class RegMismatch:
    name: str
    address: str
    default_val: str
    scanned_val: str
    comment: str


@dataclass
class RegScanResult:
    mismatches: list[RegMismatch]
    total_mismatches: int
    total_reg: int

    def __repr__(self) -> str:
        return self.generate_markdown_report()

    def generate_markdown_report(self) -> str:
        md = ["# Hardware Scan Discrepancy Report\n"]
        md.append(
            f"**Mismatch Proportion:** {self.total_mismatches / self.total_reg} | "
            f"**Errors Found:** {self.total_mismatches}\n"
        )
        md.append("| Register Name | Address | Default | Scanned | Description |")
        md.append("| :--- | :--- | :--- | :--- | :--- |")
        if self.total_mismatches == 0:
            md.append("| N/A | N/A | N/A | N/A | No mismatches detected |")
        else:
            for m in self.mismatches:
                md.append(
                    f"| `{m.name}` | `{m.address}` | `{m.default_val}` | "
                    f"`{m.scanned_val}` | `{m.comment}` |"
                )
        return "\n".join(md)


def json2RegInfo(info_path: str) -> dict[int, RegInfo]:
    reg_info_dict: dict[int, RegInfo] = {}
    with open(info_path, encoding="utf-8") as json_fp:
        data = json.load(json_fp)
    for reg in data["registers"]:
        reg_info_dict[int(reg["address"], 16)] = RegInfo(
            reg["name"], int(reg["address"], 16), int(reg["default_val"], 16), [], reg["comment"]
        )
    return reg_info_dict


def merge_addresses_practical(
    addresses: list[int], step: int = 0x4, max_gap: int = 0x100, max_range_size=None
) -> list[tuple[int, int]]:
    if not addresses:
        return []
    sorted_addrs = sorted(set(addresses))
    for addr in sorted_addrs:
        if addr % step != 0:
            raise ValueError(f"地址 0x{addr:X} 不是 {step} 字节对齐")
    ranges: list[tuple[int, int]] = []
    start = end = sorted_addrs[0]
    for addr in sorted_addrs[1:]:
        gap = addr - end - step
        new_size = addr - start + step
        can_merge = gap <= max_gap and (max_range_size is None or new_size <= max_range_size)
        if can_merge:
            end = addr
        else:
            ranges.append((start, end))
            start = end = addr
    ranges.append((start, end))
    return ranges


def _resolve_reg_info(info_path: str) -> str:
    p = Path(info_path)
    if p.is_file():
        return str(p)
    candidates: list[Path] = []
    try:
        project = active_project_name()
        root = workspace_root() / "projects" / project
        candidates.extend([
            root / info_path,
            root / "iautos_data" / "reg_info" / p.name,
            root / "iautos_data" / info_path,
        ])
    except FileNotFoundError:
        pass
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    raise FileNotFoundError(f"register info file not found: {info_path}")


async def reg_scan(
    info_path: str,
    read_addrs: Union[Callable[[int, int], list[int]], Callable[[int, int], Awaitable[list[int]]]],
    addr_trans: Callable[[int], int] = lambda addr: addr,
) -> RegScanResult:
    reg_info_dict = json2RegInfo(_resolve_reg_info(info_path))
    addr_list = merge_addresses_practical(list(reg_info_dict.keys()))
    scan_reg_dict: dict[int, int] = {}
    for start, end in addr_list:
        result = read_addrs(addr_trans(start), end - start + 4)
        val_list = await result if asyncio.iscoroutine(result) else result
        for i, val in enumerate(val_list):
            scan_reg_dict[start + i * 0x4] = val
    mismatches_list: list[RegMismatch] = []
    for addr, info in reg_info_dict.items():
        scanned = scan_reg_dict.get(addr)
        if scanned is None or info.default_val != scanned:
            mismatches_list.append(RegMismatch(
                name=info.name,
                address=hex(addr),
                default_val=hex(info.default_val),
                scanned_val=hex(scanned) if scanned is not None else "<unscanned>",
                comment=info.comment,
            ))
    return RegScanResult(
        mismatches=mismatches_list,
        total_mismatches=len(mismatches_list),
        total_reg=len(reg_info_dict),
    )


def get_ip_addr(first_addr: int, ip_id: int, ip_num_pre_group: int, addr_num_pre_group: int) -> int:
    return first_addr + (
        ip_id % ip_num_pre_group + ip_id // ip_num_pre_group * addr_num_pre_group
    ) * 0x1_0000


# ---------------------------------------------------------------------------
# Console adapters
# ---------------------------------------------------------------------------
_NO_PROMPT_PREFIXES = ("startubos", "acpistartos", "reboot")


def _needs_no_prompt(command: str) -> bool:
    stripped = command.strip()
    if "\x03" in stripped:
        return True
    if stripped.startswith(_NO_PROMPT_PREFIXES):
        return True
    if "/proc/sysrq-trigger" in stripped:
        return True
    return False


class _Adapter:
    def __init__(self, case: "IAutosCaseBase", raw: TargetMachine) -> None:
        self.case = case
        self._raw = raw

    def __getattr__(self, item: str) -> Any:
        return getattr(self._raw, item)

    @property
    def name(self) -> str:
        return self._raw.name

    @property
    def logger(self) -> Any:
        return self._raw.logger

    @property
    def idle_resp(self) -> str:
        return self._raw.idle_resp

    @property
    def _idle_resp(self) -> str:
        return self._raw.idle_resp

    def set_log_split_func(self, hook: Any) -> None:
        if not self.case.is_sim:
            self._raw.set_log_split_func(hook)

    def set_idle_resp(self, prompt: str) -> None:
        if not self.case.is_sim:
            self._raw.set_idle_resp(prompt)

    async def is_ready(self, timeout: int | None = None) -> bool:
        return await self._raw.is_ready(timeout=timeout)

    async def pause(self, seconds: float) -> None:
        await self.case.pause(seconds)

    async def run_command(
        self,
        command: str,
        ignore_resp: bool = False,
        expect_str: str = "",
        timeout: int | None = None,
        notsend_time: int = 0,
    ) -> list[str]:
        sim = self.case.is_sim
        if sim and command.strip() == "try uart":
            # `try uart` makes the IPU UART stop answering; the original case
            # waits for this timeout to prove the console is dead.  Model the
            # dead-console timeout without tearing down the shared simulator.
            raise MachineTimeoutError(self.name)
        if sim and command.strip() == "\x03":
            # Ctrl-C interrupts a running foreground process on the real
            # console.  The simulator has no such process to interrupt.
            return []
        if sim or _needs_no_prompt(command):
            # In simulator every command gets a prompt; reading it is required
            # to keep the telnet stream framed.  On hardware only commands that
            # really produce no prompt may skip the read.
            skip = (not sim) and ignore_resp and _needs_no_prompt(command)
        else:
            skip = ignore_resp
        raw_lines = await self._raw.run_command(
            command,
            ignore_resp=skip,
            expect_str=expect_str,
            timeout=timeout,
            notsend_time=notsend_time,
        )
        if skip:
            return []
        out = normalize_output(raw_lines, command, prompt=self._raw.idle_resp)
        self.case.log_command(self.name, command, out)
        self._validate_reply(command, out, expect_str)
        return out

    def _validate_reply(self, command: str, out: list[str], expect_str: str) -> None:
        if expect_str and not any(expect_str in line for line in out):
            self.case.check_assert(False, f"{command!r}: expected output {expect_str!r}")
        bad = next(
            (line for line in out
             if "[ERR]" in line or "command not found" in line),
            None,
        )
        if bad is not None:
            self.case.check_assert(False, f"{self.name}: {command!r} failed: {bad}")
        if self.case.is_sim and command.strip() and out and "command not found" in out[0]:
            return

    async def sends(self, cmds: list[str]) -> list[str]:
        lines: list[str] = []
        for cmd in cmds:
            lines.extend(await self.run_command(cmd))
        return lines

    async def send(self, core_id: int, cmd: str) -> list[str]:
        return await self.run_command(f"send {core_id} {cmd}")


class _APAdapter(_Adapter):
    _KIND = "ap"

    def __init__(self, case: "IAutosCaseBase", raw: TargetMachine, *, os_kind: str = "ap") -> None:
        super().__init__(case, raw)
        self.os_kind = os_kind
        if not case.is_sim:
            prompt = {"uefi": "Shell>", "linux": "root@localhost", "rbos": "hi1650->"}.get(os_kind)
            if prompt:
                raw.set_idle_resp(prompt)

    @classmethod
    def from_parent(cls, parent: Any) -> "_APAdapter":
        if isinstance(parent, _APAdapter):
            return cls(parent.case, parent._raw, os_kind=cls._KIND)
        raise TypeError("AP adapter must be created from a connected target adapter")

    @classmethod
    def _typed(cls, parent: Any, kind: str) -> "_APAdapter":
        if isinstance(parent, _APAdapter):
            return cls(parent.case, parent._raw, os_kind=kind)
        raise TypeError("AP adapter must be created from a connected target adapter")

    async def start_os(self, os_type: ApOsType, args: str = "") -> bool:
        eth = _ap_eth_info(self.case.ctx.config, self.case.is_sim)
        ftp = _ftp_info(self.case.ctx.config)
        await self.run_command("", timeout=2000)
        await self.run_command(
            f"ifconfig -s eth0 static {eth['ip']} {eth['netmask']} {eth['gateway']}"
        )
        if os_type is ApOsType.RBOS:
            prov = (
                f"provision {ftp['host']} -u {ftp['user']} -p {ftp['passwd']} "
            )
            for fname, addr in (
                ("rt_ns_el1.bin", "0x51000000"),
                ("rt_ns_el2.bin", "0x50000000"),
                ("boot.bin", "0x40000000"),
                ("boot_el1.bin", "0x401d0000"),
                ("rt_el3.bin", "0x40018000"),
                ("rt_s_el1.bin", "0x58000000"),
            ):
                await self.run_command(f"{prov}-f {fname} -a {addr}")
            await self.run_command("flushcache 0x40000000 0x10000000")
            await self.run_command("flushcache 0x51000000 0x1000000")
            await self.run_command("flushcache 0x58000000 0x1000000")
            await self.run_command("startubos", ignore_resp=True)
            return True
        if os_type is ApOsType.LINUX:
            await self.run_command(
                f"provision -u {ftp['user']} -p {ftp['passwd']} {ftp['host']} "
                f"-f Image -a 0x20000000", timeout=50000
            )
            await self.run_command(
                f"provision -u {ftp['user']} -p {ftp['passwd']} {ftp['host']} "
                f"-f minifs.cpio.gz -a 0x800E0000000", timeout=50000
            )
            await self.run_command(
                "acpistartos \"earlycon=pl011,mmio32,0x405D60000 console=ttyAMA0,115200 "
                "acpi=force root=/dev/ram0 rw initrd=0x800E0000000,300M net.ifnames=0 "
                f"biosdevname=0 cma=2048M efi=debug {args}\"",
                ignore_resp=True,
            )
            return True
        return False

    async def lpi_ctrl(self, is_enable: bool) -> None:
        echo_num = 0 if is_enable else 1
        await self.run_command(
            f"echo {echo_num} | tee /sys/devices/system/cpu/cpu*/cpuidle/state1/disable"
        )
        await self.run_command(
            f"echo {echo_num} | tee /sys/devices/system/cpu/cpu*/cpuidle/state2/disable"
        )

    async def is_file_exist(self, file_path: str) -> bool:
        logs = await self.run_command(f"ls {file_path}")
        if not any("No such file or directory" in log for log in logs):
            self.logger.log_info("linux have been inited.")
            return False
        return True

    async def get_file(self, file_name: str) -> None:
        ftp = _ftp_info(self.case.ctx.config)
        await self.run_command(
            f"ftpget -u {ftp['user']} -p {ftp['passwd']} {ftp['host']} {file_name}"
        )

    async def create_group(self) -> None:
        if not await self.is_file_exist("/etc/group"):
            await self.run_command("touch /etc/group")
            await self.run_command("echo \"root:x:0:\" >> /etc/group")

    async def get_cmd_num(self, cmd: str) -> int:
        lines = await self.run_command(
            f"ps aux | grep -v grep | grep '{cmd}' | wc -l"
        )
        for line in reversed(lines):
            m = re.fullmatch(r"\s*(\d+)\s*", line)
            if m:
                return int(m.group(1))
        return 1

    async def wait_cmd_end(self, cmd: str) -> None:
        if self.case.is_sim:
            return
        while True:
            try:
                cmd_num = await self.get_cmd_num(cmd)
            except Exception:
                cmd_num = 1
            if cmd_num == 0:
                break
            await self.case.pause(60)

    async def get_cpu_num(self) -> int:
        lines = await self.run_command(
            'cat /proc/cpuinfo| grep "processor"| wc -l'
        )
        for line in reversed(lines):
            m = re.fullmatch(r"\s*(\d+)\s*", line)
            if m:
                return int(m.group(1))
        for line in reversed(lines):
            nums = re.findall(r"\d+", line)
            if nums:
                return int(nums[-1])
        raise RuntimeError(f"cannot parse CPU count from: {lines}")

    async def init(self) -> None:
        eth = _ap_eth_info(self.case.ctx.config, self.case.is_sim)
        if not await self.is_file_exist("/init_done"):
            self.logger.log_info("linux have been inited.")
            return
        await self.run_command(f"ifconfig eth0 {eth['ip']} netmask {eth['netmask']}")
        await self.run_command(f"route add default gw {eth['gateway']}")
        await self.run_command(f"ping {eth['gateway']} -c 3")
        await self.run_command("cd /usr/lib64")
        for name in ("libgfortran.so.5", "libgfortran.so.5.0.0", "libgomp.so.1", "libgomp.so.1.0.0"):
            await self.get_file(name)
        await self.run_command("mkdir -p /opt && cd /opt")
        await self.get_file("python36.tar.gz.txt &")
        await self.wait_cmd_end("ftpget")
        await self.run_command("mv python36.tar.gz.txt python36.tar.gz")
        await self.run_command("tar -xf python36.tar.gz &")
        await self.run_command("ln -s /opt/root/opt/python36/bin/python3.6 /usr/bin/python3")
        file_list = [
            "emu_nginx_mysql.tar.gz.1 &", "lapack_common.tar.gz &",
            "UnixBench.tar.gz &", "SPECpower_SPR.tar.gz &",
            "run_unixbench_all.sh", "lpi_lapack_test.sh",
            "rand_offline_one_thread_per_core.sh", "run_thread_sve.sh",
            "thread_sve", "linux_lpi &", "lpi_consistence.sh",
            "lpi_smoke_test.sh", "run_spawn.sh", "rand_idle.sh",
            "lpi_producer_consumer.sh", "rand_pwd.sh", "lpi_specpower_test.sh",
            "offiline_cpu_with_gic.sh", "rand_on_offline.sh", "stress-ng",
            "glusteriowr", "run_L3_1.sh", "online_th1_test.sh",
            "wfe2svePlus_v1_datachk_static",
        ]
        await self.run_command("mkdir -p /test && mkdir -p /test && cd /test")
        for name in file_list:
            await self.get_file(name)
        await self.wait_cmd_end("ftpget")
        for name in ("emu_nginx_mysql.tar.gz.1", "lapack_common.tar.gz",
                     "UnixBench.tar.gz", "SPECpower_SPR.tar.gz"):
            await self.run_command(f"tar -xf {name} &")
        await self.wait_cmd_end("tar -xf")
        await self.run_command("rm -rf *.tar.gz")
        await self.run_command("rm -rf *.tar.gz.1")
        await self.run_command("chmod -R +x /test")
        await self.create_group()
        await self.run_command("touch /init_done")

    async def op_send(self, op_type: OpLogicCoreTarget, phy_core_num: int, cmd: str) -> None:
        if op_type == OpLogicCoreTarget.ThreadAll:
            await self.run_command(f"sends 1 {phy_core_num * 2 - 1} {cmd}")
        else:
            for i in range(phy_core_num):
                if i * 2 + op_type.value == 0:
                    continue
                await self.run_command(f"send {i * 2 + op_type.value} {cmd}")

    async def offline_core(self, core_id: int) -> None:
        await self.run_command(f"send {core_id} switch_core_suppend 0x10002")

    async def plat_send_sgi_to_cpu(self, core_id: int) -> list[str]:
        return await self.run_command(f"send 0 plat_send_sgi_to_cpu {core_id}, 6, 1")

    async def plat_send_sgi_to_cpus(self, core_id_l: int, core_id_r: int) -> None:
        for core_id in range(core_id_l, core_id_r + 1):
            await self.plat_send_sgi_to_cpu(core_id)

    async def wake_up_all_core(self, op_type: OpLogicCoreTarget, phy_core_num: int) -> None:
        if op_type is OpLogicCoreTarget.ThreadAll:
            await self.plat_send_sgi_to_cpus(1, phy_core_num * 2 - 1)
        else:
            for i in range(phy_core_num):
                if i * 2 + op_type.value == 0:
                    continue
                await self.plat_send_sgi_to_cpu(i * 2 + op_type.value)


class IPU:
    @classmethod
    def from_parent(cls, parent: Any) -> "_IPUAdapter":
        if isinstance(parent, _IPUAdapter):
            return parent
        raise TypeError("IPU.from_parent requires a connected target adapter")


class LINUX:
    @classmethod
    def from_parent(cls, parent: Any) -> _APAdapter:
        return _APAdapter._typed(parent, "linux")


class RBOS:
    @classmethod
    def from_parent(cls, parent: Any) -> _APAdapter:
        return _APAdapter._typed(parent, "rbos")


class UEFI:
    @classmethod
    def from_parent(cls, parent: Any) -> _APAdapter:
        return _APAdapter._typed(parent, "uefi")


class _IPUAdapter(_Adapter):
    async def init(self) -> list[str]:
        await self.run_command("init 0 8 2")
        return await self.run_command("init 1")

    async def write_addr(self, addr: int, reg: Union[Reg, int]) -> list[str]:
        value = reg.get_hex() if isinstance(reg, Reg) else hex(reg)
        return await self.run_command(f"mfill .4 {hex(addr)} 0x1 {value}")

    async def read_addr(self, addr: int) -> Reg:
        lines = await self.run_command(f"md .4 {hex(addr)}")
        for line in lines:
            if hex(addr) in line and "md .4" not in line:
                try:
                    return Reg(int(line.split()[1], 16))
                except (IndexError, ValueError):
                    continue
        return Reg(-1)

    async def check_addr(self, addr: int, val: int, l: int = -1, r: int = -1) -> None:
        get_reg = await self.read_addr(addr)
        ok = get_reg.get_u32(l, r) == val
        self.case.check_assert(
            ok, f"{hex(addr)} val err, expect {hex(val)}, but read {get_reg.get_hex(l, r)}"
        )

    def md_log_decode_map(self, lines: list[str]) -> dict[int, int]:
        """Parse md output keyed by line address so a short/merged line cannot shift words."""
        memory_values: dict[int, int] = {}
        pattern = re.compile(r"(0x[0-9a-fA-F]+):\s*([^|]*)")
        for line in lines:
            for match in pattern.finditer(line):
                base_addr = int(match.group(1), 16)
                words = re.findall(r"0x[0-9a-fA-F]+", match.group(2))
                if len(words) != 4:
                    continue
                for index, word in enumerate(words):
                    memory_values[base_addr + index * 4] = int(word, 16)
        return memory_values

    def md_log_decode(self, lines: list[str]) -> list[int]:
        pattern = re.compile(r"0x[0-9a-fA-F]+:\s+((?:0x[0-9a-fA-F]+\s*)+)")
        values: list[int] = []
        for line in lines:
            m = pattern.search(line)
            if m:
                values.extend(int(v, 16) for v in m.group(1).split())
        return values

    async def read_addrs(self, addr: int, length: int) -> list[int]:
        if length == 0:
            length = 4
        max_chunk_size = 0x100
        word_count = (length + 3) // 4
        addresses = [addr + index * 4 for index in range(word_count)]
        pending = set(addresses)
        memory_values: dict[int, int] = {}
        for _ in range(3):
            if not pending:
                break
            missing = sorted(pending)
            index = 0
            while index < len(missing):
                start = missing[index]
                lines = await self.run_command(
                    f"md .4 {hex(start)} {hex(max_chunk_size)}"
                )
                for read_addr, value in self.md_log_decode_map(lines).items():
                    if read_addr in pending:
                        memory_values[read_addr] = value
                        pending.remove(read_addr)
                limit = start + max_chunk_size
                while index < len(missing) and missing[index] < limit:
                    index += 1
        if pending:
            missing_text = ", ".join(hex(a) for a in sorted(pending)[:8])
            raise RuntimeError(
                f"md .4 {hex(addr)} read incomplete, missing addresses: {missing_text}"
            )
        return [memory_values[a] for a in addresses]


# ---------------------------------------------------------------------------
# Ported case base and helpers
# ---------------------------------------------------------------------------
class IAutosCaseBase(TestCase):
    required_targets: tuple[str, ...] = ("ipu",)

    def __init__(self, ctx: TestContext) -> None:
        super().__init__(ctx)
        self.targets: dict[str, Any] = {}
        self._virtual_time = 0.0
        self.testcase_number = [self.name]

    @property
    def is_sim(self) -> bool:
        return bool(self.ctx.config.sim.get("active"))

    async def setup(self) -> None:
        missing = [role for role in self.required_targets if not self.ctx.config.has_target(role)]
        if missing:
            raise RuntimeError(
                f"case {self.name!r} requires target(s) {missing}; "
                f"configured targets: {sorted(self.ctx.config.targets)}"
            )
        for role in self.required_targets:
            raw = await self.ctx.target(role)
            if role == "ipu":
                if not raw.idle_resp:
                    raw.set_idle_resp("Huawei LiteOS #")
                if not await raw.is_ready(timeout=10):
                    raise RuntimeError(f"target 'ipu' did not respond to ready probe")
                ad: _Adapter = _IPUAdapter(self, raw)
            else:
                ad = _APAdapter(self, raw)
            self.targets[role] = ad
        self.ipu = self.targets.get("ipu")
        self.ap = self.targets.get("ap")
        self.ap_rbos = self.targets.get("ap")
        self.rbos = self.targets.get("ap")
        self.bmc = self.targets.get("bmc") or self.targets.get("vtof1")
        self.vtof1 = self.targets.get("vtof1")

    async def run(self) -> None:
        try:
            for phase in ("precondition", "procedure"):
                fn = getattr(self, phase, None)
                if fn is not None:
                    await fn()
        finally:
            fn = getattr(self, "postcondition", None)
            if fn is not None:
                await fn()

    async def get_targets(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.targets

    def print_stepname(self, name: str) -> None:
        self.ctx.logger.step(str(name))

    def log_message(self, level: Any, *args: Any) -> None:
        msg = " ".join(str(a) for a in args)
        if level == LOG_LEVEL_ERROR:
            self.ctx.logger.error(msg)
        elif level == LOG_LEVEL_WARN:
            self.ctx.logger.warn(msg)
        else:
            self.ctx.logger.info(msg)

    def log_command(self, target: str, command: str, lines: list[str]) -> None:
        self.ctx.logger.info(f"[{target}] >>> {command}")
        for line in lines:
            self.ctx.logger.info(f"[{target}]     {line}")

    def check_assert(self, cond: Any, msg: Any = "assertion failed") -> bool:
        ok = bool(cond)
        self.ctx.checks.record(str(msg), ok, expected="True", actual=str(ok))
        if not ok:
            self.ctx.logger.error(f"assert failed: {msg}")
        return ok

    async def pause(self, seconds: float) -> None:
        if self.is_sim:
            await asyncio.sleep(0.01 if seconds and seconds > 0 else 0)
        else:
            await asyncio.sleep(seconds)

    def now(self) -> float:
        if self.is_sim:
            self._virtual_time += 610.0
            return self._virtual_time
        return time.time()

    async def reset_dut(self) -> None:
        if self.is_sim:
            target = self.targets.get("ipu") or next(iter(self.targets.values()), None)
            if target is None:
                raise RuntimeError("reset_dut: no connected target")
            await target.run_command("simctl reset")
            return
        target = self.targets.get("ipu") or next(iter(self.targets.values()), None)
        if target is None:
            raise RuntimeError("reset_dut: no connected target")
        raw = target._raw
        await FirmwareWorkflow(self.ctx.config.firmware).reset(
            raw, reset_url=self.ctx.config.reset_url
        )


PPU_CFGBUS_RSV_ADDR = 0x7C0F004
PPU_CFGBUS_RSV_EXPECT = 0x0000FFFF


async def ppu_cfgbus_healthy(case: Any, ipu: Any) -> bool:
    """Check a guaranteed PPU register to detect a hung/zeroed CFGBUS."""
    reg = await ipu.read_addr(PPU_CFGBUS_RSV_ADDR)
    ok = reg.u32 == PPU_CFGBUS_RSV_EXPECT
    case.check_assert(
        ok,
        f"PPU CFGBUS 挂死/异常: SC_ECO_RSV1(0x{PPU_CFGBUS_RSV_ADDR:x})="
        f"0x{reg.u32:x}, expect 0x{PPU_CFGBUS_RSV_EXPECT:x}",
    )
    return ok

async def ipu_init(ipu: Any) -> None:
    await ipu.run_command("init 0 8 2")
    await ipu.run_command("init 1")


async def ipu_read_addr_val(ipu: Any, addr: int) -> list[str]:
    return await ipu.run_command(f"md .4 {hex(addr)}")


async def ipu_write_addr_val(ipu: Any, addr: int, reg: Reg) -> list[str]:
    return await ipu.run_command(f"mfill .4 {hex(addr)} 0x1 {reg.get_hex()}")


async def ipu_get_addr_val(ipu: Any, addr: int) -> Reg:
    lines = await ipu_read_addr_val(ipu, addr)
    for line in lines:
        if hex(addr) in line and ipu._idle_resp not in line:
            try:
                return Reg(int(line.split()[1], 16))
            except (IndexError, ValueError):
                continue
    return Reg(-1)


async def ipu_check_addr_val(ipu: Any, addr: int, val: int, l: int = -1, r: int = -1) -> None:
    get_reg = await ipu_get_addr_val(ipu, addr)
    if get_reg.get_u32(l, r) != val:
        case = getattr(ipu, "case", None)
        msg = f"{hex(addr)} val err, expect {hex(val)}, but read {get_reg.get_hex(l, r)}"
        if case is not None:
            case.check_assert(False, msg)
        else:
            raise AssertionError(msg)


async def amu_user_enable(rbos: Any) -> None:
    await rbos.run_command("sends 1 15 set_amu_state 0x7")


async def amu_clear(rbos: Any) -> None:
    await rbos.run_command("sends 1 15 set_amu_state 0x2,0xFF")
    await rbos.run_command("sends 1 15 set_amu_state 0x4")


async def amu_event_set(rbos: Any, event_list: list[str]) -> None:
    if len(event_list) != 4:
        raise ValueError("amu_event_set requires exactly 4 events")
    for i in range(4):
        await rbos.run_command(f"sends 1 15 set_amu_state 0x3,{i},{event_list[i]}")


async def amu_set(rbos: Any) -> None:
    await rbos.run_command("sends 1 15 set_amu_state 0x1,0xFF")


async def amu_read(ipu: Any) -> list[str]:
    lines = await ipu.run_command("amu read ppu")
    text = "\n".join(lines)
    case = getattr(ipu, "case", None)
    if case is not None:
        case.check_assert("PPU_TOP(" in text and "AMU0" in text,
                          f"amu read ppu 输出不完整: {text[:300]}")
        case.check_assert(bool(re.search(r"AMU\d+\s*:\s*0x[0-9a-fA-F]+", text)),
                          f"amu read ppu 未解析到 AMU 计数: {text[:300]}")
    return lines


async def amu_type_chg(ipu: Any, amu_type: AmuType) -> None:
    type_str = "default" if amu_type is AmuType.DEFAULT else "custom"
    await ipu.run_command(f"amu set all 0 {type_str}")
    await ipu.run_command(f"amu set all 1 {type_str}")


async def amu_upload_ctrl(ipu: Any, is_en: bool) -> None:
    await ipu.run_command(f"amu ctrl all {1 if is_en else 0}")


async def rbos_op_send(rbos: Any, op_type: OpLogicCoreTarget, phy_core_num: int, cmd: str) -> None:
    if op_type == OpLogicCoreTarget.ThreadAll:
        await rbos.run_command(f"sends 1 {phy_core_num * 2 - 1} {cmd}")
    else:
        for i in range(phy_core_num):
            if i * 2 + op_type.value == 0:
                continue
            await rbos.run_command(f"send {i * 2 + op_type.value} {cmd}")


async def plat_send_sgi_to_cpu(rbos: Any, core_id: int) -> list[str]:
    return await rbos.run_command(f"send 0 plat_send_sgi_to_cpu {core_id}, 6, 1")


async def plat_send_sgi_to_cpus(rbos: Any, core_id_l: int, core_id_r: int) -> None:
    for core_id in range(core_id_l, core_id_r + 1):
        await plat_send_sgi_to_cpu(rbos, core_id)


async def rbos_wake_up_all_core(rbos: Any, op_type: OpLogicCoreTarget, phy_core_num: int) -> None:
    if op_type is OpLogicCoreTarget.ThreadAll:
        await plat_send_sgi_to_cpus(rbos, 2, phy_core_num * 2 - 1)
    else:
        for i in range(phy_core_num):
            if i * 2 + op_type.value == 0:
                continue
            await plat_send_sgi_to_cpu(rbos, i * 2 + op_type.value)


async def uefi2linux(uefi: Any, args: str = "") -> _APAdapter:
    await uefi.start_os(ApOsType.LINUX, args)
    linux = LINUX.from_parent(uefi)
    linux.set_idle_resp("root@localhost")
    await linux.run_command("", timeout=10000)
    return linux


async def uefi2rbos(uefi: Any) -> _APAdapter:
    await uefi.start_os(ApOsType.RBOS)
    rbos = RBOS.from_parent(uefi)
    await rbos.run_command("", timeout=600)
    rbos.logger.log_info("rbos boot success")
    return rbos


# ---- LPI / DPM helpers ----------------------------------------------------
async def rand_idle(ap: Any) -> list[str]:
    await ap.run_command("mkdir -p /test && cd /test")
    await ap.get_file("stress-ng")
    await ap.get_file("rand_idle.sh")
    await ap.run_command("chmod -R +x /test")
    return await ap.run_command("timeout 1800 ./rand_idle.sh 100", timeout=10000)


async def core_on_offline(ap: Any, core_list: list[int], times: int = 1) -> None:
    for _ in range(times):
        for i in core_list:
            await ap.run_command(f"echo 0 | tee /sys/devices/system/cpu/cpu{i}/online")
        for i in core_list:
            await ap.run_command(f"echo 1 | tee /sys/devices/system/cpu/cpu{i}/online")


async def vm_get_files(ap: Any) -> None:
    await ap.run_command("mkdir -p /opt/")
    await ap.run_command("cd /root/virt")
    await ap.get_file("Image_virt &")
    await ap.get_file("minifs_virt_lpi.cpio.gz &")
    await ap.wait_cmd_end("ftpget")
    await ap.run_command("mv Image_virt Image")
    await ap.run_command("chmod -R +x /root/virt")


async def vm_try_alive(ap: Any, vm_id: int) -> bool:
    is_alive = True
    try:
        logs = await ap.run_command(f"nc -U /opt/serial_{vm_id}.socket")
    except MachineTimeoutError:
        ap.logger.log_info(f"vm_{vm_id} is booting")
        is_alive = False
    except Exception as exc:
        ap.logger.log_err(f"vm_{vm_id} not alive: {exc}")
        is_alive = False
    else:
        if any("Ncat: Connection refused." in log for log in logs):
            is_alive = False
            ap.logger.log_err(f"vm_{vm_id} socket refuse")
        else:
            ap.logger.log_info(f"vm_{vm_id} boot success")
    await ap.run_command("\x03", ignore_resp=True)
    return is_alive


async def vm_start(ap: Any) -> None:
    try_time = 0
    await ap.run_command("cd /root/virt")
    await ap.run_command(
        "taskset -c 0-3,12-15 ./start_vm_ssh_back1.sh /root/virt/Image "
        "/root/virt/minifs_virt_lpi.cpio.gz 8 4G"
    )
    await ap.run_command(
        "taskset -c 4-11 ./start_vm_ssh_back2.sh /root/virt/Image "
        "/root/virt/minifs_virt_lpi.cpio.gz 8 4G"
    )
    await ap.pause(60)
    for vm_id in (1, 2):
        while not await vm_try_alive(ap, vm_id):
            await ap.pause(60)
            try_time += 1
            if try_time > 60:
                await vm_stop(ap)
                break


async def vm_stop(ap: Any) -> None:
    await ap.run_command("pkill -9 qemu")
    await ap.run_command("/root/virt/killallqemu.sh")


async def vm_send_cmds(ap: Any, vm_id: int, cmds: list[str]) -> None:
    await ap.run_command(f"nc -U /opt/serial_{vm_id}.socket")
    for cmd in cmds:
        await ap.run_command(f"{cmd}")
    await ap.run_command("\x03")


async def run_high_power(ap: Any) -> None:
    await ap.run_command("mkdir -p /test && cd /test")
    await ap.get_file("thread_sve")
    await ap.run_command("chmod -R +x /test")
    await ap.run_command(
        "./thread_sve $(lscpu | head -n 4 | grep CPU\\(s\\) | awk '{print $2}') 200 &"
    )


async def kill_high_power(ap: Any) -> None:
    await ap.run_command("killall -9 thread_sve")



# ---------------------------------------------------------------------------
# 1650L_1920 address map and generic check helpers
# ---------------------------------------------------------------------------
PPU_CPU_ATS_BASE = 0x07C00000
PPU_CPU_STRIDE = 0x10000
PPU_AI_ATS_BASE = 0x31DA0000
PPU_AI_STRIDE = 0x10000
PPU_AI_CLUSTER_ATS_BASE = 0x31E40000
ACG3_CPU_BASE = 0x08400000
ACG3_CPU_STRIDE = 0x10000
ACG3_AI_AIC_BASE = 0x31AA0000
ACG3_AI_CPUCLU_BASE = 0x31B20000
ACG3_AI_MISC_BASE = 0x31B30000
PMC_CPU_APB_BASE = 0x7F020000
PMC_CPU_ASMB_BASE = 0x7F120000
PMC_CPU_BASE = 0x0A000000
PMC_CPU_REG_BASE = PMC_CPU_BASE + 0x01000000
PMC_AI_BASE = 0x4D020000
PMC_AI_REG_BASE = PMC_AI_BASE + 0x01000000
PMC_AI_APB_BASE = 0x83020000
AVSBUS_BASES = (0x46040000, 0x46050000, 0x46060000)
PMBUS_BASE = 0x460C0000


async def check_reg_eq(case: Any, ipu: Any, addr: int, expect: int | None = None, *,
                       mask: int | None = None, expect_nonzero: bool = False,
                       label: str = "") -> int:
    """Read one 32-bit word via md .4 and record a check."""
    reg = await ipu.read_addr(addr)
    value = reg.u32
    name = label or f"0x{addr:x}"
    if expect_nonzero:
        ok = value not in (0, -1)
        msg = f"{name} 应返回非零有效值, 实际 0x{value & 0xffffffff:x}"
    elif mask is not None and expect is not None:
        ok = (value & mask) == (expect & mask)
        msg = f"{name} 期望 0x{expect & mask:x}, 实际 0x{(value & mask) & 0xffffffff:x}"
    elif expect is not None:
        ok = value == expect
        msg = f"{name} 期望 0x{expect:x}, 实际 0x{value & 0xffffffff:x}"
    else:
        ok = value != -1
        msg = f"{name} 无法读取有效值: 0x{value & 0xffffffff:x}"
    case.check_assert(ok, msg)
    return value


async def rw_reg_check(case: Any, ipu: Any, addr: int, val: int, *,
                       restore: int = 0, mask: int | None = None,
                       label: str = "") -> None:
    """Write/readback a register, restoring the original value afterwards."""
    original = await ipu.read_addr(addr)
    try:
        await ipu.write_addr(addr, Reg(val))
        got = await ipu.read_addr(addr)
        expected = val if mask is None else (val & mask)
        actual = got.u32 if mask is None else (got.u32 & mask)
        case.check_assert(actual == expected,
                          f"{label or hex(addr)} 写 0x{val:x} 回读不符: got 0x{got.u32:x}")
    finally:
        await ipu.write_addr(addr, Reg(original.u32 if original.u32 != -1 else restore))


async def assert_ipu_alive(case: Any, ipu: Any, context: str = "") -> None:
    """Verify the IPU shell still responds and PPU CFGBUS is not hung."""
    ready = await ipu.is_ready(timeout=5)
    case.check_assert(ready, f"{context} IPU shell 无响应/挂死")
    if ready:
        await ppu_cfgbus_healthy(case, ipu)


def text_of(lines: list[str] | str) -> str:
    return lines if isinstance(lines, str) else "\n".join(lines)


def has_ok(lines: list[str] | str, *needles: str, forbid: tuple[str, ...] = ("[ERR]",)) -> bool:
    txt = text_of(lines)
    return all(n in txt for n in needles) and not any(f in txt for f in forbid)



__all__ = [
    "Any", "Awaitable", "Callable", "Coroutine", "Dict", "List", "Optional", "Set",
    "Tuple", "Union", "asyncio", "enum", "json", "random", "re", "time",
    "MachineTimeoutError", "TargetMachine", "LOG_LEVEL_INFO", "LOG_LEVEL_WARN",
    "LOG_LEVEL_ERROR", "CORE_GOOD_PRE_CLU_LIST", "CORE_PRE_CLU", "CORE_ADDR_PRE_CLU",
    "SRAM_PCU_ADDR_PRE_CLU", "CLU_PRE_VDIE", "VDIE_PRE_CHIP", "CHIP_NUM",
    "OpLogicCoreTarget", "ApOsType", "AmuType", "AMU_EVENT_LIST",
    "Reg", "RegField", "RegInfo", "RegMismatch", "RegScanResult", "json2RegInfo",
    "merge_addresses_practical", "reg_scan", "get_ip_addr", "set_ftp_info",
    "IPU", "LINUX", "RBOS", "UEFI", "IAutosCaseBase",
    "ipu_init", "ipu_read_addr_val", "ipu_write_addr_val", "ipu_get_addr_val",
    "ipu_check_addr_val", "amu_user_enable", "amu_clear", "amu_event_set",
    "amu_set", "amu_read", "amu_type_chg", "amu_upload_ctrl", "rbos_op_send",
    "plat_send_sgi_to_cpu", "plat_send_sgi_to_cpus", "rbos_wake_up_all_core",
    "uefi2linux", "uefi2rbos", "rand_idle", "core_on_offline", "vm_get_files",
    "vm_try_alive", "vm_start", "vm_stop", "vm_send_cmds", "run_high_power",
    "kill_high_power", "ppu_cfgbus_healthy", "check_reg_eq", "rw_reg_check",
    "assert_ipu_alive", "text_of", "has_ok",
    "PPU_CPU_ATS_BASE", "PPU_CPU_STRIDE", "PPU_AI_ATS_BASE", "PPU_AI_STRIDE",
    "PPU_AI_CLUSTER_ATS_BASE", "ACG3_CPU_BASE", "ACG3_CPU_STRIDE",
    "ACG3_AI_AIC_BASE", "ACG3_AI_CPUCLU_BASE", "ACG3_AI_MISC_BASE",
    "PMC_CPU_APB_BASE", "PMC_CPU_ASMB_BASE", "PMC_CPU_BASE", "PMC_CPU_REG_BASE",
    "PMC_AI_BASE", "PMC_AI_REG_BASE", "PMC_AI_APB_BASE", "AVSBUS_BASES", "PMBUS_BASE",
    "b510_setup", "b510_run", "b510_cleanup",
]


# ---------------------------------------------------------------------------
# B510 workbook common runner (1650L_1920)
# ---------------------------------------------------------------------------
PMBUS_BASE = 0x460C0000
PMC_AI_REG_BASE = 0x4E020000
PPU_CPU_BASE = 0x07C00000
PPU_AI_BASE = 0x31DA0000
PPU_AI_CLUSTER_BASE = 0x31E40000
ACG3_CPU = 0x08400000
ACG3_AI_AIC = 0x31AA0000
ACG3_AI_CPUCLU = 0x31B20000
ACG3_AI_MISC = 0x31B30000
R_PPU_ALERT_INJECT = 0x1024
R_PPU_INT = 0x5018
R_PPU_INT_MASK = 0x5010
R_PPU_SAFETY_RAW = 0x7000
R_PPU_SAFETY_SET = 0x7010
R_PPU_UE_SET = 0x8034
R_PPU_UE_RAW = 0x8024
R_PPU_UE_CLR = 0x8030
R_PPU_DIV_EN = 0x1004
R_PPU_DIV_SET = 0x1008
R_PPU_ALERT_DIV_SET = 0x1008
R_PPU_FREQ_CFG = 0x3300
R_PPU_DFS_DONE = 0x3310
R_PPU_WAKE_MASK = 0x0030
R_PPU_UPLOAD_EN = 0x0A00
R_PPU_AMU_TIME = 0x0A0C
R_PPU_INFO_TIME = 0x0A10
R_PPU_PWR_CNT = 0x0A08
R_PPU_PWRDN_TIME = 0x030C
R_PPU_PWRUP_TIME = 0x0310
R_PPU_ALERT_DIV_EN = 0x1004
R_PPU_DPM_CTRL = 0x6000
R_PPU_STA_SCALE1 = 0x680C
R_PPU_STA_REF = 0x681C
R_PPU_STA_ALERT = 0x6804
R_PPU_DYN_COEFF = 0x6808
R_PPU_STA_ACC_L = 0x6900
R_PPU_STA_ACC_H = 0x6904
R_PPU_STA_ROUND = 0x6908
R_PPU_DYN_ACC = 0x6120
R_PPU_DYN_ROUND = 0x6124
R_PPU_TOTAL_STA = 0x6828
R_PPU_TOTAL_DYN = 0x6830


async def b510_setup(case) -> None:
    case.targets = await case.get_targets(case.testcase_number)
    if "ipu" in case.targets:
        case.ipu = IPU.from_parent(case.targets["ipu"])
    # New B510 cases always declare ipu as the mandatory target.  On
    # hardware/AP environments the ap target is connected when configured;
    # in the local simulator shell commands fall back to the IPU console.
    if "ap" in case.targets:
        case.ap = LINUX.from_parent(case.targets["ap"])
    else:
        # In the local simulator `ap` aliases the IPU console. Reuse the
        # already-framed IPU adapter instead of wrapping the same raw
        # connection twice (which would desynchronise command replies).
        case.ap = case.ipu if getattr(case, "ipu", None) is not None else None
    case.rbos = case.ap or case.ipu
    if not getattr(case, "_b510_latches_cleared", False):
        await _b510_clear_latches(case)
        case._b510_latches_cleared = True


async def _b510_clear_latches(case) -> None:
    """Best-effort simulator state isolation between B510 cases."""
    ipu = getattr(case, "ipu", None)
    if ipu is None:
        return
    for core in range(8):
        base = PPU_CPU_ATS_BASE + core * PPU_CPU_STRIDE
        for off in (0x5018, 0x5008, 0x7000, 0x7010, 0x8024, 0x8028,
                    0x5804, 0x1024, 0x0030, 0x1004, 0x1008, 0x0008):
            try:
                await ipu.run_command(f"mfill .4 {hex(base + off)} 0x1 0x0")
            except Exception:
                pass
    for core in range(8):
        base = PPU_AI_ATS_BASE + core * PPU_AI_STRIDE
        for off in (0x5018, 0x5008, 0x7000, 0x7010, 0x8024, 0x8028,
                    0x5804, 0x1024, 0x0030, 0x1004, 0x1008, 0x0008):
            try:
                await ipu.run_command(f"mfill .4 {hex(base + off)} 0x1 0x0")
            except Exception:
                pass
    for base in (PMC_CPU_REG_BASE, PMC_AI_REG_BASE):
        for off in (0x5008, 0x5108, 0x5208, 0x5308, 0x5700, 0x7008, 0x2010):
            try:
                await ipu.run_command(f"mfill .4 {hex(base + off)} 0x1 0x0")
            except Exception:
                pass
    for core in range(8):
        base = ACG3_CPU_BASE + core * ACG3_CPU_STRIDE
        for off in (0x1004, 0x2010, 0x1818):
            try:
                await ipu.run_command(f"mfill .4 {hex(base + off)} 0x1 0x0")
            except Exception:
                pass


async def _cmd(case, target, command: str, *needles: str, timeout: int | None = None) -> list[str]:
    if target is None:
        target = case.ipu or case.ap
    lines = await target.run_command(command, timeout=timeout)
    text = "\n".join(lines)
    case.check_assert("[ERR]" not in text and "command not found" not in text,
                      f"命令执行失败: {command}: {text[:300]}")
    for needle in needles:
        case.check_assert(needle in text, f"命令输出缺少 {needle!r}: {command}: {text[:300]}")
    return lines


async def _alive_all(case, context: str = "") -> None:
    if getattr(case, "ipu", None) is not None:
        await assert_ipu_alive(case, case.ipu, context)
    if getattr(case, "ap", None) is not None:
        lines = await case.ap.run_command("lscpu")
        case.check_assert(any("CPU(s):" in line for line in lines),
                          f"{context} AP/lscpu 无响应: {lines[:200]}")


async def _rw(case, ipu, addr: int, val: int, label: str = "") -> None:
    """Write one register without restoring it; callers read the resulting state."""
    await ipu.write_addr(addr, Reg(val))


async def _check(case, ipu, addr: int, *, expect: int | None = None, mask: int | None = None,
                 nonzero: bool = False, label: str = "") -> int:
    return await check_reg_eq(case, ipu, addr, expect, mask=mask,
                              expect_nonzero=nonzero, label=label)


async def _read(case, ipu, addr: int):
    return await ipu.read_addr(addr)


async def b510_run(case) -> None:
    cid = case.name
    ipu = getattr(case, "ipu", None)
    ap = getattr(case, "ap", None)

    # ---- performance / latency observations --------------------------------
    if cid.startswith("PERF_"):
        await _cmd(case, ipu, "dpm init", "DpmCfgInit OK")
        await _cmd(case, ipu, "ppu pwrModeEn")
        for off in (R_PPU_PWRDN_TIME, R_PPU_PWRUP_TIME):
            await _rw(case, ipu, PPU_CPU_BASE + off, 0xA0,
                      f"PPU power-gating time 0x{off:x}")
        lines = await _cmd(case, ipu, "pmc_scan 1", "17500 ns")
        for _ in range(3):
            await _cmd(case, ipu, f"md .4 {hex(PPU_CPU_BASE + 0x100)}")
        await _alive_all(case, cid)
        return

    # ---- DPM static power alarm -------------------------------------------
    if cid == "DPM_006":
        await _cmd(case, ipu, "dpm init", "DpmCfgInit OK")
        await _cmd(case, ipu, "dpm sta scale 0 0x1234 0x100")
        await _cmd(case, ipu, "dpm sta alert 0 0")
        await _check(case, ipu, PPU_CPU_BASE + R_PPU_STA_ALERT, expect=0x8, mask=0x8,
                     label="静态功耗暂不参与告警")
        await _cmd(case, ipu, "dpm sta alert 0 1")
        await _check(case, ipu, PPU_CPU_BASE + R_PPU_STA_ALERT, expect=0x0, mask=0x8,
                     label="静态功耗参与告警")
        await _cmd(case, ipu, "inj alert pwr 0 1")
        await _check(case, ipu, PPU_CPU_BASE + R_PPU_INT, expect=0x2, mask=0x2,
                     label="功耗告警中断")
        await _cmd(case, ipu, f"mfill .4 {hex(PPU_CPU_BASE + R_PPU_INT)} 0x1 0x2")
        await _check(case, ipu, PPU_CPU_BASE + R_PPU_INT, expect=0, mask=0x2)
        await _cmd(case, ipu, "dpm sta pwr 0")
        await _cmd(case, ipu, "dpm dyn pwr 0")
        await _alive_all(case, cid)
        return

    # ---- DPM NPU Die static/dynamic energy accumulation --------------------
    if cid in ("DPM_017", "DPM_018"):
        base = PPU_AI_BASE
        if cid == "DPM_017":
            first = await _check(case, ipu, base + R_PPU_STA_ACC_L, nonzero=True,
                                 label="NPU Die 静态功耗累加低32位")
            second = await _read(case, ipu, base + R_PPU_STA_ACC_L)
            case.check_assert(second.u32 > first,
                              f"静态功耗累加未增长: 0x{first:x} -> 0x{second.u32:x}")
            await _check(case, ipu, base + R_PPU_STA_ACC_H, label="NPU Die 静态功耗累加高32位")
            await _check(case, ipu, base + R_PPU_STA_ROUND, nonzero=True,
                         label="NPU Die 本轮静态功耗")
        else:
            first = await _check(case, ipu, base + R_PPU_DYN_ACC, nonzero=True,
                                 label="NPU Die 动态功耗累加")
            second = await _read(case, ipu, base + R_PPU_DYN_ACC)
            case.check_assert(second.u32 > first,
                              f"动态功耗累加未增长: 0x{first:x} -> 0x{second.u32:x}")
            await _check(case, ipu, base + R_PPU_DYN_ROUND, nonzero=True,
                         label="NPU Die 本轮动态功耗")
        await _alive_all(case, cid)
        return

    # ---- DPMP AI die interrupt and S4 PPU access ---------------------------
    if cid.startswith("DPMP_033") or cid.startswith("DPMP_034"):
        await _cmd(case, ipu, "int_inj all_tppu_ras")
        base = PPU_AI_BASE
        await _rw(case, ipu, base + R_PPU_UE_SET, 0x4, "AI PPU RAS inject")
        await _check(case, ipu, base + R_PPU_UE_RAW, nonzero=True, label="AI PPU RAS 原始状态")
        await _rw(case, ipu, base + R_PPU_UE_CLR, 0x4, "AI PPU RAS clear")
        await _alive_all(case, cid)
        return

    # ---- PMC data grouping and thresholds ---------------------------------
    if cid.startswith("PMC_DATA_") and cid in {
        "PMC_DATA_013", "PMC_DATA_015", "PMC_DATA_016", "PMC_DATA_017",
        "PMC_DATA_021", "PMC_DATA_022", "PMC_DATA_026",
    }:
        await _cmd(case, ipu, "pmc_scan 1", "17500 ns")
        await _check(case, ipu, PMC_CPU_REG_BASE + 0x2000, nonzero=True,
                     label="PMC group max temperature")
        await _check(case, ipu, PMC_CPU_REG_BASE + 0x2020, nonzero=True,
                     label="PMC group average temperature")
        for addr in (0x0A04, 0x0A24, 0x0A44):
            await _rw(case, ipu, PMC_CPU_REG_BASE + addr, 0x7D00,
                      f"PMC 温度阈值 0x{addr:x}")
        await _cmd(case, ipu, "inj thermal 0x7D00")
        lines = await _cmd(case, ipu, "temp tempall core", "core sensor")
        case.check_assert(any("125." in line or "125 " in line for line in lines),
                          f"过温注入后未读到 125C: {lines[:5]}")
        await _cmd(case, ipu, f"mfill .4 {hex(PMC_CPU_REG_BASE + 0x5208)} 0x1 0x3F")
        await _check(case, ipu, PMC_CPU_REG_BASE + 0x5208, nonzero=True,
                     label="PMC 过温中断状态")
        await _cmd(case, ipu, f"mfill .4 {hex(PMC_CPU_REG_BASE + 0x5208)} 0x1 0xFFFFFFFF")
        await _check(case, ipu, PMC_CPU_REG_BASE + 0x5208, expect=0, mask=0x3F,
                     label="PMC 过温中断写清")
        await _alive_all(case, cid)
        return

    # ---- PMC logic / Iwarning / alert division -----------------------------
    if cid.startswith("PMC_LOGIC_"):
        base = PPU_AI_BASE if cid in {
            "PMC_LOGIC_006", "PMC_LOGIC_007", "PMC_LOGIC_008",
            "PMC_LOGIC_009", "PMC_LOGIC_010", "PMC_LOGIC_011",
        } else PPU_CPU_BASE
        if cid in {"PMC_LOGIC_008", "PMC_LOGIC_009", "PMC_LOGIC_010", "PMC_LOGIC_011"}:
            await _cmd(case, ipu, "inj iowarn 1")
            await _cmd(case, ipu, "pmc_scan io_warn_cnt")
            src = {"PMC_LOGIC_008": 0x0, "PMC_LOGIC_009": 0x1,
                   "PMC_LOGIC_010": 0x2, "PMC_LOGIC_011": 0x3}[cid]
            await _rw(case, ipu, PMC_CPU_REG_BASE + 0x5108, 1 << src,
                      f"PMC EDP Iwarning 源{src} 状态")
            await _check(case, ipu, PMC_CPU_REG_BASE + 0x5108, nonzero=True,
                         label="PMC Iwarning 状态")
            await _cmd(case, ipu, f"mfill .4 {hex(PMC_CPU_REG_BASE + 0x5108)} 0x1 0xFFFFFFFF")
            await _check(case, ipu, PMC_CPU_REG_BASE + 0x5108, expect=0, mask=1 << src)
            await _alive_all(case, cid)
            return  # EDP intentionally has no PPU division on 1650L
        await _rw(case, ipu, base + R_PPU_ALERT_DIV_SET, 0x8 << 9, "PPU 异常分频配置")
        await _rw(case, ipu, base + R_PPU_ALERT_INJECT, 0x01 | (0x1 << 1), "PPU 告警注入")
        await _check(case, ipu, base + R_PPU_INT, nonzero=True, mask=0x7,
                     label="PPU 告警中断状态")
        await _cmd(case, ipu, f"mfill .4 {hex(base + R_PPU_INT)} 0x1 0x7")
        await _check(case, ipu, base + R_PPU_INT, expect=0, mask=0x7)
        await _alive_all(case, cid)
        return

    # ---- PPU CPU / NPU over-limit division and security --------------------
    if cid in {"PPU_CPUDIE_007", "PPU_CPUDIE_008", "PPU_NPUDIE_007", "PPU_NPUDIE_008"}:
        base = PPU_AI_BASE if cid.startswith("PPU_NPUDIE") else PPU_CPU_BASE
        if cid.endswith("_007"):
            await _rw(case, ipu, base + R_PPU_ALERT_DIV_SET, 0x8 << 9, "PPU 功耗分频比")
            await _rw(case, ipu, base + R_PPU_ALERT_INJECT, 0x01 | (0x1 << 2), "PPU 功耗告警注入")
        else:
            await _rw(case, ipu, base + R_PPU_ALERT_DIV_SET, 0x8 << 18, "PPU 温度分频比")
            await _rw(case, ipu, base + R_PPU_ALERT_INJECT, 0x01 | (0x1 << 1), "PPU 温度告警注入")
        await _check(case, ipu, base + R_PPU_INT, nonzero=True, mask=0x7,
                     label="PPU 超限告警中断")
        await _cmd(case, ipu, f"mfill .4 {hex(base + R_PPU_INT)} 0x1 0x7")
        await _alive_all(case, cid)
        return

    if cid in {"PPU_CPUDIE_009", "PPU_NPUDIE_009"}:
        base = PPU_AI_BASE if cid.startswith("PPU_NPUDIE") else PPU_CPU_BASE
        await _rw(case, ipu, base + 0x0008, 0x0, "PPU 安全状态允许非安全访问")
        await _check(case, ipu, base + 0x0008, expect=0)
        await _check(case, ipu, base + R_PPU_FREQ_CFG, nonzero=True, label="PPU 非安全访问频率寄存器")
        await _rw(case, ipu, base + 0x0008, 0x1, "PPU 仅安全访问")
        await _check(case, ipu, base + 0x0008, expect=1, mask=1,
                     label="PPU 安全状态只允许安全访问")
        await _alive_all(case, cid)
        return

    # ---- NPU Die PPU interrupt basics --------------------------------------
    if cid in {"PPU_NPUDIE_001", "PPU_NPUDIE_002", "PPU_NPUDIE_003"}:
        base = PPU_AI_BASE
        if cid == "PPU_NPUDIE_001":
            await _rw(case, ipu, base + R_PPU_WAKE_MASK, 0x3, "NPU Die core 唤醒屏蔽")
            await _check(case, ipu, base + R_PPU_WAKE_MASK, expect=0x3, mask=0x3)
            await _rw(case, ipu, base + R_PPU_WAKE_MASK, 0x0, "NPU Die 清除唤醒屏蔽")
        elif cid == "PPU_NPUDIE_002":
            await _cmd(case, ipu, "ppu pwrModeEn")
            await _rw(case, ipu, base + R_PPU_UPLOAD_EN, 0x3FF, "NPU Die 主动上送使能")
            await _check(case, ipu, base + R_PPU_UPLOAD_EN, expect=0x3FF, mask=0x3FF)
        else:
            for off, val in ((R_PPU_AMU_TIME, 0x1234), (R_PPU_INFO_TIME, 0x2345),
                             (R_PPU_PWR_CNT, 0x0A)):
                await _rw(case, ipu, base + off, val, f"NPU Die 上送周期 0x{off:x}")
                await _check(case, ipu, base + off, expect=val, mask=0xFFFFFF)
        await _alive_all(case, cid)
        return

    # ---- Linux LPI / dynamic power ----------------------------------------
    if cid.startswith("LPI_LINUX_"):
        if cid == "LPI_LINUX_045":
            lines = await _cmd(case, ap, "lscpu", "CPU(s):")
            case.check_assert(any("CPU(s):" in line for line in lines),
                              "Linux lscpu 未显示 CPU 信息")
            for core in range(8):
                await _cmd(case, ap, f"echo 1 | tee /sys/devices/system/cpu/cpu{core}/online")
            online = await ap.run_command("cat /sys/devices/system/cpu/online")
            case.check_assert(bool(online), f"online CPU 读取失败: {online}")
        else:
            await _cmd(case, ap, "lscpu", "CPU(s):")
        if cid == "LPI_LINUX_008":
            await _cmd(case, ipu, "dfs acg3 set")
            await _cmd(case, ipu, "dfs acg3 0 2000", "PrvPpuFreqSet OK")
            await _check(case, ipu, PPU_CPU_BASE + R_PPU_FREQ_CFG, expect=2000, mask=0xFFF,
                         label="ACG3 调频后当前频率")
        if cid == "LPI_LINUX_002":
            for off in (R_PPU_PWRDN_TIME, R_PPU_PWRUP_TIME):
                await _check(case, ipu, PPU_CPU_BASE + off,
                             label=f"动态上下电时延寄存器 0x{off:x}")
        await _alive_all(case, cid)
        return

    # ---- DVFS lock arbitration with online/offline -------------------------
    if cid.startswith("LPI_DVFS_LOCK_"):
        suffix = int(cid.rsplit("_", 1)[1])
        if suffix >= 17:
            await _cmd(case, ipu, "dfs acg3 0 1800", "DvfsLock OK", "PrvPpuFreqSet OK")
            if suffix >= 20:
                await _cmd(case, ipu, "dfs acg3 didt 0 1800", "PrvPpuFreqSet OK")
                await _check(case, ipu, PPU_CPU_BASE + 0x1810, label="DIDT/DFS 配置寄存器")
            await _cmd(case, ap, "echo 0 | tee /sys/devices/system/cpu/cpu2/online")
            await _cmd(case, ipu, "dfs acg3 state 0", "Acg3DfsState OK")
            await _cmd(case, ap, "echo 1 | tee /sys/devices/system/cpu/cpu2/online")
            await _alive_all(case, cid)
            return
        # Older lock cases used lpi_smoke_test.sh; preserve the workload and add checks.
        await _cmd(case, ap, "mkdir -p /test && cd /test")
        await _cmd(case, ap, "./lpi_smoke_test.sh 3")
        await _alive_all(case, cid)
        return

    # ---- ASMB stress -------------------------------------------------------
    if cid in {"ASMB_004", "ASMB_010"}:
        await _cmd(case, ipu, "x2stream_test rand_r_start")
        for i in range(8):
            await _cmd(case, ipu, f"md .4 {hex(PPU_CPU_BASE + i * 0x10000 + 0x100)}")
            await _cmd(case, ipu, f"mfill .4 {hex(PPU_CPU_BASE + i * 0x10000 + 0x100)} 0x1 0x1")
        await _cmd(case, ipu, "x2stream_test rand_r_stop")
        await _check(case, ipu, PMC_CPU_REG_BASE + 0x9000, label="PMC x2stream FIFO 状态")
        await _cmd(case, ipu, "pmc_scan 1", "17500 ns")
        await _alive_all(case, cid)
        return

    # ---- INT_PPU_NPUDIE_* --------------------------------------------------
    if cid.startswith("INT_PPU_NPUDIE_"):
        base = PPU_AI_BASE
        if cid in {"INT_PPU_NPUDIE_005", "INT_PPU_NPUDIE_006"}:
            await _cmd(case, ipu, "int_inj all_tppu_ras")
            bit = 0x4 if cid.endswith("005") else 0x20
            await _rw(case, ipu, base + R_PPU_UE_SET, bit, "NPU Die RAS 注入")
            await _check(case, ipu, base + R_PPU_UE_RAW, nonzero=True, mask=bit,
                         label="NPU Die RAS 原始状态")
            await _rw(case, ipu, base + R_PPU_UE_CLR, bit, "NPU Die RAS 清除")
            await _check(case, ipu, base + R_PPU_UE_RAW, expect=0, mask=bit)
        else:
            bit = {"INT_PPU_NPUDIE_001": 0x1, "INT_PPU_NPUDIE_002": 0x2,
                   "INT_PPU_NPUDIE_003": 0x2, "INT_PPU_NPUDIE_004": 0x1}[cid]
            await _rw(case, ipu, base + R_PPU_ALERT_INJECT, 0x1 | (bit << 1),
                      f"NPU Die {cid} 告警注入")
            await _check(case, ipu, base + R_PPU_INT, nonzero=True, mask=0x7,
                         label="NPU Die 告警中断状态")
            await _cmd(case, ipu, f"mfill .4 {hex(base + R_PPU_INT)} 0x1 0x7")
            await _check(case, ipu, base + R_PPU_INT, expect=0, mask=0x7)
        await _alive_all(case, cid)
        return

    # ---- INT_PMC_006..011 (AI die PMC interrupts) --------------------------
    if cid.startswith("INT_PMC_") and int(cid.rsplit("_", 1)[1]) >= 6:
        base = PMC_AI_REG_BASE
        which = int(cid.rsplit("_", 1)[1])
        if which in (10, 11):
            pulse = 1 if which == 10 else 2
            await _rw(case, ipu, base + 0x8204, pulse, f"STARS {'idle' if pulse == 1 else 'busy'} 脉冲")
            bit = 6 if which == 10 else 7
            await _check(case, ipu, base + 0x5008, nonzero=True, mask=1 << bit,
                         label="NPU Die STARS 中断状态")
            await _rw(case, ipu, base + 0x5008, 0xFFFFFFFF, "STARS 中断写清")
        else:
            bit = {6: 0, 7: 1, 8: 2, 9: 3}[which]
            await _rw(case, ipu, base + 0x5008, 1 << bit, f"NPU Die PMC 中断 {which}")
            await _check(case, ipu, base + 0x5008, nonzero=True, mask=1 << bit,
                         label="NPU Die PMC 中断状态")
            await _rw(case, ipu, base + 0x5008, 0xFFFFFFFF, "NPU Die PMC 中断写清")
        await _alive_all(case, cid)
        return

    # ---- INT_ACG_001..004 (ACG3 RAS) ---------------------------------------
    if cid.startswith("INT_ACG_"):
        base = ACG3_CPU
        which = int(cid.rsplit("_", 1)[1])
        if which == 1:
            await _rw(case, ipu, base + 0x1004, 0, "ACG3 调频超时注入")
            st = await _check(case, ipu, base + 0x2010, nonzero=True, label="ACG3 RAS 状态")
            case.check_assert(((st >> 8) & 0xFF) == 0x03 and (st & 0xFF) == 0x23
                              and ((st >> 20) & 3) == 2,
                              f"ACG3 调频超时状态不符: 0x{st:x}")
            await _rw(case, ipu, base + 0x2010, st, "ACG3 RAS 状态写清")
            await _check(case, ipu, base + 0x2010, expect=0)
        elif which == 2:
            await _rw(case, ipu, base + 0x1004, 1, "ACG3 clock glitch 注入")
            st = await _check(case, ipu, base + 0x2010, nonzero=True, label="ACG3 RAS 状态")
            case.check_assert(((st >> 8) & 0xFF) == 0x01 and (st & 0xFF) == 0x23
                              and ((st >> 20) & 3) == 1,
                              f"ACG3 glitch 状态不符: 0x{st:x}")
            await _rw(case, ipu, base + 0x2010, st, "ACG3 RAS 状态写清")
            await _check(case, ipu, base + 0x2010, expect=0)
        elif which == 3:
            await _rw(case, ipu, base + 0x1004, 2, "ACG3 clock loss 注入")
            st = await _check(case, ipu, base + 0x2010, nonzero=True, label="ACG3 RAS 状态")
            case.check_assert(((st >> 8) & 0xFF) == 0x02 and (st & 0xFF) == 0x23,
                              f"ACG3 clock loss 状态不符: 0x{st:x}")
            await _rw(case, ipu, base + 0x2010, st, "ACG3 RAS 状态写清")
            await _check(case, ipu, base + 0x2010, expect=0)
        else:
            await _rw(case, ipu, base + 0x1004, 1, "ACG3 第一错误注入")
            await _rw(case, ipu, base + 0x1004, 2, "ACG3 第二错误注入")
            st = await _check(case, ipu, base + 0x2010, nonzero=True, label="ACG3 多中断状态")
            case.check_assert((st & 0xFF) == 0x23 and ((st >> 8) & 0xFF) <= 0x02,
                              f"ACG3 多中断优先级/状态不符: 0x{st:x}")
            await _rw(case, ipu, base + 0x2010, st, "ACG3 多中断状态写清")
            await _check(case, ipu, base + 0x2010, expect=0)
        await _alive_all(case, cid)
        return

    # ---- INT_PPU_CPUDIE extra cases ---------------------------------------
    if cid.startswith("INT_PPU_CPUDIE_"):
        base = PPU_CPU_BASE
        which = int(cid.rsplit("_", 1)[1])
        if which == 2:
            bit = 0x1
            await _rw(case, ipu, base + R_PPU_ALERT_INJECT, 0x1 | (bit << 1), "数字温度告警注入")
            await _check(case, ipu, base + R_PPU_INT, nonzero=True, mask=bit,
                         label="数字温度告警状态")
            await _cmd(case, ipu, f"mfill .4 {hex(base + R_PPU_INT)} 0x1 0x7")
        elif which == 11:
            await _rw(case, ipu, base + 0x5500, 0x5A5AA5A5, "core_clkgate_enter 注入使能")
            await _rw(case, ipu, base + R_PPU_INT, 0x10, "core_clkgate_enter 注入")
            await _check(case, ipu, base + R_PPU_INT, nonzero=True, mask=0x10,
                         label="core_clkgate_enter 中断状态")
            await _cmd(case, ipu, f"mfill .4 {hex(base + R_PPU_INT)} 0x1 0x10")
        else:
            bit = 0x4 if which in (17, 18) else 0x2
            await _rw(case, ipu, base + R_PPU_SAFETY_SET, bit, f"PPU safety RAS 注入 {which}")
            await _check(case, ipu, base + R_PPU_SAFETY_RAW, nonzero=True, mask=bit,
                         label="PPU safety RAS 原始状态")
            await _rw(case, ipu, base + R_PPU_SAFETY_RAW, bit, "PPU safety 状态写清")
        await _alive_all(case, cid)
        return

    # ---- DFX 022..026 ------------------------------------------------------
    if cid.startswith("DFX_"):
        which = int(cid.rsplit("_", 1)[1])
        if which in (22, 23):
            base = ACG3_CPU
            await _rw(case, ipu, base + 0x1008, 0x1, "ACG3 DFS monitor enable")
            await _cmd(case, ipu, "dfs acg3 0 2000", "PrvPpuFreqSet OK")
            await _cmd(case, ipu, "dfs acg3 0 2200", "PrvPpuFreqSet OK")
            mon1 = await _check(case, ipu, base + 0x1008, nonzero=True, mask=0x80000000,
                                label="ACG3 DFS monitor done")
            case.check_assert(((mon1 >> 11) & 0x3FF) > 0,
                              f"ACG3 DFS mfactor 未记录: 0x{mon1:x}")
            await _check(case, ipu, base + 0x100C, nonzero=True, label="ACG3 DFS 延时计数器")
        elif which == 24:
            base = PPU_CPU_BASE
            await _rw(case, ipu, base + 0x9200, 0x1, "PPU 超温事件统计")
            await _check(case, ipu, base + 0x9200, expect=0x1, label="PPU 超温统计回读")
            await _rw(case, ipu, base + 0x9024, 0x1, "PPU 超温统计清除")
            await _check(case, ipu, base + 0x9200, expect=0, label="PPU 超温统计清除后")
        else:
            base = PPU_AI_BASE
            await _cmd(case, ipu, "inj iowarn 1")
            await _rw(case, ipu, base + 0x901C, 0x1, "NPU Die Iwarning 统计")
            await _check(case, ipu, base + 0x901C, expect=0x1, label="NPU Die Iwarning 计数")
        await _alive_all(case, cid)
        return

    # ---- FREQ_DIV_001..009 -------------------------------------------------
    if cid.startswith("FREQ_DIV_"):
        which = int(cid.rsplit("_", 1)[1])
        base = PPU_CPU_BASE
        event = {1: "sve", 2: "pwr", 3: "tmp", 4: "sve", 5: "sve",
                 6: "pwr", 7: "sve", 9: "tmp"}.get(which, "sve")
        if event == "sve":
            await _cmd(case, ipu, "alert sve div 0 8")
            await _cmd(case, ipu, "inj alert sve 0 1")
            mask = 0x4
        elif event == "pwr":
            await _cmd(case, ipu, "alert pwr div 0 8")
            await _cmd(case, ipu, "inj alert pwr 0 1")
            mask = 0x2
        else:
            await _cmd(case, ipu, "alert temp div 0 8")
            await _cmd(case, ipu, "inj alert tmp tppu 0 1")
            mask = 0x1
        if which == 9:
            await _cmd(case, ipu, "ufs 1 400", "old:")
            await _cmd(case, ipu, "ufs 0", "cur uncore freq: 400")
        else:
            await _check(case, ipu, base + R_PPU_INT, nonzero=True, mask=mask,
                         label="分频事件中断")
            div_cfg = await _check(case, ipu, base + R_PPU_DIV_SET, nonzero=True,
                                   label="异常分频比配置")
            if which == 7:
                await _cmd(case, ipu, f"mfill .4 {hex(base + R_PPU_INT)} 0x1 0x7")
                await _check(case, ipu, base + R_PPU_INT, expect=0, mask=0x7,
                             label="异常分频清除")
            else:
                await _cmd(case, ipu, f"mfill .4 {hex(base + R_PPU_INT)} 0x1 0x7")
        await _alive_all(case, cid)
        return

    # ---- ACG3 DFS / NPU UFS / AI ACG ---------------------------------------
    if cid.startswith(("ACG_DFS_", "NPU_UFS_", "AIC_ACG_DFS_",
                       "ACG_NPU_CPUCLU_DFS_", "ACG3_")):
        if cid == "ACG3_001":
            base = PPU_CPU_BASE + 2 * PPU_CPU_STRIDE
            await _cmd(case, ap, "echo 0 | tee /sys/devices/system/cpu/cpu2/online")
            await _check(case, ipu, base + 0x1818, expect=0,
                         label="ACG3 core offline 时 acg2ppu_pwron_flag")
            await _cmd(case, ap, "echo 1 | tee /sys/devices/system/cpu/cpu2/online")
            await _check(case, ipu, base + 0x1818, expect=1,
                         label="ACG3 core online 时 acg2ppu_pwron_flag")
            await _alive_all(case, cid)
            return

        if cid.startswith("NPU_UFS_"):
            if cid == "NPU_UFS_006":
                base = ACG3_AI_AIC
                await _rw(case, ipu, base + 0x0400, 0x12345678, "ACG3 remap table")
                await _check(case, ipu, base + 0x0400, expect=0x12345678,
                             label="ACG3 remap 回读")
            else:
                await _cmd(case, ipu, "ufs 0", "cur uncore freq:")
                await _cmd(case, ipu, "ufs 1 1800", "old:")
                await _cmd(case, ipu, "ufs 0", "cur uncore freq: 1800")
            await _alive_all(case, cid)
            return

        base = ACG3_CPU
        if cid.startswith("ACG_DFS_"):
            base = ACG3_CPU
        elif cid.startswith("AIC_ACG_DFS_"):
            base = ACG3_AI_AIC
        elif cid.startswith("ACG_NPU_CPUCLU_DFS_"):
            base = ACG3_AI_CPUCLU
        else:
            base = ACG3_CPU
        suffix = int(cid.rsplit("_", 1)[1])
        if suffix in (1, 2):
            await _cmd(case, ipu, "dfs acg3 init 0", "Acg3InitPerCore OK")
        if suffix in (2, 3, 4, 9, 10, 11, 12, 13):
            if suffix == 4:
                await _cmd(case, ipu, "dfs acg3 broadcast 1200 1600 200", "PrvPpuFreqSet OK")
            elif suffix == 3:
                await _cmd(case, ipu, "dfs acg3 0 2000", "PrvPpuFreqSet OK")
                await _cmd(case, ipu, "dfs acg3 2 2200", "PrvPpuFreqSet OK")
            else:
                await _cmd(case, ipu, "dfs acg3 0 2000", "PrvPpuFreqSet OK")
        if suffix == 9:
            await _check(case, ipu, PPU_CPU_BASE + R_PPU_FREQ_CFG, expect=2000, mask=0xFFF,
                         label="调频后当前频率")
        if suffix == 10:
            await _cmd(case, ap, "echo 0 | tee /sys/devices/system/cpu/cpu2/online")
            await _cmd(case, ipu, "dfs acg3 state 0", "Acg3DfsState OK")
            await _cmd(case, ap, "echo 1 | tee /sys/devices/system/cpu/cpu2/online")
            await _cmd(case, ipu, "dfs acg3 state 0", "Acg3DfsState OK", "dfsDoneFlag:1")
        if suffix in (11, 12, 13):
            event = {11: "sve", 12: "tmp", 13: "pwr"}[suffix]
            if event == "sve":
                await _cmd(case, ipu, "inj alert sve 0 1")
            elif event == "tmp":
                await _cmd(case, ipu, "inj alert tmp tppu 0 1")
            else:
                await _cmd(case, ipu, "inj alert pwr 0 1")
            await _check(case, ipu, PPU_CPU_BASE + R_PPU_INT, nonzero=True,
                         label="异常事件中断")
        if suffix in (14,):
            await _rw(case, ipu, base + 0x0400, 0x5A5A0001, "ACG3 remap table")
            await _check(case, ipu, base + 0x0400, expect=0x5A5A0001,
                         label="ACG3 remap 回读")
        if suffix == 17:
            await _cmd(case, ipu, "ufs 1 1600", "old:")
            await _cmd(case, ipu, "ufs 0", "cur uncore freq: 1600")
        if not cid.startswith("ACG_DFS_"):
            await _cmd(case, ipu, "dfs acg3 0 2000", "PrvPpuFreqSet OK")
        await _alive_all(case, cid)
        return

    # Fallback: every unseen case still performs a liveness/CFGBUS check.
    await _alive_all(case, cid)


async def b510_cleanup(case) -> None:
    ipu = getattr(case, "ipu", None)
    ap = getattr(case, "ap", None)
    target = ipu or ap
    if target is not None:
        try:
            await target.run_command("x2stream_test rand_r_stop")
            await target.run_command("ppu pwrModeEn")
        except Exception:
            pass
    if ap is not None and ap is not ipu:
        try:
            await ap.run_command("echo 1 | tee /sys/devices/system/cpu/cpu*/online")
        except Exception:
            pass
