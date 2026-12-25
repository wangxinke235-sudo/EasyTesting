from __future__ import annotations
"""Runtime embedded into exported standalone Python case bundles.

This module is read as source text by :mod:`swarmtest.export` and appended to
the exported case sources.  It deliberately has no ``swarmtest`` imports: the
bundle installs lightweight ``swarmtest.*`` compatibility modules in
``sys.modules`` so the original generated case files and ``iautos_compat`` can
run without the platform package installed.
"""

import argparse
import asyncio
import base64
import datetime
import json
import os
import sys
import tempfile
import time
import traceback
import types
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

NEWLINE_SEQ = "\r\n"
UART_NEWLINE_SEQ = "\r\r\n"

_DATA_ROOT: Path | None = None
_EXPORTED_DATA: dict[str, str] = {}
_EXPORTED_COMPAT_SOURCE = ""
_EXPORTED_BASE_SOURCE = ""
_EXPORTED_CASE_SOURCE = ""
_EXPORTED_SCRIPT_PATH = ""


class MachineTimeoutError(TimeoutError):
    def __init__(self, target: str = "") -> None:
        self.target = target
        super().__init__(f"target {target!r} timed out")


class FirmwareError(RuntimeError):
    pass


@dataclass
class TargetConfig:
    name: str
    conn: dict[str, Any]
    idle_resp: str
    protocol: str = "telnet"
    auth: dict[str, Any] = field(default_factory=dict)
    log_prefix: str = "logs"
    send_chunk_size: int = 4
    send_chunk_delay: float = 0.002
    post_send_delay: float = 0.05
    read_timeout: float = 2.0
    hang_timeout: int = 100


@dataclass
class FirmwareConfig:
    repo_dir: str = "../LowPower/Kunpeng/1650_V200"
    defconfig: str = "1650L_1920_FPGA_defconfig"
    product: str = "1650L_1920"
    artifact_name: str = "KP920G_IPU.bin"
    artifacts_dir: str = "artifacts"
    load_addr: str = "0x20000000"
    skip_build: bool = False
    remote_dir: str = "/home/ftpuser"
    remote_name: str = ""
    load_command: str = ""
    verify_command: str = ""
    load_timeout: int = 120
    verify_expect: str = ""


TARGET_ALIASES: dict[str, tuple[str, ...]] = {
    "ap": ("cpu",),
    "cpu": ("ap",),
}


def resolve_target_name(targets: dict[str, Any], name: str) -> str:
    """Return the configured target name for `name`, following TARGET_ALIASES."""
    if name in targets:
        return name
    for alias in TARGET_ALIASES.get(name, ()):
        if alias in targets:
            return alias
    return name

def default_run_policy() -> dict[str, Any]:
    return {"timeout_s": 0, "retries": 0, "auto_diagnose": True, "tags": []}


@dataclass
class PlatformConfig:
    dut_id: str = "EXPORT-1650L-01"
    reset_url: str = ""
    ftp: dict[str, str] = field(default_factory=lambda: {"host": "127.0.0.1", "user": "ftpuser", "passwd": "p"})
    targets: dict[str, TargetConfig] = field(default_factory=dict)
    firmware: FirmwareConfig = field(default_factory=FirmwareConfig)
    sim: dict[str, Any] = field(default_factory=dict)
    case_options: dict[str, Any] = field(default_factory=dict)
    run_policy: dict[str, Any] = field(default_factory=default_run_policy)
    llm: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "PlatformConfig":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        targets: dict[str, TargetConfig] = {}
        for name, tc in (raw.get("targets") or {}).items():
            item = dict(tc or {})
            item.setdefault("idle_resp", "")
            targets[name] = TargetConfig(name=item.pop("name", name), **item)
        fw_raw = raw.get("firmware") or {}
        fw = FirmwareConfig(**{k: v for k, v in fw_raw.items() if k in FirmwareConfig.__dataclass_fields__})
        return cls(
            dut_id=str(raw.get("dut_id", "EXPORT-1650L-01")),
            reset_url=str(raw.get("reset_url", "") or ""),
            ftp=dict(raw.get("ftp") or {"host": "127.0.0.1", "user": "ftpuser", "passwd": "p"}),
            targets=targets,
            firmware=fw,
            sim={},  # standalone bundles always talk to the configured target, never platform sim
            case_options=dict(raw.get("case_options") or {}),
            run_policy=default_run_policy(),
            llm={},
        )

    def resolve_target_name(self, name: str) -> str:
        return resolve_target_name(self.targets, name)

    def has_target(self, name: str) -> bool:
        return self.resolve_target_name(name) in self.targets

    def target(self, name: str) -> TargetConfig:
        key = self.resolve_target_name(name)
        if key not in self.targets:
            raise KeyError(f"target {name!r} not in config (have: {sorted(self.targets)})")
        return self.targets[key]


class Logger:
    def __init__(self, file_name: str) -> None:
        self._logs: list[tuple[float, str]] = []
        self._file_name = file_name
        Path(file_name).parent.mkdir(parents=True, exist_ok=True)

    def log_line(self, line: str) -> None:
        self._logs.append((time.time(), line))

    def _emit(self, tag: str, line: str) -> None:
        print(f"{tag}[{datetime.datetime.now():%H:%M:%S}] {line}")
        self._logs.append((time.time(), f"{tag}: {line}"))

    def log_info(self, line: str) -> None:
        self._emit("Info", line)

    def log_warn(self, line: str) -> None:
        self._emit("Warn", line)

    def log_err(self, line: str) -> None:
        self._emit("Err", line)

    def dump_formatted(self) -> str:
        out = [f"[{datetime.datetime.fromtimestamp(t):%H:%M:%S.%f}]: {line}" for t, line in self._logs]
        self._logs.clear()
        return "\n".join(out) + ("\n" if out else "")

    def flush(self) -> None:
        if not self._logs:
            return
        with open(self._file_name, "a+", encoding="utf-8") as fp:
            fp.write(self.dump_formatted())

    def close(self) -> None:
        self.flush()


class TargetMachine:
    """Prompt-framed telnet/SSH console connection (subset of platform API)."""

    def __init__(self, name: str, reader: Any, writer: Any, idle_resp: str,
                 log_prefix: str = "logs", *, send_chunk_size: int = 4,
                 send_chunk_delay: float = 0.002, post_send_delay: float = 0.05,
                 read_timeout: float = 2.0, hang_timeout: int = 100) -> None:
        self._reader = reader
        self._writer = writer
        self._idle_resp = idle_resp
        self.name = name
        self._send_chunk_size = send_chunk_size
        self._send_chunk_delay = send_chunk_delay
        self._post_send_delay = post_send_delay
        self._read_timeout = read_timeout
        self._hang_timeout = hang_timeout
        stamp = datetime.datetime.now().strftime("%Y-%m-%d-%H_%M_%S")
        Path(log_prefix).mkdir(parents=True, exist_ok=True)
        self.logger = Logger(f"{log_prefix}/{name}_{stamp}.log")
        self._tx_lock = asyncio.Lock()
        self.err_check_hook = None
        self.log_split_func = lambda raw: raw.replace(UART_NEWLINE_SEQ, "").split(NEWLINE_SEQ)

    @property
    def idle_resp(self) -> str:
        return self._idle_resp

    def set_idle_resp(self, idle_resp: str) -> None:
        self._idle_resp = idle_resp

    def set_err_check_hook(self, hook: Any) -> None:
        self.err_check_hook = hook

    def set_log_split_func(self, hook: Any) -> None:
        self.log_split_func = hook

    async def disconnect(self) -> None:
        self.logger.close()
        try:
            self._writer.close()
        except Exception:
            pass
        try:
            wait = getattr(self._writer, "wait_closed", None)
            if wait is not None:
                await wait()
        except Exception:
            pass

    async def is_ready(self, timeout: int | None = None) -> bool:
        timeout = timeout or self._hang_timeout
        if not self._reader or not self._writer:
            return False
        try:
            self._writer.write(NEWLINE_SEQ)
            await self._writer.drain()
            deadline = asyncio.get_running_loop().time() + timeout
            while asyncio.get_running_loop().time() < deadline:
                try:
                    return bool(await asyncio.wait_for(self._log_until_idle(), timeout=2.0))
                except asyncio.TimeoutError:
                    continue
            return False
        except Exception:
            return False

    async def _log_until_idle(self, expect_str: str = "", command: str = "",
                              notsend_time: int = 0) -> list[str]:
        buf = ""
        lines: list[str] = []
        prompt = self._idle_resp.strip()
        while True:
            self.logger.flush()
            try:
                raw_resp = await asyncio.wait_for(self._reader.read(1024), self._read_timeout)
            except asyncio.TimeoutError:
                if notsend_time <= 0:
                    self._writer.write(NEWLINE_SEQ)
                else:
                    notsend_time -= max(1, int(self._read_timeout))
                continue
            buf += raw_resp
            normalized = buf.replace("\r\r\n", "\n").replace("\r\n", "\n")
            parts = normalized.split("\n")
            tail = parts[-1]
            complete = parts[:-1]
            for line in complete[len(lines):]:
                self.logger.log_line(line)
            lines = complete
            if self.err_check_hook is not None and lines:
                err = self.err_check_hook(lines)
                if err is not None:
                    raise err
            tail_stripped = tail.strip()
            while tail_stripped.endswith(prompt):
                tail_stripped = tail_stripped[:-len(prompt)].strip()
            if tail_stripped == "" and tail.strip().endswith(prompt):
                return lines
            if expect_str and expect_str in buf and tail_stripped == "" and prompt in tail:
                return lines
            await asyncio.sleep(0.01)

    async def _run_command(self, command: str, ignore_resp: bool, expect_str: str,
                           timeout: int, notsend_time: int) -> list[str]:
        cmd = f"{command}{NEWLINE_SEQ}"
        chunk = max(1, self._send_chunk_size)
        for i in range(0, len(cmd), chunk):
            self._writer.write(cmd[i:i + chunk])
            try:
                await asyncio.wait_for(self._writer.drain(), self._hang_timeout)
            except asyncio.TimeoutError:
                raise MachineTimeoutError(self.name)
            if self._send_chunk_delay:
                await asyncio.sleep(self._send_chunk_delay)
        if self._post_send_delay:
            await asyncio.sleep(self._post_send_delay)
        if ignore_resp:
            return []
        try:
            logs = await asyncio.wait_for(
                self._log_until_idle(expect_str, command, notsend_time), timeout
            )
        except asyncio.TimeoutError:
            raise MachineTimeoutError(self.name)
        self.logger.flush()
        return logs

    async def run_command(self, command: str, ignore_resp: bool = False,
                          expect_str: str = "", timeout: int | None = None,
                          notsend_time: int = 0) -> list[str]:
        timeout = timeout or self._hang_timeout
        if notsend_time == 0:
            notsend_time = max(1, timeout - 10)
        async with self._tx_lock:
            return await self._run_command(command, ignore_resp, expect_str, timeout, notsend_time)

    async def run_script(self, script_path: str, ignore_resp: bool = False) -> list[str]:
        logs: list[str] = []
        async with self._tx_lock:
            with open(script_path, "r", encoding="utf-8") as script:
                for line in script.readlines():
                    if line.strip():
                        logs.extend(await self.run_command(line.strip(), ignore_resp=ignore_resp))
        return logs


class _SshTargetMachine(TargetMachine):
    def __init__(self, target_cfg: TargetConfig, ssh_conn: Any, process: Any) -> None:
        super().__init__(
            target_cfg.name, process.stdout, process.stdin, target_cfg.idle_resp,
            target_cfg.log_prefix,
            send_chunk_size=target_cfg.send_chunk_size,
            send_chunk_delay=target_cfg.send_chunk_delay,
            post_send_delay=target_cfg.post_send_delay,
            read_timeout=target_cfg.read_timeout,
            hang_timeout=target_cfg.hang_timeout,
        )
        self._ssh_conn = ssh_conn
        self._process = process

    async def disconnect(self) -> None:
        self.logger.close()
        try:
            self._process.close()
        except Exception:
            pass
        try:
            self._ssh_conn.close()
            await self._ssh_conn.wait_closed()
        except Exception:
            pass


async def create_target(target_cfg: TargetConfig) -> TargetMachine:
    conn = dict(target_cfg.conn)
    protocol = (target_cfg.protocol or "telnet").lower()
    if protocol == "ssh":
        try:
            import asyncssh  # type: ignore
        except ImportError as exc:
            raise RuntimeError("SSH target requires optional dependency: pip install asyncssh") from exc
        auth = dict(target_cfg.auth or {})
        kwargs: dict[str, Any] = {
            "host": conn.get("host", "127.0.0.1"),
            "port": int(conn.get("port", 22) or 22),
            "username": auth.get("username") or auth.get("user") or "root",
            "known_hosts": None,
        }
        if auth.get("password"):
            kwargs["password"] = auth["password"]
        if auth.get("key_file"):
            kwargs["client_keys"] = [auth["key_file"]]
        if auth.get("passphrase"):
            kwargs["passphrase"] = auth["passphrase"]
        ssh_conn = await asyncssh.connect(**kwargs)
        proc = await ssh_conn.create_process(term_type="xterm" if auth.get("pty") else None, encoding="utf-8")
        return _SshTargetMachine(target_cfg, ssh_conn, proc)
    try:
        import telnetlib3  # type: ignore
    except ImportError as exc:
        raise RuntimeError("telnet target requires optional dependency: pip install telnetlib3") from exc
    kwargs = dict(conn)
    read_timeout = kwargs.pop("connect_timeout", None)
    if read_timeout is not None:
        kwargs["timeout"] = read_timeout
    reader, writer = await telnetlib3.open_connection(**kwargs)
    return TargetMachine(
        target_cfg.name, reader, writer, target_cfg.idle_resp, target_cfg.log_prefix,
        send_chunk_size=target_cfg.send_chunk_size,
        send_chunk_delay=target_cfg.send_chunk_delay,
        post_send_delay=target_cfg.post_send_delay,
        read_timeout=target_cfg.read_timeout,
        hang_timeout=target_cfg.hang_timeout,
    )


@dataclass
class CheckResult:
    name: str
    passed: bool
    expected: Any = None
    actual: Any = None
    detail: str = ""
    step: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "step": self.step, "passed": self.passed,
                "expected": self.expected, "actual": self.actual, "detail": self.detail}


@dataclass
class CheckRecorder:
    results: list[CheckResult] = field(default_factory=list)
    step: str = ""

    def set_step(self, step: str) -> None:
        self.step = step

    def record(self, name: str, passed: bool, expected: Any = None,
               actual: Any = None, detail: str = "") -> CheckResult:
        res = CheckResult(name=name, passed=bool(passed), expected=expected,
                          actual=actual, detail=detail, step=self.step)
        self.results.append(res)
        return res

    def add(self, name: str, condition: Any, expected: Any = None,
            actual: Any = None, detail: str = "") -> CheckResult:
        try:
            ok = bool(condition())
        except Exception as exc:
            return self.record(name, False, expected, actual, f"{detail}; exception: {exc}")
        return self.record(name, ok, expected, actual, detail)

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.results)

    @property
    def failed(self) -> list[CheckResult]:
        return [r for r in self.results if not r.passed]

    def summary(self) -> dict[str, Any]:
        return {"total": len(self.results),
                "passed": sum(1 for r in self.results if r.passed),
                "failed": sum(1 for r in self.results if not r.passed),
                "checks": [r.to_dict() for r in self.results]}


class StepLogger:
    def __init__(self, file_path: Path) -> None:
        self.file_path = Path(file_path)
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        self._events: list[dict[str, Any]] = []
        self._fp = self.file_path.open("a", encoding="utf-8")
        self._t0 = time.time()

    def event(self, level: str, kind: str, message: str, **extra: Any) -> None:
        ev = {"ts": datetime.datetime.now().isoformat(timespec="milliseconds"),
              "elapsed": round(time.time() - self._t0, 3), "level": level,
              "kind": kind, "message": message}
        ev.update(extra)
        self._events.append(ev)
        self._fp.write(json.dumps(ev, ensure_ascii=False) + "\n")
        self._fp.flush()
        prefix = {"step": "==>", "info": "   ", "warn": "WARN", "error": "ERR", "pass": "PASS", "fail": "FAIL"}
        print(f"{prefix.get(kind, '   ')} {message}")

    def step(self, message: str) -> None:
        self.event("info", "step", message)

    def snapshot(self) -> int:
        return len(self._events)

    def since(self, index: int) -> list[dict[str, Any]]:
        return list(self._events[index:])

    def info(self, message: str, **extra: Any) -> None:
        self.event("info", "info", message, **extra)

    def warn(self, message: str, **extra: Any) -> None:
        self.event("warn", "warn", message, **extra)

    def error(self, message: str, **extra: Any) -> None:
        self.event("error", "error", message, **extra)

    def close(self) -> None:
        self._fp.close()


@dataclass
class TestContext:
    config: PlatformConfig
    case_name: str
    run_dir: Path
    logger: StepLogger
    checks: CheckRecorder = field(default_factory=CheckRecorder)
    _targets: dict[str, TargetMachine] = field(default_factory=dict)
    _target_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    resources: dict[str, Any] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)

    def log_dir(self) -> Path:
        d = self.run_dir / self.case_name / "targets"
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def target(self, name: str, target_cls: Any = None) -> TargetMachine:
        key = self.config.resolve_target_name(name)
        if key in self._targets:
            return self._targets[key]
        lock = self._target_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key in self._targets:
                return self._targets[key]
            base_cfg = self.config.target(name)
            cfg = TargetConfig(
                name=base_cfg.name, conn=dict(base_cfg.conn), idle_resp=base_cfg.idle_resp,
                protocol=base_cfg.protocol, auth=dict(base_cfg.auth),
                log_prefix=str(self.log_dir()), send_chunk_size=base_cfg.send_chunk_size,
                send_chunk_delay=base_cfg.send_chunk_delay, post_send_delay=base_cfg.post_send_delay,
                read_timeout=base_cfg.read_timeout, hang_timeout=base_cfg.hang_timeout,
            )
            tm = await create_target(cfg)
            if target_cls is not None and isinstance(target_cls, type) \
                    and target_cls.__name__ != "TargetMachine" \
                    and hasattr(target_cls, "from_parent") \
                    and target_cls.__module__ not in ("swarmtest.framework.target_machine",):
                tm = target_cls.from_parent(tm)
            self._targets[key] = tm
            self.logger.info(f"connected target '{name}' -> {cfg.conn}")
            return tm

    async def close_targets(self) -> None:
        for tm in self._targets.values():
            try:
                await tm.disconnect()
            except Exception:
                pass
        self._targets.clear()


class TestCase:
    name: str = "unnamed"
    title: str = ""
    description: str = ""
    category: str = ""
    product: str = "1650L_1920"
    tags: tuple[str, ...] = ()
    timeout: int = 600
    form_id: str = ""
    preconditions: str = ""
    steps: tuple[str, ...] = ()
    success_criteria: tuple[str, ...] = ()

    def __init__(self, ctx: TestContext) -> None:
        self.ctx = ctx

    async def setup(self) -> None:
        pass

    async def run(self) -> None:
        raise NotImplementedError

    async def teardown(self) -> None:
        pass


class FirmwareWorkflow:
    def __init__(self, cfg: FirmwareConfig, *, repo_root: Path | None = None) -> None:
        self.cfg = cfg

    async def reset(self, target: TargetMachine, reset_url: str = "", timeout: int = 60) -> bool:
        if reset_url:
            def _post() -> int:
                req = urllib.request.Request(reset_url, data=b"", method="POST")
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return int(getattr(resp, "status", 200))
            try:
                status = await asyncio.to_thread(_post)
            except urllib.error.URLError as exc:
                raise FirmwareError(f"reset hook failed: {exc}") from exc
            if status >= 400:
                raise FirmwareError(f"reset hook failed: HTTP {status}")
        else:
            await target.run_command("reboot", ignore_resp=True, timeout=10)
        return await self.wait_ready(target, timeout=timeout)

    @staticmethod
    async def wait_ready(target: TargetMachine, timeout: int = 60) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if await target.is_ready(timeout=min(5, timeout)):
                return True
            await asyncio.sleep(0.5)
        return False


def _materialize_data() -> None:
    global _DATA_ROOT
    if _DATA_ROOT is not None:
        return
    import atexit
    import shutil
    root = Path(tempfile.mkdtemp(prefix="exported_cases_"))
    _DATA_ROOT = root
    atexit.register(shutil.rmtree, root, True)
    base_dir = root / "projects" / "standalone" / "iautos_data"
    base_dir.mkdir(parents=True, exist_ok=True)
    for name, encoded in _EXPORTED_DATA.items():
        if name.startswith("ftp/"):
            # FTP payload files are served by the local ftpd shim so case code's
            # `get_file(name)` works unchanged.
            target = base_dir / "ftp_files" / name[len("ftp/"):]
        else:
            target = base_dir / "reg_info" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(zlib.decompress(base64.b64decode(encoded)))
    ftp_dir = base_dir / "ftp_files"
    if ftp_dir.is_dir():
        _start_local_ftpd(ftp_dir)


def _start_local_ftpd(files_dir: Path) -> None:
    """Serve embedded FTP files on 127.0.0.1:2121 with a minimal ftpd.

    Case code runs `ftpget -u <user> -p <pass> <host> <name>`; the shim accepts
    any login and serves only the embedded files, so no external FTP server is
    needed. Silently skips when pyftpdlib is unavailable or the port is taken.
    """
    try:
        from pyftpdlib.authorizers import DummyAuthorizer
        from pyftpdlib.handlers import FTPHandler
        from pyftpdlib.servers import FTPServer
    except ImportError:
        return
    import threading

    def _serve() -> None:
        authorizer = DummyAuthorizer()
        authorizer.add_user("ftpuser", "ftpuser", str(files_dir), perm="elr")
        handler = FTPHandler
        handler.authorizer = authorizer
        handler.banner = "embedded export ftpd"
        try:
            server = FTPServer(("127.0.0.1", 2121), handler)
        except OSError:
            return
        server.serve_forever()

    threading.Thread(target=_serve, daemon=True).start()


def _make_module(name: str, attrs: dict[str, Any]) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__package__ = name.rpartition(".")[0]
    mod.__dict__.update(attrs)
    sys.modules[name] = mod
    if "." in name:
        parent_name, _, child = name.rpartition(".")
        parent = sys.modules.get(parent_name)
        if parent is not None:
            setattr(parent, child, mod)
    return mod


def _exec_source(name: str, source: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__package__ = name.rpartition(".")[0]
    mod.__file__ = f"<embedded:{name}>"
    sys.modules[name] = mod
    if "." in name:
        parent_name = name.rpartition(".")[0]
        parent = sys.modules.get(parent_name)
        if parent is not None:
            setattr(parent, name.rpartition(".")[2], mod)
    exec(compile(source, mod.__file__, "exec"), mod.__dict__)
    return mod


def _install_runtime_modules() -> None:
    _make_module("swarmtest", {"__path__": []})
    _make_module("swarmtest.framework", {"__path__": []})
    _make_module("swarmtest.cases", {"__path__": []})

    def _workspace_root() -> Path:
        _materialize_data()
        assert _DATA_ROOT is not None
        return _DATA_ROOT

    _make_module("swarmtest.framework.error", {
        "MachineTimeoutError": MachineTimeoutError,
        "FirmwareError": FirmwareError,
    })
    _make_module("swarmtest.framework.checks", {
        "CheckResult": CheckResult,
        "CheckRecorder": CheckRecorder,
    })
    _make_module("swarmtest.framework.config", {
        "TargetConfig": TargetConfig,
        "FirmwareConfig": FirmwareConfig,
        "PlatformConfig": PlatformConfig,
        "default_run_policy": default_run_policy,
    })
    _make_module("swarmtest.framework.case", {
        "TestCase": TestCase,
        "TestContext": TestContext,
        "StepLogger": StepLogger,
    })
    _make_module("swarmtest.framework.target_machine", {
        "TargetMachine": TargetMachine,
        "create_target": create_target,
        "NEWLINE_SEQ": NEWLINE_SEQ,
    })
    _make_module("swarmtest.framework.firmware", {
        "FirmwareWorkflow": FirmwareWorkflow,
        "FirmwareError": FirmwareError,
    })
    _make_module("swarmtest.framework.project", {
        "workspace_root": _workspace_root,
        "active_project_name": lambda *a, **k: "standalone",
    })
    _exec_source("swarmtest.cases.base", _EXPORTED_BASE_SOURCE)
    _exec_source("swarmtest.cases.iautos_compat", _EXPORTED_COMPAT_SOURCE)


async def _run_one(case_cls: type, config: PlatformConfig, run_dir: Path,
                   timeout_override: float = 0.0) -> dict[str, Any]:
    checks = CheckRecorder()
    log = StepLogger(run_dir / "run.log")
    ctx = TestContext(config=config, case_name=case_cls.name, run_dir=run_dir, logger=log, checks=checks)
    case = case_cls(ctx)
    t0 = asyncio.get_running_loop().time()
    status = "passed"
    error: str | None = None
    try:
        async def body() -> None:
            await case.setup()
            await case.run()

        timeout_s = timeout_override if timeout_override > 0 else float(case_cls.timeout or 600)
        await asyncio.wait_for(body(), timeout=timeout_s)
    except asyncio.TimeoutError:
        status = "timeout"
        error = f"case exceeded timeout {timeout_s}s"
        log.error(error)
    except Exception as exc:
        status = "error"
        error = f"{type(exc).__name__}: {exc}"
        log.error(error, traceback=traceback.format_exc())
    finally:
        try:
            await asyncio.wait_for(case.teardown(), timeout=180)
        except Exception as exc:
            msg = f"teardown failed: {type(exc).__name__}: {exc}"
            log.error(msg, traceback=traceback.format_exc())
            if error is None:
                status = "error"
                error = msg
        try:
            await ctx.close_targets()
        except Exception:
            pass

    if status == "passed" and checks.failed:
        status = "failed"
    duration = round(asyncio.get_running_loop().time() - t0, 2)
    summary = checks.summary()
    log.close()
    return {
        "name": case_cls.name,
        "title": case_cls.title or case_cls.name,
        "status": status,
        "duration_s": duration,
        "checks": summary,
        "error": error,
    }


def _load_exported_cases() -> dict[str, type]:
    _install_runtime_modules()
    loaded: dict[str, type] = {}
    mod_name = "swarmtest.cases._exported_case"
    try:
        mod = _exec_source(mod_name, _EXPORTED_CASE_SOURCE)
    except Exception as exc:
        print(f"ERROR loading embedded case source: {type(exc).__name__}: {exc}", file=sys.stderr)
        return loaded
    for value in vars(mod).values():
        if (isinstance(value, type) and issubclass(value, TestCase)
                and value is not TestCase and value is not getattr(sys.modules["swarmtest.cases.base"], "ShellCase", None)
                and getattr(value, "name", "") not in ("", "unnamed")
                and value.__module__ == mod_name):
            loaded[value.name] = value
    return loaded


load_exported_cases = _load_exported_cases


def print_stepname(name: Any) -> None:
    print(f"==> {name}", flush=True)


def log_message(level: Any, *args: Any) -> None:
    print(f"[{level}] {' '.join(str(a) for a in args)}", flush=True)


def _literal_config_values(path: Path) -> dict[str, Any]:
    """Read simple ``name = literal`` assignments without executing project code."""
    import ast
    values: dict[str, Any] = {}
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        try:
            value = ast.literal_eval(node.value)
        except (SyntaxError, ValueError):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                values[target.id] = value
    return values


def _string_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        import ast
        try:
            parsed = ast.literal_eval(value)
        except (SyntaxError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _is_cida_project(path: Path) -> bool:
    return (path / "TestConfig" / "lcm_config" / "lcm_config.py").is_file()


def _resolve_cida_project(script_path: str, argv: list[str]) -> Path | None:
    candidates: list[Path] = []
    for arg in reversed(argv):
        if arg.startswith("-"):
            continue
        candidate = Path(arg).expanduser()
        if candidate.is_dir():
            candidates.append(candidate.resolve())
        break
    if script_path:
        current = Path(script_path).resolve()
        for parent in current.parents:
            if parent.name.lower() == "testscript":
                candidates.append(parent.parent)
                break
        for parent in current.parents:
            candidates.append(parent)
    for candidate in candidates:
        if _is_cida_project(candidate):
            return candidate
    return None


def _load_cida_config(project_root: Path) -> PlatformConfig:
    """Build a PlatformConfig from the CIDA lcm_config.py env_info string."""
    cfg_path = project_root / "TestConfig" / "lcm_config" / "lcm_config.py"
    values = _literal_config_values(cfg_path)
    env_info = _string_dict(values.get("env_info", {}))
    targets: dict[str, TargetConfig] = {}
    for name, info in env_info.items():
        if not isinstance(info, dict):
            continue
        conn = dict(info.get("conn") or {})
        host = conn.get("host") or info.get("host")
        port = conn.get("port") or info.get("port")
        if not host or port in (None, ""):
            continue
        targets[str(name)] = TargetConfig(
            name=str(name),
            conn={"host": str(host), "port": int(port)},
            idle_resp=str(info.get("idle_resp") or ""),
        )
    if not targets:
        raise RuntimeError(f"no usable targets found in {cfg_path} env_info")
    ftp = dict(PlatformConfig().ftp)
    ftp_raw = _string_dict(values.get("ftp_info", {}))
    for key in ("host", "user", "passwd"):
        if key in ftp_raw:
            ftp[key] = str(ftp_raw[key])
    case_options: dict[str, Any] = {}
    ap_eth = _string_dict(values.get("ap_eth_info", {}))
    if all(k in ap_eth for k in ("ip", "netmask", "gateway")):
        case_options["ap_eth_info"] = ap_eth
    return PlatformConfig(
        dut_id=str(values.get("env_dut_id") or "CIDA"),
        ftp=ftp,
        targets=targets,
        case_options=case_options,
    )


def _report_cida_result(project_root: Path, number: str, result: str,
                        begin: str, end: str) -> None:
    """Write the CIDA result line where iAutosCore / TestLog expect it."""
    line = f"{number} {result} {begin} {end}\r\n"
    paths = [
        project_root / "TestLog" / "result.txt",
        Path.cwd() / "result.txt",
    ]
    if project_root.parent.name == "project":
        paths.append(project_root.parent.parent / "workspace" / project_root.name / "result.txt")
    seen: set[str] = set()
    for path in paths:
        key = str(path.resolve())
        if key in seen:
            continue
        seen.add(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fp:
                fp.write(line)
        except OSError as exc:
            print(f"WARN: cannot write CIDA result {path}: {exc}", file=sys.stderr)


class IautosTestCaseFrame:
    """Bridge to the CIDA async IAutosCase lifecycle.

    Exported scripts subclass this with ``precondition_async`` /
    ``procedure_async`` / ``postcondition_async`` and call ``startcase()`` like
    a CIDA script.  ``_run_phase`` delegates to the embedded SwarmTest case.

    ``startcase()`` supports both invocation styles:
    - CIDA: ``python script.py <project_root>`` reads
      ``TestConfig/lcm_config/lcm_config.py`` and writes ``result.txt``.
    - Standalone: ``python script.py --config ...|--ipu-host ...`` runs the
      embedded case through ``swarmtest_utils.run_cases``.
    """

    def __init__(self, testcase_name: str = "", testname: Any = "") -> None:
        self.testcase_name = testcase_name
        if isinstance(testname, (list, tuple)):
            testname = testname[0] if testname else ""
        self.testcase_number = str(testname or testcase_name)
        self.m_result = "pass"
        self.last_result: dict[str, Any] | None = None
        self._case: Any = None
        self._ctx: TestContext | None = None
        self._logger: StepLogger | None = None
        self._checks: CheckRecorder | None = None

    async def _run_phase(self, phase: str) -> None:
        if self._case is None:
            raise RuntimeError("case lifecycle started before setup")
        fn = getattr(self._case, phase, None)
        if fn is not None:
            await fn()

    async def precondition_async(self) -> None:
        await self._run_phase("precondition")

    async def procedure_async(self) -> None:
        await self._run_phase("procedure")

    async def postcondition_async(self) -> None:
        await self._run_phase("postcondition")

    def failure(self) -> None:
        print_stepname("4 失败")

    async def _run_bridge_case(self, config: PlatformConfig, run_dir: Path,
                               timeout_override: float = 0.0) -> dict[str, Any]:
        cases = load_exported_cases()
        case_cls = cases.get(self.testcase_number)
        if case_cls is None:
            raise RuntimeError(f"case {self.testcase_number!r} is not embedded in this script")
        checks = CheckRecorder()
        logger = StepLogger(run_dir / "run.log")
        ctx = TestContext(config=config, case_name=case_cls.name, run_dir=run_dir,
                          logger=logger, checks=checks)
        case = case_cls(ctx)
        self._case, self._ctx = case, ctx
        self._logger, self._checks = logger, checks
        t0 = asyncio.get_running_loop().time()
        status = "passed"
        error: str | None = None
        self.m_result = "pass"
        try:
            async def body() -> None:
                await case.setup()
                try:
                    await self.precondition_async()
                    if self.m_result == "pass":
                        await self.procedure_async()
                finally:
                    await self.postcondition_async()

            timeout_s = timeout_override if timeout_override > 0 else float(case_cls.timeout or 600)
            await asyncio.wait_for(body(), timeout=timeout_s)
        except asyncio.TimeoutError:
            status = "timeout"
            error = f"case exceeded timeout {timeout_s}s"
            logger.error(error)
        except Exception as exc:
            status = "error"
            error = f"{type(exc).__name__}: {exc}"
            logger.error(error, traceback=traceback.format_exc())
        finally:
            try:
                await asyncio.wait_for(case.teardown(), timeout=180)
            except Exception as exc:
                msg = f"teardown failed: {type(exc).__name__}: {exc}"
                logger.error(msg, traceback=traceback.format_exc())
                if error is None:
                    status, error = "error", msg
            try:
                await ctx.close_targets()
            except Exception:
                pass

        if status == "passed" and checks.failed:
            status = "failed"
        if self.m_result != "pass" and status == "passed":
            status = "failed"
        self.m_result = "pass" if status == "passed" else "fail"
        if self.m_result != "pass":
            try:
                self.failure()
            except Exception as exc:
                logger.error(f"failure hook failed: {type(exc).__name__}: {exc}")
        duration = round(asyncio.get_running_loop().time() - t0, 2)
        result = {
            "name": case_cls.name,
            "title": case_cls.title or case_cls.name,
            "status": status,
            "duration_s": duration,
            "checks": checks.summary(),
            "error": error,
        }
        logger.close()
        self.last_result = result
        return result

    def startcase(self) -> None:
        argv = list(sys.argv[1:])
        standalone_flags = {
            "--list", "--config", "--ipu-host", "--ipu-port", "--ipu-prompt",
            "--read-timeout", "--timeout", "--log-dir", "--report", "-h", "--help",
        }
        if any(arg in standalone_flags or arg.startswith("--") for arg in argv):
            from swarmtest_utils import parse_args, resolve_config, run_cases
            args = parse_args(argv)
            cases = load_exported_cases()
            if args.list:
                for name in sorted(cases):
                    cls = cases[name]
                    print(f"{name}\t{cls.title or ''}\t{cls.category or ''}")
                raise SystemExit(0)
            if self.testcase_number not in cases:
                print(f"ERROR: case {self.testcase_number!r} is not embedded in this script",
                      file=sys.stderr)
                raise SystemExit(2)
            config = resolve_config(args)
            rc = asyncio.run(run_cases(cases, [self.testcase_number], config,
                                       log_dir=args.log_dir, timeout=args.timeout,
                                       report=args.report))
            raise SystemExit(rc)

        script_path = _EXPORTED_SCRIPT_PATH or (sys.argv[0] if sys.argv else "")
        project_root = _resolve_cida_project(script_path, argv)
        if project_root is None:
            print("ERROR: not inside a CIDA project (TestConfig/lcm_config/lcm_config.py "
                  "not found); pass --config <config.json> or --ipu-host <host> for "
                  "standalone mode", file=sys.stderr)
            raise SystemExit(2)
        begin = time.strftime("%Y-%m-%d-%H:%M:%S")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        run_dir = project_root / "TestLog" / "runs" / f"{self.testcase_number}_{stamp}"
        try:
            config = _load_cida_config(project_root)
            asyncio.run(self._run_bridge_case(config, run_dir, 0.0))
        except Exception as exc:
            self.m_result = "fail"
            print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        end = time.strftime("%Y-%m-%d-%H:%M:%S")
        _report_cida_result(project_root, self.testcase_number, self.m_result, begin, end)
        print(f"{self.testcase_number} {self.m_result} {begin} {end}")
        raise SystemExit(0)


async def _run_cli(args: argparse.Namespace) -> int:
    cases = load_exported_cases()
    if args.list:
        for name in sorted(cases):
            cls = cases[name]
            print(f"{name}\t{cls.title or ''}\t{cls.category or ''}")
        return 0
    if not cases:
        print("ERROR: no embedded cases could be loaded", file=sys.stderr)
        return 2
    wanted = args.cases or list(cases)
    unknown = [name for name in wanted if name not in cases]
    if unknown:
        print(f"ERROR: unknown case(s): {', '.join(unknown)}; available: {', '.join(sorted(cases))}", file=sys.stderr)
        return 2

    config_path = args.config or os.environ.get("SWARMTEST_CONFIG")
    if config_path:
        config = PlatformConfig.load(config_path)
    elif args.ipu_host:
        target = TargetConfig(
            name="ipu", conn={"host": args.ipu_host, "port": args.ipu_port},
            idle_resp=args.ipu_prompt, send_chunk_size=64, send_chunk_delay=0.001,
            post_send_delay=0.05, read_timeout=args.read_timeout, hang_timeout=int(args.timeout or 100),
        )
        config = PlatformConfig(targets={"ipu": target})
    else:
        print("ERROR: provide --config <config.json> or --ipu-host <host> (telnet target)", file=sys.stderr)
        return 2

    run_root = Path(args.log_dir).resolve() / datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    run_root.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    for name in wanted:
        print(f"\n===== {name} : {cases[name].title or ''} =====", flush=True)
        results.append(await _run_one(cases[name], config, run_root, args.timeout))

    print("\n===== SUMMARY =====")
    for r in results:
        ck = r["checks"]
        msg = f"[{r['status'].upper()}] {r['name']} ({r['duration_s']}s, checks {ck['passed']}/{ck['total']})"
        if r.get("error"):
            msg += f" — {r['error']}"
        print(msg)
    if args.report:
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps({
            "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "config": str(config_path) if config_path else "inline",
            "sim": {},
            "results": results,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"report: {report_path}")
    return 0 if all(r["status"] == "passed" for r in results) else 1


def _standalone_main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Standalone exported SwarmTest cases (no swarmtest package required).")
    parser.add_argument("--list", action="store_true", help="list embedded cases and exit")
    parser.add_argument("--case", dest="cases", action="append", default=[],
                        help="case id to run (repeatable; default: all)")
    parser.add_argument("--config", default=None, help="project config.json with targets")
    parser.add_argument("--ipu-host", default=None, help="quick shortcut: ipu telnet host")
    parser.add_argument("--ipu-port", type=int, default=2323, help="quick shortcut: ipu telnet port")
    parser.add_argument("--ipu-prompt", default="Huawei LiteOS #", help="quick shortcut: ipu prompt")
    parser.add_argument("--read-timeout", type=float, default=2.0, help="target read timeout (seconds)")
    parser.add_argument("--timeout", type=float, default=0.0, help="override per-case timeout (seconds)")
    parser.add_argument("--log-dir", default="export_runs", help="directory for per-case logs")
    parser.add_argument("--report", default=None, help="write JSON report to this path")
    args = parser.parse_args(argv)
    try:
        rc = asyncio.run(_run_cli(args))
    except KeyboardInterrupt:
        rc = 130
    raise SystemExit(rc)
