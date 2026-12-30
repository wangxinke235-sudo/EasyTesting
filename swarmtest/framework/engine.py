"""Test execution engine: runs cases, enforces timeouts, always tears down.

Options (via PlatformConfig.case_options or per-case `options` dict):
  retries:   number of additional attempts after a failed/error/timeout result
  fail_fast: stop the run after the first non-passing case (run_cases only)
  skip_run:  run setup/teardown without the case body
"""
from __future__ import annotations

import asyncio
import datetime
import json
import threading
import traceback
import uuid
from pathlib import Path
from typing import Any, Iterable, Type

from .case import CaseResult, StepLogger, TestCase, TestContext
from .checks import CheckRecorder
from .config import PlatformConfig


class _CaseCancelled(Exception):
    """Raised internally when cancel_event fires while a case is running."""


_UNSET_TIMEOUT = object()


class TestEngine:
    def __init__(self, config: PlatformConfig, run_root: Path, *,
                 cancel_event: threading.Event | None = None) -> None:
        self.config = config
        self.run_root = run_root
        self.cancel_event = cancel_event
        self.run_id = datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        self.run_dir = run_root / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.logger = StepLogger(self.run_dir / "run.log")

    async def run_case(
        self,
        case_cls: Type[TestCase],
        *,
        timeout_s: float | None | object = _UNSET_TIMEOUT,
    ) -> CaseResult:
        """Run a case; ``timeout_s`` overrides policy/case timeout (``None`` = no limit)."""
        opts = dict(self.config.case_options.get(case_cls.name, {}))
        policy = self.config.run_policy or {}
        retries = int(opts.get("retries",
                              self.config.case_options.get("retries",
                                                            policy.get("retries", 0))) or 0)
        max_attempts = max(1, retries + 1)
        result: CaseResult | None = None
        for attempt in range(1, max_attempts + 1):
            result = await self._run_case_once(case_cls, attempt, timeout_s=timeout_s)
            if result.status in ("passed", "cancelled"):
                break
            if attempt < max_attempts:
                self.logger.warn(
                    f"[{result.case_id}] {result.name} attempt {attempt}/{max_attempts} "
                    f"-> {result.status}; retrying"
                )
        assert result is not None
        return result

    async def _wait_body(self, coro: Any, timeout_s: float | None) -> None:
        task = asyncio.create_task(coro)
        cancel_task = asyncio.create_task(self._await_cancel()) if self.cancel_event is not None else None
        try:
            waiters: set[asyncio.Task[Any]] = {task}
            if cancel_task is not None:
                waiters.add(cancel_task)
            done, _ = await asyncio.wait(waiters, timeout=timeout_s,
                                         return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                task.result()
                return
            if cancel_task is not None and cancel_task in done:
                task.cancel()
                await self._consume(task)
                raise _CaseCancelled()
            task.cancel()
            await self._consume(task)
            raise asyncio.TimeoutError()
        finally:
            if cancel_task is not None and not cancel_task.done():
                cancel_task.cancel()
                await self._consume(cancel_task)

    async def _await_cancel(self) -> None:
        assert self.cancel_event is not None
        while not self.cancel_event.is_set():
            await asyncio.sleep(0.1)

    @staticmethod
    async def _consume(task: asyncio.Task[Any]) -> None:
        try:
            await task
        except BaseException:  # noqa: BLE001 - task was cancelled or already finished
            pass

    async def _run_case_once(
        self,
        case_cls: Type[TestCase],
        attempt: int = 1,
        *,
        timeout_s: float | None | object = _UNSET_TIMEOUT,
    ) -> CaseResult:
        name = case_cls.name
        title = case_cls.title or name
        case_id = datetime.datetime.now().strftime("%H%M%S")
        started = datetime.datetime.now().isoformat(timespec="seconds")
        self.logger.step(f"[{case_id}] {name} — {title}" + (f" (attempt {attempt})" if attempt > 1 else ""))
        t0 = asyncio.get_running_loop().time()
        event_mark = self.logger.snapshot()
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
        effective_timeout: float | None = None
        try:
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise _CaseCancelled()

            async def body() -> None:
                await case.setup()
                if not ctx.options.get("skip_run", False):
                    await case.run()

            if timeout_s is _UNSET_TIMEOUT:
                policy_timeout = float(self.config.run_policy.get("timeout_s", 0) or 0)
                effective_timeout = policy_timeout if policy_timeout > 0 else case_cls.timeout
            else:
                effective_timeout = timeout_s
            await self._wait_body(body(), effective_timeout)
        except _CaseCancelled:
            status = "cancelled"
            error = "case cancelled"
            self.logger.warn(error)
        except asyncio.TimeoutError:
            status = "timeout"
            error = f"case exceeded timeout {effective_timeout}s"
            self.logger.error(error)
        except Exception as exc:  # noqa: BLE001
            status = "error"
            error = f"{type(exc).__name__}: {exc}"
            self.logger.error(error, traceback=traceback.format_exc())
        finally:
            teardown_timeout = 10 if status == "cancelled" else 180
            try:
                await asyncio.wait_for(case.teardown(), timeout=teardown_timeout)
            except Exception as exc:  # noqa: BLE001
                msg = f"teardown failed: {type(exc).__name__}: {exc}"
                self.logger.error(msg, traceback=traceback.format_exc())
                if error is None:
                    status = "error"
                    error = msg
                elif status == "cancelled":
                    error = f"{error}; {msg}"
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
        case_events = [
            ev for ev in self.logger.since(event_mark)
            if ev.get("kind") in ("step", "info", "warn", "error", "pass", "fail")
        ]
        step_messages = [str(ev.get("message", "")) for ev in case_events]
        result = CaseResult(
            case_id=case_id,
            name=name,
            title=title,
            status=status,
            duration_s=duration,
            checks=checks.summary(),
            error=error,
            started_at=started,
            steps=step_messages,
            attempts=attempt,
            log_events=case_events,
        )
        self._write_case_result(result)
        return result

    def _write_case_result(self, result: CaseResult) -> None:
        """Persist a per-case JSON artifact next to the shared run log."""
        case_dir = self.run_dir / result.name
        try:
            case_dir.mkdir(parents=True, exist_ok=True)
            (case_dir / "result.json").write_text(
                json.dumps(result.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    async def run_cases(self, case_classes: Iterable[Type[TestCase]]) -> list[CaseResult]:
        results: list[CaseResult] = []
        fail_fast = bool(self.config.case_options.get("fail_fast", False))
        for cls in case_classes:
            res = await self.run_case(cls)
            results.append(res)
            if res.status == "cancelled":
                self.logger.warn(f"cancelled: stopping after {res.name}")
                break
            if fail_fast and res.status != "passed":
                self.logger.warn(f"fail_fast enabled: stopping after {res.name} -> {res.status}")
                break
        return results

    def close(self) -> None:
        self.logger.close()
