"""Telnet target machine abstraction.

Adapted from Huabao/TelnetAutoTest (farmework/target_machine.py) with:
- configurable chunking / timeouts (JSON target configs);
- structured line capture for checkers;
- explicit log flushing and close semantics;
- works against the real LCM telnet consoles or the bundled local simulator.
"""
from __future__ import annotations

import asyncio
import datetime
import os
import re
import time
from typing import Any, Callable, Optional

import asyncssh
import telnetlib3

from .config import TargetConfig
from .error import MachineTimeoutError

NEWLINE_SEQ = "\r\n"
UART_NEWLINE_SEQ = "\r\r\n"

type reader_t = telnetlib3.TelnetReaderUnicode
type writer_t = telnetlib3.TelnetWriterUnicode
type err_check_hook_t = Callable[[list[str]], Optional[Exception]]
type log_split_func_t = Callable[[str], list[str]]


class Logger:
    """Collects timestamped log lines per target and writes them to disk."""

    def __init__(self, file_name: str) -> None:
        self._logs: list[tuple[float, str]] = []
        log_dir = os.path.dirname(file_name)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        self._file_name = file_name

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
        out: list[str] = []
        for t, line in self._logs:
            out.append(f"[{datetime.datetime.fromtimestamp(t):%H:%M:%S.%f}]: {line}")
        self._logs.clear()
        return "\n".join(out) + "\n"

    def flush(self) -> None:
        if not self._logs:
            return
        with open(self._file_name, "a+", encoding="utf-8") as fp:
            fp.write(self.dump_formatted())

    def close(self) -> None:
        self.flush()


def default_log_split_func() -> log_split_func_t:
    return lambda raw_resp: raw_resp.replace(UART_NEWLINE_SEQ, "").split(NEWLINE_SEQ)


class TargetMachine:
    """A telnet console connection with prompt framing and logging."""

    def __init__(
        self,
        name: str,
        reader: reader_t,
        writer: writer_t,
        idle_resp: str,
        log_prefix: str = "logs",
        *,
        send_chunk_size: int = 4,
        send_chunk_delay: float = 0.002,
        post_send_delay: float = 0.05,
        read_timeout: float = 2.0,
        hang_timeout: int = 100,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._idle_resp = idle_resp
        self._log_prefix = log_prefix
        self.name = name
        self._send_chunk_size = send_chunk_size
        self._send_chunk_delay = send_chunk_delay
        self._post_send_delay = post_send_delay
        self._read_timeout = read_timeout
        self._hang_timeout = hang_timeout

        log_dir = log_prefix
        os.makedirs(log_dir, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d-%H_%M_%S")
        self.logger = Logger(f"{log_dir}/{name}_{stamp}.log")
        self._tx_lock = asyncio.Lock()
        self.err_check_hook: Optional[err_check_hook_t] = None
        self.log_split_func: log_split_func_t = default_log_split_func()

    @property
    def idle_resp(self) -> str:
        return self._idle_resp

    def set_idle_resp(self, idle_resp: str) -> None:
        self._idle_resp = idle_resp

    def set_err_check_hook(self, hook: err_check_hook_t) -> None:
        self.err_check_hook = hook

    def set_log_split_func(self, hook: log_split_func_t) -> None:
        self.log_split_func = hook

    async def disconnect(self) -> None:
        self.logger.close()
        try:
            self._writer.close()
        except Exception:
            pass

    async def is_ready(self, timeout: int | None = None) -> bool:
        """Send an empty line; the target should answer with its prompt."""
        timeout = timeout or self._hang_timeout
        if not self._reader or not self._writer:
            return False
        try:
            self._writer.write(NEWLINE_SEQ)
            await self._writer.drain()
            await asyncio.wait_for(self._log_until_idle(), timeout)
        except asyncio.TimeoutError:
            return False
        except Exception:
            return False
        return True

    async def _log_until_idle(
        self, expect_str: str = "", command: str = "", notsend_time: int = 0
    ) -> list[str]:
        """Read until the shell prompt is the unterminated tail of the stream.

        Framing by prompt rather than by chunk boundaries avoids losing a line
        when CRLF splits across telnet reads, and avoids injecting extra empty
        lines (which would make the shell print extra prompts).
        """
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
            # Emit newly completed lines.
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

    async def _run_command(
        self,
        command: str,
        ignore_resp: bool,
        expect_str: str,
        timeout: int,
        notsend_time: int,
    ) -> list[str]:
        cmd = f"{command}{NEWLINE_SEQ}"
        chunk = max(1, self._send_chunk_size)
        for i in range(0, len(cmd), chunk):
            self._writer.write(cmd[i : i + chunk])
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

    async def run_command(
        self,
        command: str,
        ignore_resp: bool = False,
        expect_str: str = "",
        timeout: int | None = None,
        notsend_time: int = 0,
    ) -> list[str]:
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


class SshTargetMachine(TargetMachine):
    """Interactive SSH shell target (asyncssh), prompt-framed like telnet."""

    def __init__(self, target_cfg: TargetConfig, conn: asyncssh.SSHClientConnection,
                 process: asyncssh.SSHClientProcess) -> None:
        super().__init__(
            target_cfg.name,
            process.stdout,  # type: ignore[arg-type]
            process.stdin,   # type: ignore[arg-type]
            target_cfg.idle_resp,
            target_cfg.log_prefix,
            send_chunk_size=target_cfg.send_chunk_size,
            send_chunk_delay=target_cfg.send_chunk_delay,
            post_send_delay=target_cfg.post_send_delay,
            read_timeout=target_cfg.read_timeout,
            hang_timeout=target_cfg.hang_timeout,
        )
        self._ssh_conn = conn
        self._ssh_process = process
        self._ssh_pending = ""

    async def _ssh_read(self, size: int = 1024) -> str:
        return await asyncio.wait_for(self._reader.read(size), self._read_timeout)

    async def _log_until_idle(self, expect_str: str = "", command: str = "", notsend_time: int = 0):
        buf = self._ssh_pending
        self._ssh_pending = ""
        lines: list[str] = []
        prompt = self._idle_resp.strip()
        while True:
            self.logger.flush()
            try:
                raw_resp = await asyncio.wait_for(self._reader.read(1024), self._read_timeout)
            except asyncio.TimeoutError:
                if notsend_time <= 0:
                    try:
                        self._writer.write(NEWLINE_SEQ)
                        await self._writer.drain()
                    except Exception:
                        pass
                else:
                    notsend_time -= max(1, int(self._read_timeout))
                continue
            if not raw_resp:
                break
            if isinstance(raw_resp, bytes):
                raw_resp = raw_resp.decode("utf-8", errors="replace")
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
                self._ssh_pending = ""
                return lines
            if expect_str and expect_str in buf and tail_stripped == "" and prompt in tail:
                self._ssh_pending = ""
                return lines
            self._ssh_pending = tail
            await asyncio.sleep(0.01)

    async def disconnect(self) -> None:
        self.logger.close()
        try:
            self._ssh_process.close()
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
        auth = dict(target_cfg.auth or {})
        host = conn.get("host", "127.0.0.1")
        port = int(conn.get("port", 22) or 22)
        username = auth.get("username") or auth.get("user") or "root"
        kwargs: dict[str, Any] = {
            "host": host, "port": port, "username": username,
            "known_hosts": None,
        }
        if auth.get("password"):
            kwargs["password"] = auth["password"]
        if auth.get("key_file"):
            kwargs["client_keys"] = [auth["key_file"]]
        if auth.get("passphrase"):
            kwargs["passphrase"] = auth["passphrase"]
        ssh_conn = await asyncssh.connect(**kwargs)
        # Device CLIs generally work better without a PTY (no local echo / backspace noise);
        # request one only when explicitly configured (auth.pty=true).
        term = "xterm" if auth.get("pty") else None
        proc = await ssh_conn.create_process(term_type=term, encoding="utf-8")
        return SshTargetMachine(target_cfg, ssh_conn, proc)
    r, w = await telnetlib3.open_connection(**conn)
    return TargetMachine(
        target_cfg.name,
        r,  # type: ignore[arg-type]
        w,  # type: ignore[arg-type]
        target_cfg.idle_resp,
        target_cfg.log_prefix,
        send_chunk_size=target_cfg.send_chunk_size,
        send_chunk_delay=target_cfg.send_chunk_delay,
        post_send_delay=target_cfg.post_send_delay,
        read_timeout=target_cfg.read_timeout,
        hang_timeout=target_cfg.hang_timeout,
    )
