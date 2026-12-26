"""Agent run orchestration: execute cases, stream reasoning events, diagnose failures."""
from __future__ import annotations

import asyncio
import datetime
from pathlib import Path
from typing import Any, Type

from ..framework.case import TestCase
from ..framework.checks import CheckRecorder
from ..framework.config import PlatformConfig
from ..framework.engine import TestEngine
from ..framework.knowledge import KnowledgeBase
from .access import Access, Denied
from .diagnose import Diagnosis, diagnose_case
from .llm import LlmClient, LlmConfig
from .store import AgentStore, new_agent_run_id


class AgentRunner:
    """Runs cases one by one, records events in real time, diagnoses failures.

    `emit` is an optional callback `(event_dict)` used by the web UI for live
    progress; the same events are persisted in SQLite.
    """

    def __init__(
        self,
        config: PlatformConfig,
        *,
        store: AgentStore,
        run_id: str,
        knowledge: KnowledgeBase | None = None,
        llm: LlmClient | None = None,
        run_root: Path | None = None,
        emit: Any = None,
        environment: dict[str, Any] | None = None,
    ) -> None:
        self.access: Access | None = None
        self._ticket: Access | None = None
        self.config = config
        self.environment = environment
        self.store = store
        self.run_id = run_id
        self.kb = knowledge
        self.llm = llm
        self.run_root = run_root or Path("runs") / "agent" / run_id
        self._emit = emit
        self._seq = 1
        self._cancelled = False
        self._reserved = False
        self.case_results: list[dict[str, Any]] = []
        self.diagnoses: dict[str, Diagnosis] = {}

    def cancel(self) -> None:
        self._cancelled = True

    def event(self, kind: str, title: str, detail: str = "",
              data: dict[str, Any] | None = None) -> None:
        ev = {
            "seq": self._seq,
            "ts": datetime.datetime.now().isoformat(timespec="seconds"),
            "kind": kind,
            "title": title,
            "detail": detail,
            "data": data or {},
        }
        self._seq += 1
        self.store.add_event(self.run_id, ev["seq"], kind, title, detail, data)
        if self._emit is not None:
            try:
                self._emit(ev)
            except Exception:  # noqa: BLE001
                pass

    def _authorize(self) -> Access:
        ticket = self.access
        if (not isinstance(ticket, Access) or not ticket.actor or not ticket.project
                or not ticket.environment or ticket.task != self.run_id
                or (self._reserved and ticket != self._ticket)
                or (ticket.source == "chat" and ticket.environment != "sim")):
            raise Denied("RUN_DENIED")
        ticket.require("read", "RUN_DENIED")
        ticket.require("run", "RUN_DENIED")
        return ticket

    def reserve(self, case_classes: list[Type[TestCase]]) -> None:
        """Persist source before dispatch, including simulator startup failures."""
        ticket = self._authorize()
        if self._reserved:
            return
        self._ticket = ticket
        llm_meta = None
        if self.llm is not None and self.llm.cfg.usable:
            # audit which model was used; never record credentials
            llm_meta = {"model": self.llm.cfg.model, "tool_loop": self.llm.cfg.tool_loop}
        self._case_map = {cls.name: cls for cls in case_classes}
        summary = self.kb.summary() if self.kb else None
        if summary:
            summary.pop("root", None)
            summary.pop("common_root", None)
        self.store.claim(self.run_id)
        self.store.create_run(self.run_id, meta={
            "access": ticket.metadata(),
            "cases": [c.name for c in case_classes],
            "dut_id": self.config.dut_id,
            "knowledge": summary,
            "llm": llm_meta,
            "faults": self.config.sim.get("faults") or None,
            "environment": ({"id": self.environment.get("id"), "name": self.environment.get("name"),
                             "dut": self.environment.get("dut")} if self.environment else None),
        })
        self._reserved = True

    async def run(self, case_classes: list[Type[TestCase]]) -> dict[str, Any]:
        self.reserve(case_classes)
        self.event("run_start", f"开始执行 {len(case_classes)} 个用例",
                   f"run_id={self.run_id}")

        for seq, cls in enumerate(case_classes):
            if self._cancelled:
                self.event("run_cancel", "运行已取消", "")
                break
            await self._run_one(cls, seq)

        passed = sum(1 for c in self.case_results if c["status"] == "passed")
        failed = [c for c in self.case_results if c["status"] != "passed"]
        verdict = "pass" if not failed and len(self.case_results) == len(case_classes) else (
            "partial" if passed else "fail"
        )
        final_analysis = self._build_final_analysis(passed, len(self.case_results), failed)
        status = "completed" if not self._cancelled else "cancelled"
        self.store.finish_run(self.run_id, status, verdict, final_analysis)
        self.event("run_finish", f"执行结束：{passed}/{len(self.case_results)} 通过",
                   final_analysis[:1500], {"verdict": verdict})
        return {
            "run_id": self.run_id,
            "status": status,
            "verdict": verdict,
            "passed": passed,
            "total": len(self.case_results),
            "cases": self.case_results,
            "diagnoses": {k: v.to_dict() for k, v in self.diagnoses.items()},
            "final_analysis": final_analysis,
        }

    async def _run_one(self, cls: Type[TestCase], seq: int) -> None:
        name = cls.name
        title = getattr(cls, "title", name)
        t0 = asyncio.get_running_loop().time()
        self.event("case_start", f"开始用例 {name}", title, {"case": name, "seq": seq})
        engine = None
        try:
            ticket = self._authorize()
            if ticket.source == "chat":
                from .sandbox import chat_case
                opts = self.config.case_options
                retries = opts.get(name, {}).get("retries", opts.get("retries", 0))
                result = await asyncio.to_thread(chat_case, cls, ticket, retries, lambda: self._cancelled)
            else:
                engine = TestEngine(self.config, self.run_root)
                result = await engine.run_case(cls)
        except Exception as exc:  # noqa: BLE001
            self.event("case_error", f"用例 {name} 执行异常", f"{type(exc).__name__}: {exc}")
            self.store.upsert_case(self.run_id, name, seq, "error",
                                   round(asyncio.get_running_loop().time() - t0, 2),
                                   f"{type(exc).__name__}: {exc}", {})
            self.case_results.append({"name": name, "title": title, "status": "error",
                                      "duration_s": 0.0, "error": str(exc), "checks": {}})
            return
        finally:
            if engine:
                engine.close()

        status = result.status
        self.event(
            "case_pass" if status == "passed" else "case_fail",
            f"用例 {name} -> {status}",
            f"{result.checks.get('passed', 0)}/{result.checks.get('total', 0)} 检查点通过"
            + (f"；错误：{result.error}" if result.error else ""),
            {"case": name, "status": status, "checks": result.checks, "attempts": result.attempts},
        )
        diagnosis_dict: dict[str, Any] | None = None
        if status != "passed":
            diagnosis_dict = await self._diagnose(cls, result, name)

        case_entry = {
            "name": name,
            "title": title,
            "status": status,
            "duration_s": result.duration_s,
            "error": result.error,
            "checks": result.checks,
            "diagnosis": diagnosis_dict,
            "log_events": result.log_events,
        }
        self.case_results.append(case_entry)
        self.store.upsert_case(self.run_id, name, seq, status, result.duration_s,
                               result.error, result.checks, diagnosis_dict,
                               logs=result.log_events)

    async def _diagnose(self, cls: Type[TestCase], result: Any, name: str) -> dict[str, Any]:
        self._authorize()
        CASE_BY_NAME = self._case_map
        self.event("diagnosis_start", f"开始定位 {name}", result.error or "")

        # minimal context for the toolkit; no engine logger needed for probes
        from ..framework.case import StepLogger, TestContext
        log_path = self.run_root / name / "diagnose.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        logger = StepLogger(log_path)
        ctx = TestContext(config=self.config, case_name=name, run_dir=self.run_root,
                          logger=logger, checks=CheckRecorder())
        try:
            diag = await diagnose_case(
                result, ctx, self.kb, CASE_BY_NAME, self.llm,
                emit=lambda k, t, d="": self.event(k, t, d),
            )
        finally:
            try:
                await ctx.close_targets()
            except Exception:
                pass
            logger.close()
        self.diagnoses[name] = diag
        self.event("diagnosis_result", f"{name} 定位结论", diag.analysis[:1500],
                   diag.to_dict())
        return diag.to_dict()

    def _build_final_analysis(self, passed: int, total: int, failed: list[dict[str, Any]]) -> str:
        if total == 0:
            return "未执行任何用例。"
        if not failed:
            return f"全部 {total} 个用例执行成功。"
        lines = [f"执行 {total} 个用例，{passed} 通过，{len(failed)} 失败。"]
        for c in failed:
            d = c.get("diagnosis") or {}
            root = d.get("root_cause") or c.get("error") or "未知原因"
            lines.append(f"- {c['name']}（{c['status']}）：{root}")
            for h in (d.get("hypotheses") or [])[:2]:
                lines.append(f"  · {h.get('cause', '')}；建议：{h.get('suggestion', '')}")
        return "\n".join(lines)


def make_agent_runner(config: PlatformConfig, *, store: AgentStore,
                      run_id: str | None = None,
                      knowledge_dir: str | Path | None = None,
                      emit: Any = None,
                      environment: dict[str, Any] | None = None) -> AgentRunner:
    kb = None
    if knowledge_dir:
        try:
            kb = KnowledgeBase.load_layered(knowledge_dir)
        except FileNotFoundError:
            kb = None
    llm_cfg = LlmConfig.from_dict(config.llm)
    llm = LlmClient(llm_cfg) if llm_cfg.usable else None
    return AgentRunner(
        config,
        store=store,
        run_id=run_id or new_agent_run_id(),
        knowledge=kb,
        llm=llm,
        emit=emit,
        environment=environment,
    )
