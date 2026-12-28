"""Test case base class and execution context."""
from __future__ import annotations

import asyncio
import datetime
import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Type

from .checks import CheckRecorder
from .config import PlatformConfig, TargetConfig
from .target_machine import TargetMachine, create_target


class StepLogger:
    """Unified step + message logger for a single test run."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = file_path
        self.file_path.parent.mkdir(parents=True, exist_ok=True)
        self._events: list[dict[str, Any]] = []
        self._fp = self.file_path.open("a", encoding="utf-8")
        self._t0 = time.time()

    def event(self, level: str, kind: str, message: str, **extra: Any) -> None:
        ev = {
            "ts": datetime.datetime.now().isoformat(timespec="milliseconds"),
            "elapsed": round(time.time() - self._t0, 3),
            "level": level,
            "kind": kind,
            "message": message,
        }
        ev.update(extra)
        self._events.append(ev)
        self._fp.write(json.dumps(ev, ensure_ascii=False) + "\n")
        self._fp.flush()
        prefix = {"step": "==>", "info": "   ", "warn": "WARN", "error": "ERR", "pass": "PASS", "fail": "FAIL"}
        print(f"{prefix.get(kind, '   ')} {message}")

    def step(self, message: str) -> None:
        self.event("info", "step", message)
    def snapshot(self) -> int:
        """Return the current event count for per-case step slicing."""
        return len(self._events)

    def since(self, index: int) -> list[dict[str, Any]]:
        """Return events recorded after `index`."""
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
    """Per-case runtime context: config, targets, checks, logs."""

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

    async def target(self, name: str, target_cls: Type[TargetMachine] | None = None) -> TargetMachine:
        """Connect (once per run) to a configured target and optionally wrap it.

        Target aliases (e.g. ``ap`` <-> ``cpu``) share one connection/cache entry
        keyed by the resolved configured target name.
        """
        key = self.config.resolve_target_name(name)
        if key in self._targets:
            return self._targets[key]
        lock = self._target_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key in self._targets:
                return self._targets[key]
            base_cfg: TargetConfig = self.config.target(name)
            cfg = TargetConfig(
                name=base_cfg.name,
                conn=dict(base_cfg.conn),
                idle_resp=base_cfg.idle_resp,
                log_prefix=str(self.log_dir()),
                send_chunk_size=base_cfg.send_chunk_size,
                send_chunk_delay=base_cfg.send_chunk_delay,
                post_send_delay=base_cfg.post_send_delay,
                read_timeout=base_cfg.read_timeout,
                hang_timeout=base_cfg.hang_timeout,
            )
            tm = await create_target(cfg)
            if target_cls is not None and target_cls is not TargetMachine:
                tm = target_cls.from_parent(tm)  # type: ignore[attr-defined]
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
    """Base class for all test cases.

    Subclasses implement async setup/run/teardown. `run` records checks via
    `self.ctx.checks`; a case passes when no check failed and no exception escaped.
    """

    name: str = "unnamed"
    title: str = ""
    description: str = ""
    category: str = ""   # hierarchical grouping path, e.g. "能效/原型验证/DPM"
    product: str = "1650L_1920"
    tags: tuple[str, ...] = ()
    timeout: int = 600
    # Case detail metadata (shown on the Web case detail page)
    form_id: str = ""                         # case-form row id, e.g. DPM_001
    b_version: str = ""                       # B version label, e.g. B300 / B500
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


@dataclass
class CaseResult:
    case_id: str
    name: str
    title: str
    status: str  # passed / failed / error / skipped / timeout
    duration_s: float
    checks: dict[str, Any]
    error: Optional[str] = None
    steps: list[str] = field(default_factory=list)
    started_at: str = ""
    attempts: int = 1
    log_events: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "name": self.name,
            "title": self.title,
            "status": self.status,
            "duration_s": self.duration_s,
            "checks": self.checks,
            "error": self.error,
            "started_at": self.started_at,
            "attempts": self.attempts,
            "steps": self.steps,
            "log_events": self.log_events,
        }
