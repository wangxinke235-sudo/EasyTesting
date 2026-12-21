"""Framework shell-case base: connects a target, runs commands, records checks."""
from __future__ import annotations

import re

from ..framework.case import TestCase, TestContext
from ..framework.target_machine import TargetMachine

PROMPT = "Huawei LiteOS #"  # fallback prompt; target idle_resp takes precedence


class ShellCase(TestCase):
    """Connects a configured target, waits for its prompt, filters echo/prompt lines."""

    target_name = "ipu"
    timeout = 120

    def __init__(self, ctx: TestContext) -> None:
        super().__init__(ctx)
        self.ipu: TargetMachine | None = None

    async def setup(self) -> None:
        self.ipu = await self.ctx.target(self.target_name)
        if not self.ipu.idle_resp:
            self.ipu.set_idle_resp(PROMPT)
        if not await self.ipu.is_ready(timeout=10):
            raise RuntimeError(f"target '{self.target_name}' did not respond to ready probe")

    async def cmd(self, command: str, *, timeout: int = 30, expect_err: bool = False) -> list[str]:
        assert self.ipu is not None
        self.ctx.logger.info(f">>> {command}")
        lines = await self.ipu.run_command(command, timeout=timeout)
        body = normalize_output(lines, command, prompt=self.ipu.idle_resp)
        for line in body:
            self.ctx.logger.info(f"    {line}")
        if not expect_err and any("[ERR]" in l for l in body if not l.startswith("[ERR](expected")):
            # callers that intentionally test errors pass expect_err=True
            pass
        return body

    def check(self, name: str, passed: bool, expected=None, actual=None, detail: str = "") -> None:
        self.ctx.checks.record(name, passed, expected=expected, actual=actual, detail=detail)


def normalize_output(lines: list[str], command: str, prompt: str = PROMPT) -> list[str]:
    """Strip echoed command, prompt markers and empty lines from a shell reply."""
    out: list[str] = []
    prompt_core = prompt.strip()
    for raw in lines:
        line = raw
        while prompt and line.startswith(prompt):
            line = line[len(prompt):]
        if prompt_core and line.strip() == prompt_core:
            continue
        if line.strip() == command.strip():
            continue
        if not line.strip():
            continue
        if line.strip() == "\r":
            continue
        out.append(line.rstrip("\r"))
    # drop trailing partial prompt text
    return [line for line in out if not (prompt_core and line.strip() == prompt_core)]


def parse_int_after(lines: list[str], pattern: str) -> list[int]:
    rx = re.compile(pattern)
    vals: list[int] = []
    for line in lines:
        m = rx.search(line)
        if m:
            vals.append(int(m.group(1)))
    return vals


# Backwards-compatible alias.
IpuCase = ShellCase
