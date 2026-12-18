"""Test execution engine: runs cases, enforces timeouts, always tears down."""
from __future__ import annotations

import asyncio
import datetime
import traceback
import uuid
from pathlib import Path
from typing import Any, Iterable, Type

from .case import CaseResult, StepLogger, TestCase, TestContext
from .checks import CheckRecorder
from .config import PlatformConfig


class TestEngine:
    def __init__(self, config: PlatformConfig, run_root: Path) -> None:
        self.config = config
        self.run_root = run_root
        self.run_id = datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        self.run_dir = run_root / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.logger = StepLogger(self.run_dir / "run.log")

    async def run_case(self, case_cls: Type[TestCase]) -> CaseResult:
        name = case_cls.name
        title = case_cls.title or name
        case_id = datetime.datetime.now().strftime("%H%M%S")
        started = datetime.datetime.now().isoformat(timespec="seconds")
        self.logger.step(f"[{case_id}] {name} — {title}")
        t0 = asyncio.get_running_loop().time()
        checks = CheckRecorder()
        ctx = TestContext(
            config=self.config,
            case_name=name,
            run_dir=self.run_dir,
            logger=self.logger,
            checks=checks,
            options=dict(self.config.case_options.get(name, {})),
        )
        case = case_cls(ctx)
        status = "passed"
        error: str | None = None
        try:
            async def body() -> None:
                await case.setup()
                if not ctx.options.get("skip_run", False):
                    await case.run()

            await asyncio.wait_for(body(), timeout=case_cls.timeout)
        except asyncio.TimeoutError:
            status = "timeout"
            error = f"case exceeded timeout {case_cls.timeout}s"
            self.logger.error(error)
        except Exception as exc:  # noqa: BLE001
            status = "error"
            error = f"{type(exc).__name__}: {exc}"
            self.logger.error(error, traceback=traceback.format_exc())
        finally:
            try:
                await asyncio.wait_for(case.teardown(), timeout=180)
            except Exception as exc:  # noqa: BLE001
                msg = f"teardown failed: {type(exc).__name__}: {exc}"
                self.logger.error(msg, traceback=traceback.format_exc())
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
        self.logger.event(
            "info" if status == "passed" else "error",
            "pass" if status == "passed" else "fail",
            f"[{case_id}] {name} -> {status} ({duration}s, "
            f"{sum(1 for r in checks.results if r.passed)}/{len(checks.results)} checks passed)",
        )
        return CaseResult(
            case_id=case_id,
            name=name,
            title=title,
            status=status,
            duration_s=duration,
            checks=checks.summary(),
            error=error,
            started_at=started,
        )

    async def run_cases(self, case_classes: Iterable[Type[TestCase]]) -> list[CaseResult]:
        results: list[CaseResult] = []
        for cls in case_classes:
            results.append(await self.run_case(cls))
        return results

    def close(self) -> None:
        self.logger.close()
