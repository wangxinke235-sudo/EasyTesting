"""Telnet server emulating the 1650L_1920 IPU firmware shell.

Output strings mirror LowPower/Kunpeng/1650_V200 (branch 1650L_1920/main):
- prompt: `Huawei LiteOS # `
- md/mfill format from dfx/shellCmd.c
- commands registered by app/coco/coco_test.c (1650L subset)
"""
from __future__ import annotations

import asyncio
import fnmatch
import posixpath
import re
import shlex
import telnetlib3

from .state import (
    CPPCS_PER_CORE, NUM_TOTAL_TOP_BPPU, NUM_TOTAL_TOP_PCU, NUM_TOTAL_TOP_PPU,
    PMC_CPU_BASE, PMCDATA_ADDR, R_ALERT_DIV_SET, R_AMU_INFO_EN, R_ANALOG_TEMP_TH,
    R_CRG_DIV_SET1, R_CUR_DIV_FREQ_CFG, R_DFX_SYS_STATUS, R_FREQ_CNT,
    R_CRG_FREQ_SET0, R_DPM_CTRL_EN, R_PPU_INT, R_SEND_STATUS,
    R_SW_DFS_DONE, TJ_MAX_OFFSETS, SimState, celsius_to_raw, tsensor_transform,
)

PROMPT = "Huawei LiteOS # "
DEFAULT_FREQ = 1600
PPU_ATS0 = 0x04000000 + 0x03C00000
TSENSOR_TOP = 0x04000000 + 0x03D00000
TJ_MAX_NAMES = {
    0x9280: "BOT_UNCORE", 0x9284: "CPU", 0x9288: "TOP_UNCORE",
    0x928C: "AIC", 0x9290: "HBMPHY", 0x9294: "SIO", 0x9298: "HBM",
}
IPU_COMMANDS = {
    "md", "mfill", "init", "pmc_scan", "temp", "cur_freq", "dpm_pwr",
    "pmc_stat", "amu", "thermal", "inj", "dpm", "dfs", "alert", "didt",
    "ppu", "pcu", "ufs", "wdg_starve", "wdg", "ecc_inject", "x2stream_test",
    "coco_press", "simctl", "int_inj", "int", "pmbus", "avsbus", "dvs",
    "send", "sends", "djmem", "set", "try", "cpu", "power", "float",
}


def _dec(s: str) -> int:
    s = s.strip()
    i = 0
    while i < len(s) and s[i].isdigit():
        i += 1
    return int(s[:i]) if i else 0


def _dec_signed(s: str) -> int:
    s = s.strip()
    return -_dec(s[1:]) if s.startswith("-") else _dec(s)


def _hex(s: str) -> int:
    s = s.strip()
    if s.lower().startswith("0x"):
        s = s[2:]
    out = 0
    for ch in s:
        if ch in "0123456789abcdefABCDEF":
            out = out * 16 + int(ch, 16)
        else:
            break
    return out


def _width(tok: str, default: int = 1) -> int:
    if "." in tok:
        w = _dec(tok.split(".", 1)[1])
        return w or default
    return default


def _celsius(raw: int) -> int:
    i, f, neg = tsensor_transform(raw)
    tenths = int(i * 10 + (f * 10) / 256)
    if neg:
        tenths = -tenths
    return (tenths - 2732) // 10


class FirmwareSim:
    """Command evaluator + telnet shell."""

    def __init__(self, state: SimState | None = None) -> None:
        self.state = state or SimState(seed=0x1650)
        self.boot_log = self._boot_lines()

    @staticmethod
    def _boot_lines() -> list[str]:
        return [
            "--------------------------------------------------------------",
            "",
            "---abc--build time: Dec 18 2026 22:36:00-----",
            "",
            "## prvCommandLineInterfaceSetup end ##",
            "Chip Info good_cluster_num:2",
            "Chip Info good core num:8",
            "DrvInit",
            "start wdg task",
            "start coco task",
            "Coco task enabled",
            "0.9 * 10 result is 0x9",
            "0.99 * 100 result is 0x63",
            "0.9999999*10000000 result is 0x98967f",
            "float test successed!",
        ]

    def handle(self, line: str) -> list[str]:
        line = line.strip()
        if not line:
            return []
        first = line.split(None, 1)[0]
        if first == "md":
            rest = line.split(None, 2)
            ipu = not (len(rest) > 1 and rest[1] in ("-d", "-D"))
        elif first == "mw":
            ipu = False
        else:
            ipu = first in IPU_COMMANDS
        if ipu:
            return self._handle_ipu(line)
        return self._handle_shell(line)

    def _handle_ipu(self, line: str) -> list[str]:
        try:
            argv = shlex.split(line)
        except ValueError:
            argv = line.split()
        cmd, args = argv[0], argv[1:]
        fn = getattr(self, f"_cmd_{cmd}", None)
        if fn is None:
            return [f"{cmd}:command not found"]
        try:
            return fn(args)
        except Exception as exc:  # keep console alive
            return [f"[ERR]sim '{cmd}' raised {type(exc).__name__}: {exc}"]

    # ---- lightweight AP/Linux/RBOS shell ---------------------------------
    @staticmethod
    def _split_shell(line: str) -> list[str]:
        """Split top-level &&, || and ; while respecting quotes and backticks."""
        parts: list[str] = []
        buf: list[str] = []
        quote = ""
        depth = 0
        i = 0
        while i < len(line):
            ch = line[i]
            if quote:
                buf.append(ch)
                if ch == quote:
                    quote = ""
                i += 1
                continue
            if ch in "'\"":
                quote = ch
                buf.append(ch)
                i += 1
                continue
            if ch == "`":
                quote = ch
                buf.append(ch)
                i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")" and depth:
                depth -= 1
            if depth == 0:
                if ch == "&" and i + 1 < len(line) and line[i + 1] == "&":
                    parts.append("".join(buf)); buf = []; i += 2; continue
                if ch in "|;" and i + 1 < len(line) and line[i + 1] == "|":
                    parts.append("".join(buf)); buf = []; i += 2; continue
                if ch == ";":
                    parts.append("".join(buf)); buf = []; i += 1; continue
            buf.append(ch)
            i += 1
        parts.append("".join(buf))
        return [p.strip() for p in parts if p.strip()]

    @staticmethod
    def _split_pipeline(line: str) -> list[str]:
        parts: list[str] = []
        buf: list[str] = []
        quote = ""
        i = 0
        while i < len(line):
            ch = line[i]
            if quote:
                buf.append(ch)
                if ch == quote:
                    quote = ""
                i += 1
                continue
            if ch in "'\"`":
                quote = ch
                buf.append(ch)
                i += 1
                continue
            if ch == "|" and not (i + 1 < len(line) and line[i + 1] == "|"):
                parts.append("".join(buf)); buf = []; i += 1; continue
            buf.append(ch)
            i += 1
        parts.append("".join(buf))
        return [p.strip() for p in parts if p.strip()]

    def _resolve(self, path: str) -> str:
        path = path.strip().strip("'\"")
        if not path:
            return self.state.ap_cwd
        if not path.startswith("/"):
            path = posixpath.join(self.state.ap_cwd, path)
        return posixpath.normpath(path)

    def _handle_shell(self, line: str) -> list[str]:
        line = line.strip()
        if line.startswith("while "):
            m = re.search(r"\bdo\b(.*?)(?:;\s*)?\bdone\b", line, re.S)
            body = m.group(1).strip().rstrip("&") if m else ""
            if body:
                return self._handle_shell(body)
            return []
        if line.startswith("(") and line.endswith(")") or (line.startswith("(") and line.endswith(") &")):
            inner = line.strip("() ").rstrip("&").strip()
            return self._handle_shell(inner) if inner else []
        line = re.sub(r"\s*&\s*$", "", line)
        out: list[str] = []
        for part in self._split_shell(line):
            out.extend(self._handle_shell_pipeline(part))
        return out

    def _handle_shell_pipeline(self, part: str) -> list[str]:
        parts = self._split_pipeline(part)
        if len(parts) > 1:
            joined = " | ".join(parts)
            if "ps" in parts[0] and "wc -l" in joined:
                return ["0"]
            if "cpuinfo" in joined and "wc -l" in joined:
                return [str(self.state.core_count)]
            if "cpuidle" in joined and "usage" in joined:
                return ["0"] * self.state.core_count
            if parts[0].startswith("echo ") and "tee" in parts[1]:
                val = parts[0][5:].strip().strip("'\"")
                dest = parts[1].split()[-1]
                self._apply_write_dest(dest, val)
                return [val]
            if "cat" in parts[0] and "wc -l" in joined:
                return [str(len(self._shell_simple(parts[0])))]
            return []
        return self._shell_simple(parts[0])

    def _apply_write_dest(self, dest: str, val: str) -> None:
        dest = dest.strip().strip("'\"")
        if "/cpu" in dest and dest.endswith("/online"):
            mt = re.search(r"cpu(?:\*|\d+)/online$", dest)
            if mt and dest.endswith("cpu*/online"):
                for cid in self.state.ap_cpu_online:
                    self.state.ap_cpu_online[cid] = _dec(val)
            else:
                m = re.search(r"cpu(\d+)/online", dest)
                if m:
                    self.state.ap_cpu_online[_dec(m.group(1))] = _dec(val)
        elif "cpuidle/state" in dest and dest.endswith("/disable"):
            m = re.search(r"cpuidle/state(\d+)/disable", dest)
            if m:
                self.state.lpi_disable[_dec(m.group(1))] = _dec(val)
        elif dest.endswith("/proc/sysrq-trigger"):
            if val.strip() == "c":
                self.state.ap_crashed = True
        elif dest.startswith("/") and not dest.startswith("/sys") and not dest.startswith("/proc"):
            path = self._resolve(dest)
            self.state.ap_files.add(path)

    def _shell_simple(self, cmd: str) -> list[str]:
        cmd = cmd.strip()
        if not cmd:
            return []
        # Redirection: evaluate LHS output, then apply to destination.
        quote = ""
        redir = None
        for i, ch in enumerate(cmd):
            if quote:
                if ch == quote:
                    quote = ""
                continue
            if ch in "'\"`":
                quote = ch
                continue
            if ch == ">":
                j = i + 1
                if j < len(cmd) and cmd[j] == ">":
                    j += 1
                dest = cmd[j:].strip().split()[0] if cmd[j:].strip() else ""
                if dest and not dest.startswith("&"):
                    redir = (cmd[:i].strip(), dest)
                break
        if redir is not None:
            lhs, dest = redir
            lines = self._shell_simple(lhs) if lhs else []
            self._apply_write_dest(dest, " ".join(lines).strip())
            return []
        # Backtick command substitution used in echo/tee logging.
        if "`" in cmd:
            cmd = re.sub(r"`cat\s+[^`]*cpuidle[^`]*usage[^`]*`", "0", cmd)
            cmd = re.sub(r"`[^`]*`", "", cmd)
        try:
            argv = shlex.split(cmd)
        except ValueError:
            argv = cmd.split()
        if not argv:
            return []
        op, a = argv[0], argv[1:]
        if op in ("cd",):
            if a:
                path = self._resolve(a[-1])
                self.state.ap_dirs.add(path)
                self.state.ap_cwd = path
            return []
        if op in ("mkdir",):
            for tok in a:
                if tok.startswith("-"):
                    continue
                p = self._resolve(tok)
                self.state.ap_dirs.add(p)
                parent = posixpath.dirname(p)
                while parent and parent not in self.state.ap_dirs:
                    self.state.ap_dirs.add(parent)
                    if parent == "/":
                        break
                    parent = posixpath.dirname(parent)
            return []
        if op in ("touch",):
            for tok in a:
                if tok.startswith("-"):
                    continue
                self.state.ap_files.add(self._resolve(tok))
            return []
        if op in ("ls",):
            paths = [t for t in a if not t.startswith("-")]
            if not paths:
                return ["test", "opt", "root", "usr", "usr"]
            path_tok = paths[-1]
            if any(ch in path_tok for ch in "*?["):
                p = self._resolve(path_tok)
                return sorted(f for f in self.state.ap_files if fnmatch.fnmatchcase(f, p))
            p = self._resolve(path_tok)
            if p in self.state.ap_files or p in self.state.ap_dirs:
                return [posixpath.basename(p) or "/"]
            if "/proc/" in p or "/sys/" in p:
                return []
            return [f"ls: cannot access '{path_tok}': No such file or directory"]
        if op in ("ftpget",):
            # ftpget -u user -p pass host file
            pos: list[str] = []
            i = 0
            while i < len(a):
                if a[i] in ("-u", "-p"):
                    i += 2
                    continue
                if a[i].startswith("-"):
                    i += 1
                    continue
                pos.append(a[i]); i += 1
            if len(pos) >= 2:
                name = pos[-1]
                self.state.ap_files.add(self._resolve(name))
                for parent in self.state.ap_dirs:
                    pass
                self.state.ap_dirs.add(posixpath.dirname(self._resolve(name)))
            return []
        if op in ("mv",):
            args = [t for t in a if not t.startswith("-")]
            if len(args) >= 2:
                src, dst = self._resolve(args[0]), self._resolve(args[1])
                if src in self.state.ap_files:
                    self.state.ap_files.discard(src)
                    self.state.ap_files.add(dst)
                elif src in self.state.ap_dirs:
                    self.state.ap_dirs.discard(src)
                    self.state.ap_dirs.add(dst)
                else:
                    self.state.ap_files.add(dst)
            return []
        if op in ("rm",):
            args = [t for t in a if not t.startswith("-")]
            for tok in args:
                p = self._resolve(tok)
                if any(ch in tok for ch in "*?["):
                    self.state.ap_files = {f for f in self.state.ap_files
                                           if not fnmatch.fnmatchcase(f, p)}
                else:
                    self.state.ap_files.discard(p)
                    self.state.ap_dirs.discard(p)
            return []
        if op in ("cat",):
            out: list[str] = []
            for tok in a:
                p = self._resolve(tok)
                if "cpuidle" in p and "usage" in p:
                    out.extend(["0"] * self.state.core_count)
                elif p == "/proc/cpuinfo":
                    for i in range(self.state.core_count):
                        out.extend([f"processor\t: {i}", ""])
                elif p == "/etc/group":
                    out.append("root:x:0:")
                elif p.endswith("/online"):
                    out.extend(str(v) for v in self.state.ap_cpu_online.values())
                elif p in self.state.ap_files:
                    out.append("")
            return out
        if op in ("echo",):
            vals = [t for t in a if t not in ("-e", "-n", "-ne", "-en")]
            return [" ".join(vals)]
        if op in ("devmem",):
            return self._shell_devmem(a)
        if op in ("mw", "md") and a and a[0] in ("-d", "-D"):
            return self._shell_secure_mem(op, a[1:])
        if op in ("nc",):
            joined = " ".join(a)
            m = re.search(r"serial_(\d+)\.socket", joined)
            if m and _dec(m.group(1)) in self.state.vm_sockets:
                return []
            return ["Ncat: Connection refused."]
        if op in ("taskset",):
            if "start_vm_ssh_back" in cmd:
                self.state.vm_sockets.update({1, 2})
            return []
        if op in ("timeout",):
            rest = a[1:] if len(a) >= 2 and (a[0].isdigit() or a[0][0].isdigit()) else a
            return self._shell_simple(" ".join(rest)) if rest else []
        if op in ("bash", "sh"):
            if len(a) >= 2 and a[0] == "-c":
                return self._handle_shell(a[1])
            return []
        if op in ("lscpu",):
            return [f"CPU(s):              {self.state.core_count}"]
        if op in ("dpkg", "apt", "yum", "insmod", "rmmod", "modprobe", "mount",
                  "umount", "sync", "stty", "export", "source", "flushcache",
                  "ifconfig", "route", "ping", "provision", "startubos",
                  "acpistartos", "chmod", "chown", "chgrp", "ln", "tar", "kill",
                  "killall", "pkill", "reboot", "sleep", "date", "uname", "pwd",
                  "whoami", "id", "true", "false", "grep", "awk", "wc", "ps",
                  "head", "tail", "cut", "tr", "sort", "uniq", "seq", "find",
                  "xargs", "printf", "basename", "dirname", "expr", "nproc",
                  "wait", "dd", "stat", "readlink", "realpath", "ulimit", "nice",
                  "renice", "watch", "time", "test", "set", "exec"):
            return []
        if op.startswith(("./", "/test/", "/root/", "/tmp/", "/usr/", "/bin/", "/sbin/", "/opt/")):
            if "start_vm" in cmd:
                self.state.vm_sockets.update({1, 2})
            if "rand_offline" in cmd or "core_on_offline" in cmd:
                for cid in self.state.ap_cpu_online:
                    self.state.ap_cpu_online[cid] = 1
            return []
        if op in ("stress-ng", "glusteriowr", "lpi_press_auto_test.sh"):
            return []
        return [f"{op}:command not found"]

    def _shell_devmem(self, a: list[str]) -> list[str]:
        if not a:
            return ["devmem: missing address"]
        try:
            addr = _hex(a[0])
            width = (_dec(a[1]) // 8) if len(a) >= 2 else 4
            if width not in (1, 2, 4, 8):
                width = 4
            if len(a) >= 3:
                val = _hex(a[2])
                words = max(1, width // 4)
                for i in range(words):
                    self.state.ap_mem[addr + i * 4] = (val >> (32 * i)) & 0xFFFFFFFF
                return []
            words = max(1, width // 4)
            val = 0
            for i in range(words):
                val |= (self.state.ap_mem.get(addr + i * 4, 0) & 0xFFFFFFFF) << (32 * i)
            return [f"0x{val:x}"]
        except Exception as exc:
            return [f"devmem: {exc}"]

    def _shell_secure_mem(self, op: str, a: list[str]) -> list[str]:
        if op == "mw":
            if len(a) < 2:
                return ["mw: invalid parameters"]
            addr, val = _hex(a[0]), _hex(a[1])
            self.state.secure_mem[addr] = val
            # A funnel-style secure word also covers the low 32-bit word address.
            self.state.secure_mem[addr & ~3] = val
            return []
        if not a:
            return ["md: invalid parameters"]
        addr = _hex(a[0])
        ln = _dec(a[1]) if len(a) > 1 else 4
        out: list[str] = []
        for off in range(0, max(4, ln), 4):
            val = self.state.secure_mem.get(addr + off, self.state.secure_mem.get((addr + off) & ~3, 0))
            out.append(f"0x{addr + off:x}: 0x{val:x}")
        return out

    # ---- md / mfill ------------------------------------------------------
    def _cmd_md(self, a: list[str]) -> list[str]:
        if len(a) not in (2, 3):
            return ["[ERR]shellCmd.c,1: Input format error", ""]
        w = _width(a[0], 1)
        addr = _hex(a[1])
        length = _hex(a[2]) if len(a) == 3 else 0x20
        if addr == 0x240000 and self.state.wdog_starve:
            if self.state.wdog_wcs == 0x1:
                self.state.wdog_wcs = 0x3
            elif self.state.wdog_wcs == 0x3:
                self.state.wdog_wcs = 0x7
        if w not in (1, 2, 4):
            return ["Width must be 1, 2, or 4!", ""]
        out: list[str] = []
        start = addr
        end = addr + length
        while addr < end:
            vals: list[str] = []
            text: list[str] = []
            line_bytes = 0
            while line_bytes < 0x10 and addr < end:
                if w == 4 and end - addr >= 4:
                    v = self.state.read_word(addr)
                    vals.append(f"0x{v & 0xFFFFFFFF:08x} ")
                    for i in range(4):
                        b = (v >> (8 * i)) & 0xFF
                        text.append(chr(b) if 32 <= b <= 126 else ".")
                    addr += 4
                    line_bytes += 4
                else:
                    n = min(w, end - addr)
                    v = self.state._read_mem_word(addr)
                    if w == 2:
                        vals.append(f"0x{v & 0xFFFF:04x} ")
                    elif w == 1:
                        vals.append(f"0x{v & 0xFF:02x} ")
                    else:
                        vals.append(f"0x{v & 0xFFFFFFFF:08x} ")
                    for i in range(n):
                        b = (v >> (8 * i)) & 0xFF
                        text.append(chr(b) if 32 <= b <= 126 else ".")
                    addr += n
                    line_bytes += n
            out.append(f"0x{start:x}: " + "".join(vals) + f"|{''.join(text)}|")
            start = addr
        if length % w != 0:
            out.append(f"0x{start:08x}")
        return out

    def _cmd_mfill(self, a: list[str]) -> list[str]:
        if len(a) not in (3, 4):
            return ["[ERR]shellCmd.c,1: Input format error", ""]
        w = _width(a[0], 1)
        addr = _hex(a[1])
        if len(a) == 4:
            length, data = _hex(a[2]), _hex(a[3])
        else:
            length, data = 0x20, _hex(a[2])
        step = w if w in (2, 4, 8) else 1
        start = addr
        end = addr + length
        while addr < end:
            if step == 4:
                self.state.write_word(addr, data & 0xFFFFFFFF)
            else:
                for i in range(step):
                    self.state.mem[addr + i] = (data >> (8 * i)) & 0xFF
            addr += step
        if start == 0x303018 and (data & 1):
            return ["magic interrupt handler triggered"]
        return []

    # ---- basic commands --------------------------------------------------
    def _cmd_init(self, a: list[str]) -> list[str]:
        if a and _dec(a[0]) == 1:
            return ["init all cores done", "float test successed!"]
        return []

    def _cmd_pmc_scan(self, a: list[str]) -> list[str]:
        usage = [
            "usage: dfs/dfs_uncore/dvs/io_warn_cnt/",
            "[0(no time dump)/1(dump total time)/ 2(dump every access time)]",
            "dfs: dump dfs stat",
            "dfs_uncore: dump uncore dfs stat",
            "dvs: dump dvs stat",
            "0/>2: dump data mem without time access stamp",
            "1: dump whole 17.5k datamem access time",
            "2: dump access time to each data mem space",
        ]
        if len(a) == 1 and a[0] in ("-h", "--help"):
            return usage
        if len(a) > 1:
            return ["Illegal parameter!"] + usage
        arg = a[0] if a else "0"
        if arg in ("dfs", "dfs_uncore", "dvs", "io_warn_cnt"):
            return []
        choice = _dec(arg)
        self.state.pmc_scan_times += 1
        if choice == 1:
            return ["pmcdata_scan_all, dump all memdata with 17500 ns!"]
        if choice == 2:
            return [
                "pmcdata_scan_all: read addr: 0x0 from tick 0x0 to tick 0x1(time: 20 ns)",
                "pmcdata_scan_all, finish dump all memdata with once max time 20 ns!",
            ]
        return []

    def _cmd_temp(self, a: list[str]) -> list[str]:
        if not a:
            return ["Invalid param!", "usage:[dumpall/tempall] [core/uncore/sram]"]
        sub = a[0]
        kind = a[1] if len(a) > 1 else ""
        if sub == "max_history":
            out = []
            for off in TJ_MAX_OFFSETS:
                val = self.state.read_word(PMC_CPU_BASE + 0x01000000 + off)
                for half, suffix in ((val & 0xFFFF, "Atemp"), ((val >> 16) & 0xFFFF, "Dtemp")):
                    i, f, neg = tsensor_transform(half)
                    out.append(f"{TJ_MAX_NAMES[off]} {suffix}: {'-' if neg else ''}{i}.{f}")
            return out
        if sub == "dumpall" and kind in ("core", "uncore", "sram"):
            if kind == "core":
                out = []
                for index in range(NUM_TOTAL_TOP_PPU * 4):
                    ppu, slot = index // 4, index % 4
                    if ppu < len(self.state.cores):
                        val = self.state._channel_value(ppu, slot)
                    else:
                        val = celsius_to_raw(35.0)
                    i, f, neg = tsensor_transform(val)
                    out.append(f" ppu{ppu} remote{slot} temp is {'-' if neg else ''}{i}.{f}")
                return out
            if kind == "uncore":
                out = []
                for index in range(NUM_TOTAL_TOP_PCU * 4):
                    i, f, neg = tsensor_transform(celsius_to_raw(35.0))
                    out.append(f" pcu{index // 4} remote{index % 4} temp is {'-' if neg else ''}{i}.{f}")
                return out
            out = []
            for index in range(NUM_TOTAL_TOP_BPPU * 8):
                i, f, neg = tsensor_transform(celsius_to_raw(35.0))
                out.append(f" bppu{index // 8} remote{index % 8} temp is {'-' if neg else ''}{i}.{f}")
            return out
        if sub == "tempall" and kind in ("core", "uncore", "sram"):
            if kind == "core":
                out = []
                for sid in range(96):
                    ppu, ch = sid // 2, sid % 2
                    val = (self.state._channel_value(ppu, ch)
                           if ppu < len(self.state.cores) else 0)
                    i, f, neg = tsensor_transform(val)
                    out.append(f"core sensor {sid} temp is {'-' if neg else ''}{i}.{f}")
                return out
            name = "uncore" if kind == "uncore" else "sram"
            count = 48 if kind == "uncore" else 42
            out = []
            for sid in range(count):
                i, f, neg = tsensor_transform(celsius_to_raw(35.0))
                out.append(f"{name} sensor {sid} temp is {'-' if neg else ''}{i}.{f}")
            return out
        if sub == "dumpall":
            return ["Invalid param! usage:dumpall [core/uncore/sram]"]
        if sub == "tempall":
            return ["Invalid param! usage:tempall [core/uncore/sram]"]
        return ["Invalid param!", "usage:[dumpall/tempall] [core/uncore/sram]"]

    def _cmd_cur_freq(self, a: list[str]) -> list[str]:
        return [f"core {i} freq is {self.state.cores[i].freq}"
                for i in range(min(NUM_TOTAL_TOP_PPU, len(self.state.cores)))]

    def _cmd_dpm_pwr(self, a: list[str]) -> list[str]:
        return [f"pcu{i} dpm pwr is {100 + i}" for i in range(NUM_TOTAL_TOP_PCU)]

    def _cmd_pmc_stat(self, a: list[str]) -> list[str]:
        return [
            "=========================================================",
            "finish pmcdata dump statistic with totol time: 5 ms",
            "temp top ppu: 1",
            "temp top pcu: 1",
            "temp top bppu: 1",
            "freq top ppu: 1",
            "dpm pwr: 1",
            "amu: 0",
            "=========================================================",
        ]

    def _cmd_amu(self, a: list[str]) -> list[str]:
        if not a:
            return ["[ERR]amu_cmd.c,1: Invalid Parameters", "amu ctrl [all/coreId] [0/1]"]
        sub = a[0]
        if sub == "ctrl":
            if len(a) < 3:
                return ["[ERR]amu_cmd.c,1: Invalid Parameters", "amu ctrl [all/coreId] [0/1]"]
            en = 1 if _dec(a[2]) else 0
            if a[1] == "all":
                for c in self.state.cores:
                    c.regs[R_AMU_INFO_EN] = en
            else:
                core = self.state.ppu_core(_dec(a[1]))
                if core:
                    core.regs[R_AMU_INFO_EN] = en
            return []
        if sub == "read":
            if len(a) < 2:
                return ["[ERR]amu_cmd.c,1: Invalid Parameters", "amu read [ppu/datamem]"]
            self.state.amu_tick()
            if a[1] == "ppu":
                out = []
                for i, c in enumerate(self.state.cores):
                    out.append(f"PPU_TOP(0x{PPU_ATS0 + i * 0x10000:x})")
                    for row in range(8):
                        v0, v1 = c.amu[row * 2] & 0xFFFFFFFF, c.amu[row * 2 + 1] & 0xFFFFFFFF
                        out.append(f"AMU{row * 2} :   0x{v0:08X};\tAMU{row * 2 + 1} :   0x{v1:08X};")
                    out.append("")
                return out
            if a[1] == "datamem":
                out = []
                for ppu in range(NUM_TOTAL_TOP_PPU):
                    for idx in range(16):
                        val = self.state.cores[ppu].amu[idx] if ppu < len(self.state.cores) else 0
                        out.append(f" ppu{ppu} index{idx} amu is 0x{val:x}")
                return out
            return ["[ERR]amu_cmd.c,1: Invalid Parameters"]
        if sub == "set":
            if len(a) < 4:
                return ["[ERR]amu_cmd.c,1: Invalid Parameters",
                        "amu set [all/coreId] [thId] [default/custom]"]
            return []
        return []

    def _cmd_thermal(self, a: list[str]) -> list[str]:
        if not a or a[0] != "read":
            return ["input such as: \n-thermal read ppu\n-thermal read datamem\n-thermal read tsensor"]
        if len(a) < 2:
            return ["[ERR]thermal_cmd.c,1: Invalid Parameters", "thermal read [ppu/datamem/tsensor]"]
        if a[1] == "ppu":
            out = []
            for i in range(len(self.state.cores)):
                out.append(f"PPU_TOP(0x{PPU_ATS0 + i * 0x10000:x})")
                out.append(f"Local Data: 0x{self.state._channel_value(i, 0):04X};")
                out.append(f"Remote 0:   0x{self.state._channel_value(i, 1):04X};")
                for ch in range(2, 8):
                    out.append(f"Remote {ch - 1}:   0x{self.state._channel_value(i, ch):04X};")
                out.append("-" * 60)
            return out
        if a[1] in ("datamem", "tsensor"):
            return ["[ERR]thermal_cmd.c,1: todo"]
        return ["[ERR]thermal_cmd.c,1: Invalid Parameters"]

    def _cmd_inj(self, a: list[str]) -> list[str]:
        if not a:
            return []
        if a[0] == "thermal":
            if len(a) >= 2 and a[1] == "rand":
                lo, hi = (-40, 125) if len(a) != 4 else (_dec_signed(a[2]), _dec_signed(a[3]))
                avg = (lo + hi) // 2
                self.state.inject_all_temp(celsius_to_raw(avg))
                return [f"Inject random temp to all tsensors, min {lo}C, max {hi}C, average {avg}C"]
            if len(a) < 2:
                return ["[ERR]inj_cmd.c,1: Invalid Parameters"]
            raw = _hex(a[1])
            if len(a) == 2:
                self.state.inject_all_temp(raw)
                return [f"Inject temp to all tsensors, {_celsius(raw)} C(0x{raw:x})"]
            sid = _dec(a[3]) if len(a) > 3 else 0
            ch = _dec(a[4]) if len(a) > 4 else 0
            self.state.inject_temp_channel(sid, ch, raw)
            return [f"Inject temp to {a[2]} tsensor(0x{TSENSOR_TOP + sid * 0x10000:x}) ch{ch}, "
                    f"{_celsius(raw)} C(0x{raw:x})"]
        if a[0] == "iowarn":
            self.state.iowarn_cnt = getattr(self.state, "iowarn_cnt", 0) + 1
            return []
        if a[0] == "alert":
            if len(a) < 2 or a[1] not in ("tmp", "pwr", "sve"):
                return ["[ERR]inj_cmd.c,1: Invalid Parameters"]
            if a[1] == "tmp":
                if len(a) < 5:
                    return ["[ERR]inj_cmd.c,1: Invalid Parameters"]
                core = self.state.ppu_core(_dec(a[3]))
                if core is None or a[2] != "tppu":
                    return []
                # PPU_T_AlertThInject: bit0=max_temp, bit1=max_pwr, bit2=core_sve
                core.regs[R_PPU_INT] = _dec(a[4]) & 1
                return []
            core = self.state.ppu_core(_dec(a[2]))
            if core is None:
                return []
            v = _dec(a[3]) & 1
            core.regs[R_PPU_INT] = (v << 1) if a[1] == "pwr" else (v << 2)
            return []
        return []

    def _cmd_dpm(self, a: list[str]) -> list[str]:
        if not a:
            return []
        if a[0] == "init":
            self._dpm_init_regs()
            return ["StaPwrInit OK", "DynPwrInit OK", "DpmCfgInit OK"]
        if a[0] == "sta" and len(a) >= 2:
            if a[1] in ("pwr", "clr"):
                core = self.state.ppu_core(_dec(a[2]) if len(a) > 2 else 0)
                if core is None:
                    return []
                idx = _dec(a[2]) if len(a) > 2 else 0
                if a[1] == "clr":
                    self.state.dpm_sta_acc[idx] = 0
                    return [f"PrvStaEnergyClr OK, coreId:{idx}, totalStaticPower:0x{0x40:x}"]
                if self.state.dpm_sta_acc[idx] == 0:
                    self.state.dpm_sta_acc[idx] = 0x100
                self.state.dpm_sta_acc[idx] += 0x100
                acc = self.state.dpm_sta_acc[idx]
                return [f"PrvStaEnergy OK, coreId:{idx}, totalStaticPower:0x{acc:x}"]
            if a[1] == "scale" and len(a) >= 4:
                if len(a) == 4:
                    ref, off = _hex(a[2]) & 0xFFFFF, _hex(a[3]) & 0xFFF
                    cores = self.state.cores
                else:
                    core = self.state.ppu_core(_dec(a[2]))
                    cores = [core] if core else []
                    ref, off = _hex(a[3]) & 0xFFFFF, _hex(a[4]) & 0xFFF
                for core in cores:
                    core.regs[0x681C] = ref | (off << 20)
                return []
            if a[1] == "alert" and len(a) >= 4:
                core = self.state.ppu_core(_dec(a[2]))
                if core:
                    en = _dec(a[3])
                    # StaEn(): pwr_alert_sta_mask = !en, sta_pwr_en = g_DPMCtrlPara.staCalEn(1)
                    core.regs[0x6804] = ((0 if en else 1) << 3) | (1 << 2)
                return []
        if a[0] == "dyn" and len(a) >= 2:
            if a[1] == "pwr":
                idx = _dec(a[2]) if len(a) > 2 else 0
                self.state.dpm_dyn_acc[idx] += 0x200
                acc = self.state.dpm_dyn_acc[idx]
                return [f"PrvDynEnergy OK, coreId:{idx}, accDynEnergyApb:0x{acc:x}, "
                        f"roundDynEnergy:0x40"]
            if a[1] == "tcxo":
                idx = _dec(a[2]) if len(a) > 2 else 0
                self.state.dpm_tcxo += 100
                lo = self.state.dpm_tcxo & 0xFFFFFFFF
                hi = (self.state.dpm_tcxo >> 32) & 0xFFFFFFFF
                out = []
                for i in range(72):
                    out.append(f"PrvDpmCnt OK, coreId:{idx}, DPMCounterId:{i}, "
                               f"DPMCounter:0x{0x100 + i:x}, DPMTcxoCntH:0x{hi:x}, DPMTcxoCntL:0x{lo:x}")
                return out
            if a[1] == "totalpwr":
                idx = _dec(a[2]) if len(a) > 2 else 0
                self.state.dpm_totalpwr += 0x50
                return [f"PrvDpmTotalPwrSamp OK, coreId:{idx}, DPMTotalPwrSamp:0x{self.state.dpm_totalpwr:x}"]
            if a[1] == "param" and len(a) >= 4:
                core = self.state.ppu_core(_dec(a[2]))
                if core:
                    val = _hex(a[3]) & 0xFFFFFFFF
                    for i in range(36):
                        core.regs[0x6030 + i * 4] = val
                return []
            if a[1] == "volt" and len(a) >= 4:
                core = self.state.ppu_core(_dec(a[2]))
                if core:
                    # VoltCodeApbCfgSet: volt_code_apb(8b) then soft pulse bit4 (volt_update)
                    core.regs[0x6024] = _hex(a[3]) & 0xFF
                    core.regs[0x601C] = 1 << 4
                return []
            if a[1] == "scale" and len(a) >= 5:
                core = self.state.ppu_core(_dec(a[2]))
                if core:
                    core.regs[0x6808] = (_hex(a[3]) & 0xFF) | ((_hex(a[4]) & 0x7) << 8)
                return []
        return []

    def _dpm_init_regs(self) -> None:
        """Mirror StaPwrInit/DynPwrInit default register writes (dpm_cmd.c)."""
        for core in self.state.cores:
            r = core.regs
            # static: shift 1..6, scale 1..6, ref 0x10/offset 0x100
            r[0x6814] = sum((i + 1) << (3 * i) for i in range(6))
            r[0x680C] = 0x1 | (0x2 << 8)
            r[0x6810] = 0x3 | (0x4 << 8) | (0x5 << 16) | (0x6 << 24)
            r[0x681C] = 0x10 | (0x100 << 20)
            # StaEn(addr, staPwrAlertEn=0, staCalEn=1): mask=1, sta_pwr_en=1
            r[0x6804] = (1 << 3) | (1 << 2)
            # dynamic
            r[0x6024] = 0x80
            r[0x6020] = 0x20000
            r[0x6014] = 0x2 | (0x2BC << 4)
            for i in range(36):
                r[0x6030 + i * 4] = 0x400
            r[0x6010] = 0xC
            r[0x6000] = (0x14 << 16) | 0x14
            r[0x6008] = 0x7
            r[0x600C] = 0x1
            r[0x6808] = 0x1

    # ---- dfs -------------------------------------------------------------
    def _cmd_dfs(self, a: list[str]) -> list[str]:
        if not a:
            return ["[ERR]dfs_cmd.c,1: Invalid Parameters"]
        if a[0] == "acg3":
            return self._dfs_acg3(a)
        if a[0] == "crg":
            return self._dfs_crg(a)
        if a[0] == "cppc" and len(a) > 1 and a[1] == "rw":
            out = []
            for cid, cfg in enumerate(self.state.cores):
                for idx in range(CPPCS_PER_CORE):
                    val = (0x5A5A0000 + cid * 0x100 + idx) & 0xFFFFFFFF
                    cfg.cppc[idx] = val
                    out.append(f"CppcRW_Test {'OK' if cfg.cppc[idx] == val else 'ERR'}, "
                               f"coreId:{cid}, ppuCppcId:{idx}, osCppcValue:0x{val:x}")
            return out
        return []

    def _dfs_acg3(self, a: list[str]) -> list[str]:
        if len(a) == 1:
            return self._dfs_usage()
        sub = a[1]
        if sub == "traverse" and len(a) >= 5:
            lo, hi, step = _dec(a[2]), _dec(a[3]), max(1, _dec(a[4]))
            out = []
            for freq in range(lo, hi + 1, step):
                for cid in range(len(self.state.cores)):
                    out.extend(self._ppu_freq_set(cid, freq))
            return out
        if sub == "rnd" and len(a) == 2:
            for c in self.state.cores:
                c.freq = self.state.rng.randint(1200, 3000)
                c.dfs_done = True
            return []
        if sub == "broadcast" and len(a) >= 5:
            lo, hi, step = _dec(a[2]), _dec(a[3]), max(1, _dec(a[4]))
            out = []
            for freq in range(lo, hi + 1, step):
                for cid in range(len(self.state.cores)):
                    out.extend(self._ppu_dfs_check(cid, freq))
            return out
        if sub == "state" and len(a) >= 3:
            cid = _dec(a[2])
            core = self.state.ppu_core(cid)
            done = 1 if (core and core.dfs_done) else 0
            return [f"Acg3DfsState {'OK' if done else 'ERR'}, coreId:{cid}, dfsDoneFlag:{done}, "
                    f"dfsConflictFlag:0, acg2PwrConflict:0, acg2Timeout:0"]
        if sub == "set":
            self.state.acg3_dfs_mode = True
            return []
        if sub == "init" and len(a) >= 3:
            self.state.acg3_init_done[_dec(a[2])] = True
            return [f"Acg3InitPerCore OK, coreId:{_dec(a[2])}"]
        if sub == "didt":
            if len(a) >= 3 and a[2] == "rnd":
                for c in self.state.cores:
                    c.freq = self.state.rng.randint(1200, 3000)
                    c.dfs_done = True
                return []
            if len(a) == 4:
                return self._ppu_freq_set(_dec(a[2]), _dec(a[3]))
        if len(a) == 3:
            return self._ppu_freq_set(_dec(a[1]), _dec(a[2]))
        return self._dfs_usage()

    @staticmethod
    def _dfs_usage() -> list[str]:
        return [
            "[ERR]dfs_cmd.c,1: Invalid Parameters",
            "ACG3 DFS:",
            "`dfs acg3 set` to set acg3 dfs mode when core pwr on",
            "`dfs acg3 [coreId] [freq]` to one core dfs, freq range 1200~3000kHz",
            "`dfs acg3 traverse [acg3MinFreq] [acg3MaxFreq] [freqStep]` to all core traverse dfs",
            "`dfs acg3 rnd` to all core rand freq dfs",
            "`dfs acg3 broadcast [acg3MinFreq] [acg3MaxFreq] [freqStep]` to broadcast dfs",
            "`dfs acg3 didt [coreId] [freq]` to one core dfs with didt set, freq range 1200~3000kHz",
            "`dfs acg3 didt rnd` to all core rand freq dfs with didt set",
            "`dfs acg3 state [coreId]` to query dfs state",
        ]

    def _ppu_freq_set(self, cid: int, freq: int) -> list[str]:
        core = self.state.ppu_core(cid)
        if core is None:
            return []
        out = [f"DvfsLock OK, coreId:{cid}"]
        fbdiv = freq // 25
        accepted = 400 <= fbdiv * 25 <= 3000
        if accepted:
            last = core.freq
            core.freq = fbdiv * 25
            core.dfs_done = True
            self.state.dfs_monitor.append((core.freq, last, 1))
        else:
            core.dfs_done = False
        out.extend(self._ppu_dfs_check(cid, freq))
        return out

    def _ppu_dfs_check(self, cid: int, freq: int) -> list[str]:
        core = self.state.ppu_core(cid)
        if core is None:
            return []
        done = 1 if core.dfs_done else 0
        ok = core.dfs_done and abs(core.freq - freq) < 25
        return [
            f"PrvPpuFreqSet {'OK' if ok else 'ERR'}, coreId:{cid}, freq:{freq}, "
            f"curFreqCfg:{core.freq}, lpcCrgDivDone:{done}"
        ]

    def _dfs_crg(self, a: list[str]) -> list[str]:
        if len(a) >= 4 and a[1] == "div":
            core = self.state.ppu_core(_dec(a[2]))
            if core:
                div = _dec(a[3])
                core.div = div & 0x1FF
                core.regs[R_CRG_DIV_SET1] = div & 0x1FF
            return []
        if len(a) == 3:
            cid, freq = _dec(a[1]), _dec(a[2])
            core = self.state.ppu_core(cid)
            if core is None:
                return []
            cur = max(1, core.freq)
            div = max(1, min(256, (freq * 256) // cur))
            core.div = div
            core.freq = max(400, min(3000, round(cur * 256 / div)))
            done = 1
            ok = abs(core.freq - freq) < 25
            return [f"PrvPpuFreqDiv {'OK' if ok else 'ERR'}, coreId:{cid}, freq:{freq}, "
                    f"lpcCrgDivDone:{done}, curFreqCfg:{core.freq}"]
        return [
            "[ERR]dfs_cmd.c,1: Invalid Parameters", "CRG DIV:",
            "`dfs crg div [coreId] [lpcCrgCpllTarDivSys]` to one core div, div range 0~256",
            "`dfs crg [coreId] [freq]` to one core crg dfs, freq range 400~1200kHz",
        ]

    # ---- alert / didt / ppu / pcu / ufs ---------------------------------
    def _cmd_alert(self, a: list[str]) -> list[str]:
        if not a:
            return []
        if a[0] == "temp":
            if len(a) >= 2 and a[1] == "th" and len(a) >= 5:
                core = self.state.ppu_core(_dec(a[3]))
                if core and a[2] == "tppu":
                    val = (_hex(a[4]) & 0xFF) << 8
                    for ch in range(5):
                        core.regs[R_ANALOG_TEMP_TH + ch * 4] = val
                return []
            if len(a) >= 2 and a[1] == "div" and len(a) >= 4:
                core = self.state.ppu_core(_dec(a[2]))
                if core:
                    div = _dec(a[3]) & 0x1FF
                    core.regs[R_ALERT_DIV_SET] = (core.regs.get(R_ALERT_DIV_SET, 0) & ~0x1FF) | div
                return []
            return ["[ERR]alert_cmd.c,1: Invalid Parameters", "TEMP ALERT:"]
        if a[0] == "pwr":
            if len(a) >= 2 and a[1] == "th" and len(a) >= 5:
                core = self.state.ppu_core(_dec(a[2]))
                if core:
                    core.regs[0x1300] = _hex(a[3]) & 0xFFFFFFFF
                    core.regs[0x1304] = _hex(a[4]) & 0xFFFFFFFF
                return []
            if len(a) >= 2 and a[1] == "div" and len(a) >= 4:
                core = self.state.ppu_core(_dec(a[2]))
                if core:
                    div = _dec(a[3]) & 0x1FF
                    cur = core.regs.get(R_ALERT_DIV_SET, 0)
                    core.regs[R_ALERT_DIV_SET] = (cur & ~(0x1FF << 9)) | (div << 9)
                return []
            return ["[ERR]alert_cmd.c,1: Invalid Parameters", "MAX PWR ALERT:"]
        if a[0] == "sve":
            if len(a) >= 2 and a[1] == "div" and len(a) >= 4:
                core = self.state.ppu_core(_dec(a[2]))
                if core:
                    div = _dec(a[3]) & 0x1FF
                    cur = core.regs.get(R_ALERT_DIV_SET, 0)
                    core.regs[R_ALERT_DIV_SET] = (cur & ~(0x1FF << 18)) | (div << 18)
                return []
            return ["[ERR]alert_cmd.c,1: Invalid Parameters", "SVE ALERT:"]
        if a[0] == "state":
            if len(a) == 2:
                return []  # 1650L: body compiled out
            return ["[ERR]alert_cmd.c,1: Invalid Parameters", "ALERT DIV STATE:"]
        return []

    def _cmd_didt(self, a: list[str]) -> list[str]:
        if not a or a[0] != "cfg":
            return []
        if len(a) >= 8 and a[1] == "all":
            vals = [_hex(x) & 0xFFFFFFFF for x in a[2:8]]
            out = []
            for cid in range(len(self.state.cores)):
                self.state.didt[cid] = list(vals)
                out.append(f"PmcDidtSet OK, coreId:{cid}")
            return out
        if len(a) == 8:
            cid = _dec(a[1])
            vals = [_hex(x) & 0xFFFFFFFF for x in a[2:8]]
            if cid < len(self.state.didt):
                self.state.didt[cid] = list(vals)
                return [f"PmcDidtSet OK, coreId:{cid}"]
            return [f"PmcDidtSet ERR, coreId:{cid}"]
        return ["[ERR]didt_cmd.c,1: Invalid Parameters", "DIDT CFG:"]

    def _cmd_ppu(self, a: list[str]) -> list[str]:
        if not a:
            return []
        if a[0] == "dfx" and len(a) >= 2:
            if a[1] == "sram":
                out = [f"PPU0(0x{PPU_ATS0 + 0x60000:x}) DFX:"] + self._ppu_sram_dfx_lines()
                out.append("")
                return out
            ids = [_dec(a[2])] if len(a) >= 3 else list(range(len(self.state.cores)))
            out = []
            for cid in ids:
                out.append(f"PPU{cid}(0x{PPU_ATS0 + cid * 0x10000:x}) DFX:")
                out.extend(self._ppu_dfx_lines(self.state.ppu_core(cid)))
                out.append("")
            return out
        if a[0] == "test":
            if len(a) >= 5 and a[1] == "tsensorPartEn":
                core = self.state.ppu_core(_dec(a[3]))
                ch = _dec(a[4])
                if core is None or ch >= 16:
                    return []
                cid = _dec(a[3])
                self.state.inject_temp_channel(cid, ch, 0x1111)
                if self.state._channel_value(cid, ch) != 0x1111:
                    return ["[ERR]Inj 0x1111 failed, get 0x0"]
                self.state.tsensor_en[ch] = self.state.tsensor_en.get(ch, 0xFFFF) & ~(1 << ch)
                self.state.inject_temp_channel(cid, ch, 0x2222)
                if self.state._channel_value(cid, ch) == 0x2222:
                    return ["[ERR]Disable failed, inj should be failed"]
                self.state.tsensor_en[ch] = self.state.tsensor_en.get(ch, 0xFFFF) | (1 << ch)
                self.state.inject_temp_channel(cid, ch, 0x3333)
                return ["Success"]
            if len(a) >= 4 and a[1] == "upTime":
                # 1650L: ats/dts args ignored; amu/info/pwr map to 0x0A0C/0x0A10/0x0A08.
                cores = self.state.cores if a[2] == "cpu" else self.state.ai_cores
                amu = _hex(a[4]) if len(a) > 4 else 0
                info = _hex(a[5]) if len(a) > 5 else 0
                pwr = _hex(a[7]) if len(a) > 7 else 0
                for core in cores:
                    core.regs[0x0A0C] = amu & 0xFFFFFF
                    core.regs[0x0A10] = info & 0xFFFFFF
                    core.regs[0x0A08] = pwr & 0xFF
                return []
            return ["[ERR]ppu_pcu_cmd.c,1: Invalid Parameters",
                    "1. `ppu test tsensorPartEn [cpu/sram] [ppuId] [chId]`",
                    "2. `ppu test upTime [cpu/sram] [atsUpTime, dtsUpTime, amuUpTime, infoUpTime, pwrUpTime]/[autoUpTime]`"]
        if a[0] == "pwrModeEn":
            for core in self.state.cores + self.state.ai_cores:
                core.regs[0x000C] = 0
            return []
        return ["[ERR]ppu_pcu_cmd.c,1: Invalid Parameters"]

    @staticmethod
    def _ppu_dfx_lines(core) -> list[str]:
        def reg(off: int) -> int:
            return core.regs.get(off, 0) if core is not None else 0
        cur = 0
        if core is not None:
            cur = (core.freq & 0xFFF) | ((core.div & 0x1FF) << 12) | (1 << 21)
        sw = (1 if core.dfs_done else 0) if core is not None else 0
        rows = [
            ("TOP_PPU_CORE_PCH_PEEK:", reg(0x3100)),
            (">>P-Channel pactive:", (reg(0x3100) >> 11) & 0xFFFFF),
            (">>P-Channel pstate:", (reg(0x3100) >> 4) & 0x7F),
            ("TOP_PPU_CORE_PCH_FSM:", reg(0x3108)),
            ("TOP_PPU_PCSM_ST:", reg(0x3200)),
            (">>custom_wfi:", (reg(0x3200) >> 5) & 0x3),
            (">>custom_wfe:", (reg(0x3200) >> 3) & 0x3),
            ("TOP_PPU_PCSM_PCH_PEEK:", reg(0x3204)),
            ("TOP_PPU_PCSM_FSM:", reg(0x3208)),
            ("TOP_PPU_PWRON_INT_ST:", reg(0x320C)),
            ("TOP_PPU_PWRON_INT_MASK_ST:", reg(0x3210)),
            ("TOP_PPU_MEM_REPAIR_ST:", reg(0x3214)),
            ("TOP_PPU_CRG_CLK_GATE_ST:", reg(0x3314)),
            ("TOP_PPU_CUR_ACG2_CFG:", reg(0x3304)),
            ("TOP_PPU_CUR_FREQ_CFG:", cur),
            ("TOP_PPU_FREQ_CNT:", (core.freq * 10) if core is not None else 0),
            ("TOP_PPU_SW_DFS_DONE:", sw),
            ("TOP_PPU_CRG_DIV_SET:", reg(0x1000)),
            ("TOP_PPU_CRG_DIV_SET1:", reg(R_CRG_DIV_SET1)),
            ("TOP_PPU_ALERT_DIV_SET:", reg(R_ALERT_DIV_SET)),
            ("TOP_PPU_DFX_ASMB_ERR_ID:", reg(0x9000)),
            ("TOP_PPU_DFX_ASMB_ERR_DATA0:", reg(0x9004)),
            ("TOP_PPU_DFX_ASMB_ERR_DATA1:", reg(0x9008)),
            ("TOP_PPU_DFX_APB_RSPERR_ADDR:", reg(0x900C)),
            ("TOP_PPU_DFX_ASMB_ERR_CNT:", reg(0x9010)),
            ("TOP_PPU_DFX_ASMB_STATUS:", reg(0x9014)),
            ("TOP_PPU_DFX_SYS_STATUS:", reg(R_DFX_SYS_STATUS)),
            ("TOP_PPU_SEND_STATUS:", reg(R_SEND_STATUS)),
        ]
        return [f"{label:<30}0x{val:x}" for label, val in rows]

    @staticmethod
    def _ppu_sram_dfx_lines() -> list[str]:
        rows = [
            ("PPU_DFX_PPU_TID:", 0x7),
            ("PPU_DFX_PMC_TDEST_ID:", 0x3),
            ("PPU_DFX_ASMB_ERR_ID:", 0x0),
            ("PPU_DFX_ASMB_ERR_DATA0:", 0x0),
            ("PPU_DFX_ASMB_ERR_DATA1:", 0x0),
            ("PPU_SEND_STATUS:", 0x1),
            ("PPU_CRG_FREQ_ST0:", 0x0),
            ("PPU_CRG_FREQ_ST1:", 0x0),
            ("PPU_CRG_FREQ_ST2:", 0x0),
            ("PPU_CRG_ADJ_ST0:", 0x0),
            ("PPU_CRG_DFS_FSM:", 0x0),
            ("PPU_CRG_DIV_ST:", 0x0),
        ]
        return [f"{label:<30}0x{val:x}" for label, val in rows]

    def _cmd_pcu(self, a: list[str]) -> list[str]:
        if not a:
            return []
        if a[0] == "dfx":
            return []
        if a[0] == "test" and len(a) >= 5 and a[1] == "tsensorPartEn":
            return ["Success"]
        return ["[ERR]ppu_pcu_cmd.c,1: Invalid Parameters"]

    def _cmd_ufs(self, a: list[str]) -> list[str]:
        if not a:
            return []
        cmd = _dec(a[0])
        if cmd == 0:
            return [f"cur uncore freq: {getattr(self.state, 'uncore_freq', 1600)}"]
        if cmd == 1:
            if len(a) < 2:
                return ["cmd err"]
            freq = _dec(a[1])
            if freq > 3000 or freq < 400:
                return ["input err, only support 0.4G - 2.35G"]
            old = getattr(self.state, "uncore_freq", 1600)
            self.state.uncore_freq = freq
            # firmware prints one line via PRINTK (no newline); keep as output line
            return [f"old:{old}, desired:{freq}"]
        return []

    def _cmd_wdg(self, a: list[str]) -> list[str]:
        if not a:
            return ["usage: wdg starve|resume"]
        if a[0] == "starve":
            self.state.wdog_starve = True
            self.state.wdog_wcs = 0x1
            return []
        if a[0] == "resume":
            self.state.wdog_starve = False
            self.state.wdog_wcs = 0x1
            return []
        if a[0] == "-h" or a[0] == "--help":
            return ["usage: wdg starve|resume"]
        return ["usage: wdg starve|resume"]

    def _cmd_wdg_starve(self, a: list[str]) -> list[str]:
        self.state.wdog_starve = True
        return []

    def _cmd_ecc_inject(self, a: list[str]) -> list[str]:
        if len(a) not in (1, 2):
            return ["[ERR]ecc_test.c,1: Invalid Parameters", "ecc_inject {bit1} {<bit2>}"]
        if len(a) == 2:
            return [
                "test_ecc_check_sram_state: regval: 0x1000!",
                "test_ecc_check_sram_state: multi ecc detected!",
                "ecc_inject_cmd: 2bit ecc inject test success!",
            ]
        return [
            "test_ecc_check_sram_state: regval: 0x800!",
            "1bit ecc inject test success!",
        ]

    def _cmd_float(self, a: list[str]) -> list[str]:
        return [
            "0.5 * 10 result is 0x5",
            "0.75 * 100 result is 0x4b",
            "1.5 * 1000000 result is 0x16e360",
            "float test successed!",
        ]

    def _cmd_x2stream_test(self, a: list[str]) -> list[str]:
        if not a:
            return []
        if a[0] == "cmp":
            return [
                "==== Start to varify TOP PPU region! ====",
                "==== End of TOP PPU region with result: success! ====",
                "==== Start to varify BOTTOM PPU region! ====",
                "==== End of BOTTOM PPU region with result: success! ====",
                "==== Start to varify TOP PCU region! ====",
                "==== End of TOP PCU region with result: success! ====",
                "==== Start to varify BOTTOM PCU region! ====",
                "==== End of BOT PCU region with result: success! ====",
                "top ppu test successed!",
                "bottom ppu test successed!",
                "top pcu test successed!",
                "bottom pcu test successed!",
                "Test SUCCESS!",
            ]
        if a[0] == "rand_r_start":
            self.state.x2stream_running = True
            return []
        if a[0] == "rand_r_stop":
            self.state.x2stream_running = False
            return []
        if a[0] in ("-h", "-H", "--help"):
            return ["usage:", "-h, -H, or --help: for help message"]
        return []

    def _cmd_coco_press(self, a: list[str]) -> list[str]:
        if not a:
            return self._coco_usage()
        if a[0] in ("start", "stop", "check"):
            return []
        if a[0] == "showErr":
            return ["Err cnt:", "coreDivErr:0, uncoreDivErr:0, ppuAssertErr:0, rasErr:0"]
        if a[0] in ("dfs", "dvs") and len(a) == 2 and a[1] in ("start", "stop"):
            return []
        if a[0] == "nfs" and len(a) >= 2 and a[1] in ("start", "stop"):
            return []
        return self._coco_usage()

    @staticmethod
    def _coco_usage() -> list[str]:
        return [
            "====================================",
            "Usage:",
            "coco_press [start/stop]",
            "start: start long time pressure test",
            "stop: stop long time pressure test",
            "coco_press showErr",
            "coco_press nfs [start/stop]",
            "coco_press dfs [start/stop]",
            "====================================",
        ]

    # ---- interrupt injection / PMBus / DVS / RBOS send -------------------
    def _cmd_power(self, a: list[str]) -> list[str]:
        if not a:
            return ["[ERR]power_cmd.c,1: Invalid Parameters"]
        return []

    def _cmd_int_inj(self, a: list[str]) -> list[str]:
        if not a:
            return ["[ERR]int_inj: missing subcommand"]
        sub = a[0]
        known = ("all_tppu", "all_tppu_err", "all_tppu_ras", "all_tppu_rase",
                 "all_tpcu", "all_tpcu_err", "all_tpcu_ras", "all_tpcu_rase",
                 "all_bppu", "all_bppu_err", "all_bppu_ras", "all_bppu_rase",
                 "all_bpcu", "all_bpcu_err", "all_bpcu_ras", "all_bpcu_rase",
                 "tppu_allras", "tpcu_allras", "bppu_allras", "bpcu_allras",
                 "tppu_allerr", "tpcu_allerr", "bppu_allerr", "bpcu_allerr")
        if sub not in known and not sub.startswith(("all_tppu", "all_tpcu", "all_bppu", "all_bpcu")):
            return [f"[ERR]int_inj: invalid subcommand {sub}"]
        if len(a) > 1:
            mask = _dec(a[1])
        else:
            mask = 0xFFFFFFFF
        if "err" in sub or "allras" in sub or "allerr" in sub:
            bit = 1
        elif "ras" in sub:
            bit = 2
        else:
            bit = 4
        out: list[str] = []
        if sub.startswith("all_tppu") or sub.startswith("tppu") or sub.startswith("all_tpcu") or sub.startswith("tpcu"):
            for core in self.state.cores:
                core.regs[R_PPU_INT] = core.regs.get(R_PPU_INT, 0) | bit
        elif sub.startswith("all_bppu") or sub.startswith("bppu") or sub.startswith("all_bpcu") or sub.startswith("bpcu"):
            self.state.irq_insert_armed_global = True
        if sub == "all_tppu_err":
            out.append(f"int_test_inj_cmd: inj all_tppu with err bits: 0x{mask:x}")
        elif sub == "all_tppu":
            out.append(f"int_test_inj_cmd: inj all_tppu with bits: 0x{mask:x}")
        elif sub == "tppu_allras":
            out.append("int_test_inj_cmd: inj all_tppu with all ras bits")
        elif sub == "tppu_allerr":
            out.append("int_test_inj_cmd: inj all_tppu with all abnormal bits")
        elif sub == "all_bppu_err":
            out.append(f"int_test_inj_cmd: inj all_bppu with err bits: 0x{mask:x}")
        elif sub == "all_bppu":
            out.append(f"int_test_inj_cmd: inj all_bppu with bits: 0x{mask:x}")
        elif sub == "bppu_allras":
            out.append("int_test_inj_cmd: inj all_bppu with all ras bits")
        elif sub == "bppu_allerr":
            out.append("int_test_inj_cmd: inj all_bppu with all abnormal bits")
        return out

    def _cmd_int(self, a: list[str]) -> list[str]:
        if len(a) >= 2 and a[0] == "thermal":
            raw = _hex(a[1])
            self.state.inject_all_temp(raw)
            return [f"thermal interrupt inject 0x{raw:x}"]
        return [f"[ERR]int: invalid parameters {' '.join(a)}"]

    def _cmd_try(self, a: list[str]) -> list[str]:
        if a and a[0] == "uart":
            self.state.uart_dead = True
            return []
        return [f"[ERR]try: invalid parameters {' '.join(a)}"]

    def _cmd_pmbus(self, a: list[str]) -> list[str]:
        if not a or len(a) not in (1, 2, 3):
            return ["[ERR]pmbus: usage pmbus <id> [ch val]"]
        nums = a if len(a) == 1 else a
        try:
            for tok in nums:
                int(tok, 0)
        except ValueError:
            return [f"[ERR]pmbus: invalid numeric argument {' '.join(a)}"]
        self.state.power_rails[("pmbus", _dec(a[0]))] = _dec(a[-1]) if len(a) == 3 else 0
        return []

    def _cmd_avsbus(self, a: list[str]) -> list[str]:
        if not a or len(a) not in (1, 2, 3):
            return ["[ERR]avsbus: usage avsbus <id> [ch val]"]
        try:
            for tok in a:
                int(tok, 0)
        except ValueError:
            return [f"[ERR]avsbus: invalid numeric argument {' '.join(a)}"]
        self.state.power_rails[("avsbus", _dec(a[0]))] = _dec(a[-1]) if len(a) == 3 else 0
        return []

    def _cmd_dvs(self, a: list[str]) -> list[str]:
        if not a:
            return ["[ERR]dvs: missing parameters"]
        if a[0] == "broadcast":
            if len(a) < 2 or not a[1].isdigit():
                return ["[ERR]dvs: invalid broadcast frequency"]
            freq = _dec(a[1])
            for core in self.state.cores:
                core.freq = freq
                core.dfs_done = True
            self.state.pcu_int_latched = True
            return []
        if a[0] == "ocldo":
            if len(a) >= 3 and a[1] == "broadcast":
                freq = _dec(a[2])
                for core in self.state.cores:
                    core.freq = freq
                    core.dfs_done = True
                return []
            if len(a) >= 2 and a[1] == "rnd":
                for core in self.state.cores:
                    core.freq = self.state.rng.randint(800, 1600)
                    core.dfs_done = True
                return []
            if len(a) >= 3 and a[1] == "traverse":
                freq = _dec(a[2])
                for core in self.state.cores:
                    core.freq = freq
                return []
            if len(a) >= 3 and a[1].isdigit():
                idx = _dec(a[1])
                freq = _dec(a[2])
                core = self.state.ppu_core(idx)
                if core:
                    core.freq = freq
                    core.dfs_done = True
                return []
            return [f"[ERR]dvs: invalid ocldo parameters {' '.join(a)}"]
        if len(a) >= 3 and a[0].isdigit() and a[1].isdigit():
            freq = _dec(a[2])
            if freq <= 0:
                return ["[ERR]dvs: invalid frequency"]
            core = self.state.ppu_core(_dec(a[0]))
            if core:
                core.freq = freq
                core.dfs_done = True
            return []
        return [f"[ERR]dvs: invalid parameters {' '.join(a)}"]

    def _cmd_sends(self, a: list[str]) -> list[str]:
        if not a:
            return ["[ERR]sends: missing parameters"]
        # sends <core> <thread_mask> <payload...>
        if len(a) >= 3 and a[0].isdigit() and a[1].isdigit():
            payload = a[2:]
        else:
            payload = a[1:]
        return self._rpc_payload(" ".join(payload))

    def _cmd_send(self, a: list[str]) -> list[str]:
        if not a:
            return ["[ERR]send: missing parameters"]
        core_id = None
        if len(a) >= 2 and a[0].isdigit():
            core_id = _dec(a[0])
            payload = a[1:]
        else:
            payload = a
        out = self._rpc_payload(" ".join(payload))
        if core_id is not None and payload and payload[0] == "switch_core_suppend":
            self.state.core_suspended.add(core_id)
        return out

    def _rpc_payload(self, payload: str) -> list[str]:
        payload = payload.strip().strip('"').strip("'")
        if not payload:
            return ["[ERR]send: empty payload"]
        parts = payload.split(None, 1)
        name = parts[0].strip('"')
        rest = parts[1] if len(parts) > 1 else ""
        if name == "reg_write_32":
            vals = [v for v in rest.replace(" ", ",").split(",") if v]
            if len(vals) < 2:
                return ["[ERR]reg_write_32: bad parameters"]
            addr, val = _hex(vals[0]), _hex(vals[1]) & 0xFFFFFFFF
            self.state.reg32_values[addr] = val
            return []
        if name == "reg_read_32":
            addr = _hex(rest.split(",")[0])
            val = self.state.reg32_values.get(addr, self.state.read_word(addr & 0xFFFFFFF) & 0xFFFFFFFF)
            return [f"reg_read_32 0x{addr:x}: 0x{val:08X}"]
        if name == "set_amu_state":
            self.state.amu_event.append(rest)
            return []
        if name == "switch_core_suppend":
            try:
                cid = int(payload.split()[0]) if payload.split()[0].isdigit() else -1
            except Exception:
                cid = -1
            if cid >= 0:
                self.state.core_suspended.add(cid)
            return []
        allowed = {"plat_send_sgi_to_cpu", "plat_send_sgi_to_cpus",
                   "etr_init", "etf_init", "funnel_init",
                   "core_enable_access_trace_reg_smc",
                   "gic_auto_basic_test0_init", "gic_sgi_test_005",
                   "say_hello", "core_enter_wfi",
                   "ScmiNotifyTfInit", "ScmiHikpCmdSend",
                   "l3d_show_all_counter", "switch_sec_shell"}
        if name in allowed:
            return []
        return [f"[ERR]send: unsupported payload {name}"]

    def _cmd_djmem(self, a: list[str]) -> list[str]:
        if len(a) < 3:
            return ["[ERR]djmem: usage djmem <addr> <r|w> [val]"]
        addr = _hex(a[0])
        mapped = (addr & 0xFFFFFFFF) - 0x06000000
        if a[1] in ("w", "W"):
            val = _hex(a[2])
            self.state.write_word(mapped, val & 0xFFFFFFFF)
            return []
        if a[1] in ("r", "R"):
            val = self.state.read_word(mapped) & 0xFFFFFFFF
            return [f"0x{mapped:x}: 0x{val:08x}"]
        return ["[ERR]djmem: mode must be r or w"]

    def _cmd_set(self, a: list[str]) -> list[str]:
        if len(a) >= 3 and a[0] == "amu" and a[1] == "event":
            self.state.amu_event.append(" ".join(a[2:]))
            return []
        return [f"[ERR]set: invalid parameters {' '.join(a)}"]

    # ---- simulator-only control channel ----------------------------------
    def _cmd_simctl(self, a: list[str]) -> list[str]:
        if not a:
            return ["simctl load <path> <size> <sha256> | simctl info | simctl reset"]
        if a[0] == "load" and len(a) >= 4:
            self.state.loaded_image = {"path": a[1], "size": int(a[2]), "sha256": a[3]}
            return ["OK"]
        if a[0] == "info":
            img = self.state.loaded_image
            return [f"loaded: {img.get('path', '')} size={img.get('size', 0)} sha256={img.get('sha256', '')}"]
        if a[0] == "reset":
            self.state.reset()
            return ["OK"]
        return ["simctl load <path> <size> <sha256> | simctl info | simctl reset"]


async def _shell(reader, writer, sim: FirmwareSim) -> None:
    writer.write("".join(line + "\r\n" for line in sim.boot_log))
    writer.write(PROMPT)
    while True:
        try:
            raw = await reader.readline()
        except Exception:
            break
        if not raw:
            break
        line = raw.rstrip("\r\n")
        if not line:
            writer.write(PROMPT)
            continue
        writer.write(line + "\r\n")
        for out_line in sim.handle(line):
            writer.write(out_line + "\r\n")
        writer.write(PROMPT)
        await writer.drain()


class SimServer:
    """In-process telnet server; used by tests and `python -m swarmtest.sim`."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0,
                 state: SimState | None = None,
                 faults: list[dict] | None = None) -> None:
        self.sim = FirmwareSim(state)
        if faults:
            self.sim.state.install_faults(faults)
        self.host = host
        self.port = port
        self._server = None

    async def start(self) -> "SimServer":
        async def handler(reader, writer):
            await _shell(reader, writer, self.sim)

        self._server = await telnetlib3.create_server(
            host=self.host, port=self.port, shell=handler,
            encoding="utf8", connect_maxwait=0.2,
        )
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def __aenter__(self) -> "SimServer":
        return await self.start()

    async def __aexit__(self, *exc) -> None:
        await self.stop()


async def serve(host: str = "127.0.0.1", port: int = 2323) -> None:
    srv = SimServer(host, port)
    await srv.start()
    print(f"firmware simulator listening on {host}:{srv.port}")
    try:
        await asyncio.Event().wait()
    finally:
        await srv.stop()
