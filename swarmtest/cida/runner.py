"""Execute one CIDA task block with SwarmTest cases and persist to AgentStore."""
from __future__ import annotations

import asyncio
import copy
import datetime
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Type

from ..agent.store import AgentStore, new_agent_run_id
from ..framework.case import TestCase
from ..framework.config import PlatformConfig
from ..framework.engine import TestEngine
from ..framework.environment import Environment, EnvironmentStore
from ..framework.project import CaseRegistry, default_config, load_project
from ..framework.runtime_env import prepare_sim
from .protocol import (
    CidaTask, CidaTestCase, build_result_item, clip_text, map_case_status,
)
from .speculate import (
    Speculation, speculate_not_found, speculate_result, speculate_setup_error,
    speculate_stop,
)

logger = logging.getLogger("swarmtest.cida.runner")

DEFAULT_SCRIPT_MAX_RUNTIME = 0.0  # 0/negative = no per-case runtime limit (legacy intent)


def normalize_script_max_runtime(value: Any) -> float:
    """Normalize hutafagent-style ``script_max_runtime`` (seconds; <=0 = unlimited)."""
    if value is None or value == "":
        return DEFAULT_SCRIPT_MAX_RUNTIME
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        logger.warning("invalid CIDA script_max_runtime=%r; treating as unlimited", value)
        return DEFAULT_SCRIPT_MAX_RUNTIME
    return seconds if seconds > 0 else DEFAULT_SCRIPT_MAX_RUNTIME


@dataclass
class CidaCaseOutcome:
    tc: CidaTestCase
    db_case_name: str
    swarmtest_case: str
    status: str
    db_status: str
    cida_code: str
    begin_ms: int
    end_ms: int
    duration_s: float
    error_reason: str
    failure_cause: str
    detail_info: str
    diagnosis: dict[str, Any] | None
    result: dict[str, Any]
    matched_by: str = ""
    uploaded: bool = False
    run_id: str = ""


@dataclass
class CidaTaskOutcome:
    run_id: str
    task: CidaTask
    project: str
    cases: list[CidaCaseOutcome] = field(default_factory=list)
    status: str = "completed"
    verdict: str = "fail"
    final_analysis: str = ""
    complete_result: str = "complete"
    complete_reason: str = ""
    setup_error: str = ""
    stopped: bool = False
    used_names: dict[str, int] = field(default_factory=dict, repr=False)

    @property
    def passed(self) -> int:
        return sum(1 for case in self.cases if case.status == "passed")


@dataclass
class _Runtime:
    project_name: str = ""
    config: PlatformConfig | None = None
    registry: CaseRegistry | None = None
    environment: dict[str, Any] | None = None
    aliases: dict[str, str] = field(default_factory=dict)
    script_max_runtime: float = DEFAULT_SCRIPT_MAX_RUNTIME
    error: str = ""


def resolve_case(
    tc: CidaTestCase,
    registry: CaseRegistry,
    aliases: dict[str, str] | None = None,
) -> tuple[Type[TestCase] | None, str, str]:
    """Match a CIDA testcase to a SwarmTest case.

    Order: explicit alias -> number/realNumber/name vs case name -> CIDA name
    vs case title. Returns ``(case_cls, matched_by, failure_detail)``.
    """
    lower_names: dict[str, Type[TestCase]] = {}
    titles: dict[str, list[Type[TestCase]]] = {}
    for cls in registry.cases:
        lower_names[cls.name.strip().lower()] = cls
        title = (getattr(cls, "title", "") or "").strip().lower()
        if title:
            titles.setdefault(title, []).append(cls)

    alias_exact = {str(k): str(v) for k, v in (aliases or {}).items() if k and v}
    alias_lower = {str(k).strip().lower(): str(v) for k, v in alias_exact.items()}
    candidates = [str(tc.number or ""), str(tc.real_number or ""), str(tc.name or "")]
    for key in candidates:
        target: str | None = None
        if key and key in alias_exact:
            target = alias_exact[key]
        elif key.strip() and key.strip().lower() in alias_lower:
            target = alias_lower[key.strip().lower()]
        if target is None:
            continue
        cls = lower_names.get(target.strip().lower())
        if cls is not None:
            return cls, "alias", ""
        title_matches = titles.get(target.strip().lower(), [])
        if len(title_matches) == 1:
            return title_matches[0], "alias_title", ""
        return None, "", f"alias {key!r} -> {target!r} 未匹配到唯一用例"

    for key in candidates:
        cleaned = key.strip().lower()
        if cleaned and cleaned in lower_names:
            return lower_names[cleaned], "name", ""

    title_key = str(tc.name or "").strip().lower()
    if title_key:
        matches = titles.get(title_key, [])
        if len(matches) == 1:
            return matches[0], "title", ""
        if len(matches) > 1:
            names = ", ".join(c.name for c in matches[:6])
            return None, "", f"标题 {tc.name!r} 匹配多个用例: {names}"

    return None, "", "无同名或同标题用例"


class CidaTaskRunner:
    def __init__(
        self,
        *,
        store: AgentStore,
        project: str | None = None,
        config_path: Path | None = None,
        environment_id: str | None = None,
        force_sim: bool = False,
        case_aliases: dict[str, str] | None = None,
        script_max_runtime: float | None = None,
        run_root: Path | None = None,
    ) -> None:
        self.store = store
        self.project = project
        self.config_path = Path(config_path) if config_path else None
        self.environment_id = environment_id
        self.force_sim = bool(force_sim)
        self.case_aliases = dict(case_aliases or {})
        self.script_max_runtime = (
            normalize_script_max_runtime(script_max_runtime)
            if script_max_runtime is not None else None
        )
        self.run_root_base = Path(run_root) if run_root else Path("runs") / "cida"
        self._seq = 1
        self.stop_event: Any = None

    def _select_environment(self, task: CidaTask, store: EnvironmentStore) -> Environment | None:
        if self.environment_id:
            env = store.get(self.environment_id)
            if env is None:
                raise ValueError(f"environment not found: {self.environment_id}")
            return env
        if task.env_id:
            env = store.get(task.env_id)
            if env is not None:
                return env
        if task.env_name:
            for env in store.list():
                if env.name == task.env_name or env.id == task.env_name:
                    return env
        if task.env_dut_id:
            for env in store.list():
                if str(env.dut.get("dut_id") or "") == task.env_dut_id:
                    return env
        return store.active()

    def _load_runtime(self, task: CidaTask) -> _Runtime:
        project_name = self.project or ""
        try:
            project = load_project(self.project)
            project_name = project.name
        except Exception as exc:  # noqa: BLE001
            return _Runtime(
                project_name=project_name,
                error=f"加载 SwarmTest 工程失败：{type(exc).__name__}: {exc}",
            )
        try:
            if self.config_path is not None:
                base_cfg = PlatformConfig.load(self.config_path)
            elif project.config_path is not None:
                base_cfg = PlatformConfig.load(project.config_path)
            else:
                base_cfg = default_config(project)
            env_store = EnvironmentStore(project.root, project.name)
            env = self._select_environment(task, env_store)
            cfg = (env_store.overlay_config(base_cfg, env) if env is not None
                   else copy.deepcopy(base_cfg))
            registry = project.load_cases()

            raw_cfg = project.load_config_dict()
            cida_cfg = raw_cfg.get("cida") if isinstance(raw_cfg.get("cida"), dict) else {}
            aliases: dict[str, str] = {}
            raw_aliases = cida_cfg.get("case_aliases")
            if isinstance(raw_aliases, dict):
                aliases.update({str(k): str(v) for k, v in raw_aliases.items() if k and v})
            aliases.update({str(k): str(v) for k, v in self.case_aliases.items() if k and v})
            script_max_runtime = (
                self.script_max_runtime
                if self.script_max_runtime is not None
                else normalize_script_max_runtime(
                    cida_cfg.get("script_max_runtime", DEFAULT_SCRIPT_MAX_RUNTIME)
                )
            )

            env_summary: dict[str, Any] | None = None
            if env is not None:
                env_summary = {
                    "id": env.id,
                    "name": env.name,
                    "dut_id": str(env.dut.get("dut_id") or ""),
                    "sim_configured": bool((env.sim or {}).get("autostart")),
                }
            return _Runtime(
                project_name=project.name,
                config=cfg,
                registry=registry,
                environment=env_summary,
                aliases=aliases,
                script_max_runtime=script_max_runtime,
            )
        except Exception as exc:  # noqa: BLE001
            return _Runtime(
                project_name=project_name,
                error=f"加载工程配置/环境/用例失败：{type(exc).__name__}: {exc}",
            )

    def _event(self, run_id: str, kind: str, title: str, detail: str = "",
               data: dict[str, Any] | None = None) -> None:
        seq = self._seq
        self._seq += 1
        self.store.add_event(run_id, seq, kind, title, detail, data or {})

    def _build_meta(
        self,
        task: CidaTask,
        runtime: _Runtime,
        resolutions: list[tuple[Type[TestCase] | None, str, str]],
    ) -> dict[str, Any]:
        cases_meta: list[dict[str, Any]] = []
        for tc, (cls, matched_by, detail) in zip(task.testcases, resolutions):
            item = tc.to_safe_dict()
            item["swarmtest_case"] = cls.name if cls is not None else ""
            item["match"] = matched_by or ("none" if cls is None else "")
            if detail:
                item["resolution_detail"] = clip_text(detail, 300)
            cases_meta.append(item)
        summary = task.to_safe_summary()
        summary.pop("testcases", None)
        meta: dict[str, Any] = {
            "source": "cida",
            "project": runtime.project_name,
            "dut_id": runtime.config.dut_id if runtime.config is not None else task.env_dut_id,
            "environment": runtime.environment,
            "sim": {
                "configured": bool((runtime.config.sim or {}).get("autostart"))
                if runtime.config is not None else False,
                "forced": self.force_sim,
            },
            "task": summary,
            "cases": cases_meta,
            "script_max_runtime_s": runtime.script_max_runtime,
        }
        if runtime.error:
            meta["setup_error"] = clip_text(runtime.error, 500)
        return meta

    @staticmethod
    def _unique_name(outcome: CidaTaskOutcome, base: str) -> str:
        name = (base or "").strip() or "unknown"
        count = outcome.used_names.get(name, 0) + 1
        outcome.used_names[name] = count
        return name if count == 1 else f"{name}#{count}"

    def _make_outcome(
        self,
        *,
        tc: CidaTestCase,
        db_case_name: str,
        swarmtest_case: str,
        status: str,
        begin_ms: int,
        end_ms: int,
        duration_s: float,
        speculation: Speculation,
        matched_by: str = "",
    ) -> CidaCaseOutcome:
        code = map_case_status(status)
        diagnosis = (None if speculation.empty
                     else speculation.to_diagnosis(case_name=db_case_name, tc=tc, status=status))
        result = build_result_item(
            tc,
            code=code,
            begin_ms=begin_ms,
            end_ms=end_ms,
            error_reason=speculation.error_reason,
            failure_cause=speculation.failure_cause,
            detail_info=speculation.detail_info,
        )
        db_status = "error" if status in ("blocked", "unknown") else status
        return CidaCaseOutcome(
            tc=tc,
            db_case_name=db_case_name,
            swarmtest_case=swarmtest_case,
            status=status,
            db_status=db_status,
            cida_code=code,
            begin_ms=begin_ms,
            end_ms=end_ms,
            duration_s=round(float(duration_s), 2),
            error_reason=speculation.error_reason,
            failure_cause=speculation.failure_cause,
            detail_info=speculation.detail_info,
            diagnosis=diagnosis,
            result=result,
            matched_by=matched_by,
        )

    def _persist_case(
        self,
        outcome: CidaTaskOutcome,
        seq: int,
        item: CidaCaseOutcome,
        *,
        checks: dict[str, Any] | None = None,
        log_events: list[dict[str, Any]] | None = None,
        on_result: Callable[[CidaCaseOutcome], Any] | None = None,
    ) -> None:
        item.run_id = outcome.run_id
        logs = log_events
        if logs is None:
            if item.status == "passed":
                logs = []
            else:
                logs = [{
                    "ts": datetime.datetime.now().isoformat(timespec="seconds"),
                    "level": "error",
                    "kind": "error",
                    "message": item.failure_cause or item.error_reason,
                }]
        self.store.upsert_case(
            outcome.run_id,
            item.db_case_name,
            seq,
            item.db_status,
            item.duration_s,
            item.error_reason if item.status != "passed" else None,
            checks or {},
            item.diagnosis,
            logs=logs,
        )
        if item.status == "passed":
            self._event(
                outcome.run_id,
                "case_pass",
                f"用例 {item.db_case_name} -> passed",
                f"{item.duration_s:.2f}s",
                {"case": item.db_case_name, "status": item.status,
                 "cid_number": item.tc.number, "cid_name": item.tc.name},
            )
        else:
            self._event(
                outcome.run_id,
                "case_fail",
                f"用例 {item.db_case_name} -> {item.status}",
                item.failure_cause or item.error_reason,
                {"case": item.db_case_name, "status": item.status,
                 "cid_number": item.tc.number, "cid_name": item.tc.name},
            )
            if item.diagnosis is not None:
                self._event(
                    outcome.run_id,
                    "diagnosis_result",
                    f"{item.db_case_name} 初步推测结论",
                    item.failure_cause or item.error_reason,
                    item.diagnosis,
                )
        if on_result is not None:
            try:
                on_result(item)
            except Exception:  # noqa: BLE001
                logger.exception("CIDA result callback failed for %s", item.db_case_name)

    def _append_unrun(
        self,
        outcome: CidaTaskOutcome,
        resolutions: list[tuple[Type[TestCase] | None, str, str]],
        start_index: int,
        *,
        mode: str,
        reason: str = "",
        on_result: Callable[[CidaCaseOutcome], Any] | None = None,
    ) -> None:
        now_ms = int(time.time() * 1000)
        for seq in range(start_index, len(outcome.task.testcases)):
            tc = outcome.task.testcases[seq]
            cls = resolutions[seq][0] if seq < len(resolutions) else None
            base = cls.name if cls is not None else (tc.number or tc.name or f"tc_{seq + 1}")
            db_name = self._unique_name(outcome, base)
            if mode == "stop":
                status = "cancelled"
                spec = speculate_stop(tc=tc, case_name=db_name, started=False)
                outcome.stopped = True
            else:
                status = "blocked"
                spec = speculate_setup_error(tc=tc, case_name=db_name, reason=reason)
            item = self._make_outcome(
                tc=tc,
                db_case_name=db_name,
                swarmtest_case=cls.name if cls is not None else "",
                status=status,
                begin_ms=now_ms,
                end_ms=now_ms,
                duration_s=0.0,
                speculation=spec,
                matched_by=(resolutions[seq][1] if seq < len(resolutions) else ""),
            )
            self._persist_case(outcome, seq, item, on_result=on_result)
            outcome.cases.append(item)

    async def _run_cases(
        self,
        task: CidaTask,
        runtime: _Runtime,
        resolutions: list[tuple[Type[TestCase] | None, str, str]],
        outcome: CidaTaskOutcome,
        on_result: Callable[[CidaCaseOutcome], Any] | None,
    ) -> None:
        task_run_dir = self.run_root_base / outcome.run_id
        policy_timeout = 0.0
        if runtime.config is not None:
            policy_timeout = float((runtime.config.run_policy or {}).get("timeout_s", 0) or 0)
        if runtime.script_max_runtime > 0:
            case_timeout: float | None = runtime.script_max_runtime
        elif policy_timeout > 0:
            case_timeout = policy_timeout
        else:
            case_timeout = None  # CIDA default: no per-case runtime limit
        for seq, (tc, resolution) in enumerate(zip(task.testcases, resolutions)):
            cls, matched_by, resolution_detail = resolution
            if self.stop_event is not None and self.stop_event.is_set():
                outcome.stopped = True
                db_name = self._unique_name(
                    outcome, cls.name if cls is not None else (tc.number or tc.name or f"tc_{seq + 1}")
                )
                spec = speculate_stop(tc=tc, case_name=db_name, started=False)
                now_ms = int(time.time() * 1000)
                item = self._make_outcome(
                    tc=tc, db_case_name=db_name,
                    swarmtest_case=cls.name if cls is not None else "",
                    status="cancelled", begin_ms=now_ms, end_ms=now_ms, duration_s=0.0,
                    speculation=spec, matched_by=matched_by,
                )
                self._persist_case(outcome, seq, item, on_result=on_result)
                outcome.cases.append(item)
                continue

            if cls is None:
                db_name = self._unique_name(outcome, tc.number or tc.name or f"tc_{seq + 1}")
                spec = speculate_not_found(
                    tc=tc, case_name=db_name, project=runtime.project_name,
                    detail=resolution_detail,
                )
                now_ms = int(time.time() * 1000)
                item = self._make_outcome(
                    tc=tc, db_case_name=db_name, swarmtest_case="",
                    status="unknown", begin_ms=now_ms, end_ms=now_ms, duration_s=0.0,
                    speculation=spec,
                )
                self._persist_case(outcome, seq, item, on_result=on_result)
                outcome.cases.append(item)
                continue

            db_name = self._unique_name(outcome, cls.name)
            title = getattr(cls, "title", "") or cls.name
            self._event(
                outcome.run_id,
                "case_start",
                f"开始用例 {db_name}",
                f"CIDA number={tc.number or '-'}, name={tc.name or '-'}；{title}",
                {"case": db_name, "cid_number": tc.number, "cid_name": tc.name,
                 "tcid": tc.tcid, "seq": seq},
            )
            begin_ms = int(time.time() * 1000)
            t0 = time.monotonic()
            assert runtime.config is not None
            engine = TestEngine(runtime.config, task_run_dir, cancel_event=self.stop_event)
            try:
                result = await engine.run_case(cls, timeout_s=case_timeout)
                end_ms = int(time.time() * 1000)
                status = result.status
                duration = float(result.duration_s or 0.0)
                checks = result.checks
                log_events = result.log_events
                spec = speculate_result(
                    tc=tc, case_name=db_name, status=status, duration_s=duration,
                    error=result.error, checks=checks, log_events=log_events,
                )
            except Exception as exc:  # noqa: BLE001
                end_ms = int(time.time() * 1000)
                duration = round(time.monotonic() - t0, 2)
                status = "error"
                error = f"{type(exc).__name__}: {exc}"
                checks = {}
                log_events = [{
                    "ts": datetime.datetime.now().isoformat(timespec="seconds"),
                    "level": "error", "kind": "error", "message": error,
                }]
                spec = speculate_result(
                    tc=tc, case_name=db_name, status=status, duration_s=duration,
                    error=error, checks=checks, log_events=log_events,
                )
            finally:
                engine.close()

            if status == "cancelled":
                outcome.stopped = True
            item = self._make_outcome(
                tc=tc, db_case_name=db_name, swarmtest_case=cls.name, status=status,
                begin_ms=begin_ms, end_ms=end_ms, duration_s=duration,
                speculation=spec, matched_by=matched_by,
            )
            self._persist_case(
                outcome, seq, item, checks=checks, log_events=log_events, on_result=on_result,
            )
            outcome.cases.append(item)

    def _build_final_analysis(self, outcome: CidaTaskOutcome) -> str:
        total = len(outcome.cases)
        passed = outcome.passed
        if outcome.setup_error and total == 0:
            return clip_text(f"任务准备失败：{outcome.setup_error}", 4000)
        if total == 0:
            return "未执行任何用例。"
        if passed == total:
            return f"全部 {total} 个用例执行成功。"
        lines = [f"执行 {total} 个用例，{passed} 通过，{total - passed} 未通过/未执行。"]
        if outcome.setup_error:
            lines.append(f"任务准备/执行异常：{outcome.setup_error}")
        for item in outcome.cases:
            if item.status == "passed":
                continue
            lines.append(
                f"- {item.db_case_name}（{item.status}）："
                f"{item.failure_cause or item.error_reason}"
            )
        return clip_text("\n".join(lines), 4000)

    async def execute(
        self,
        task: CidaTask,
        *,
        on_result: Callable[[CidaCaseOutcome], Any] | None = None,
        stop_event: Any = None,
    ) -> CidaTaskOutcome:
        self._seq = 1
        self.stop_event = stop_event
        run_id = new_agent_run_id("cida")
        outcome = CidaTaskOutcome(run_id=run_id, task=task, project="")
        (self.run_root_base / run_id).mkdir(parents=True, exist_ok=True)

        runtime = self._load_runtime(task)
        outcome.project = runtime.project_name
        resolutions: list[tuple[Type[TestCase] | None, str, str]]
        if runtime.error or runtime.registry is None:
            resolutions = [(None, "", "") for _ in task.testcases]
        else:
            resolutions = [
                resolve_case(tc, runtime.registry, runtime.aliases) for tc in task.testcases
            ]

        meta = self._build_meta(task, runtime, resolutions)
        self.store.create_run(run_id, meta=meta)
        self._event(
            run_id,
            "run_start",
            f"CIDA 任务 {task.task_id}",
            f"{len(task.testcases)} 个用例；project={runtime.project_name or '-'}",
            {"task_id": task.task_id, "task_name": task.task_name,
             "project": runtime.project_name,
             "environment": (runtime.environment or {}).get("id", "")},
        )

        setup_error = runtime.error
        sim: Any = None
        try:
            if setup_error:
                self._append_unrun(
                    outcome, resolutions, 0, mode="setup", reason=setup_error,
                    on_result=on_result,
                )
            elif stop_event is not None and stop_event.is_set():
                self._append_unrun(
                    outcome, resolutions, 0, mode="stop", on_result=on_result,
                )
            else:
                try:
                    assert runtime.config is not None
                    sim = await prepare_sim(runtime.config, force_sim=self.force_sim)
                except Exception as exc:  # noqa: BLE001
                    setup_error = f"启动模拟器/环境失败：{type(exc).__name__}: {exc}"
                if setup_error:
                    self._append_unrun(
                        outcome, resolutions, 0, mode="setup", reason=setup_error,
                        on_result=on_result,
                    )
                else:
                    try:
                        await self._run_cases(task, runtime, resolutions, outcome, on_result)
                    except Exception as exc:  # noqa: BLE001
                        logger.exception("CIDA task %s execution aborted", task.task_id)
                        setup_error = f"执行过程中出现未处理异常：{type(exc).__name__}: {exc}"
                        try:
                            self._append_unrun(
                                outcome, resolutions, len(outcome.cases), mode="setup",
                                reason=setup_error, on_result=on_result,
                            )
                        except Exception:  # noqa: BLE001
                            logger.exception("failed to record blocked outcomes for task %s", task.task_id)
        finally:
            if sim is not None:
                try:
                    await sim.stop()
                except Exception:  # noqa: BLE001
                    logger.warning("failed to stop simulator after CIDA task %s", task.task_id)

        total = len(outcome.cases)
        passed = outcome.passed
        if total == 0:
            verdict = "fail" if setup_error else "pass"
        elif passed == total:
            verdict = "pass"
        elif passed:
            verdict = "partial"
        else:
            verdict = "fail"
        if setup_error:
            run_status = "failed"
        elif outcome.stopped:
            run_status = "cancelled"
        else:
            run_status = "completed"
        outcome.verdict = verdict
        outcome.status = run_status
        outcome.setup_error = setup_error or ""
        outcome.final_analysis = self._build_final_analysis(outcome)
        if setup_error:
            outcome.complete_result = "error"
            outcome.complete_reason = clip_text(
                f"Run task error. Error message: {setup_error}", 1000
            )
        elif outcome.stopped:
            outcome.complete_result = "complete"
            outcome.complete_reason = "Receive stop"
        else:
            outcome.complete_result = "complete"
            outcome.complete_reason = ""
        self.store.finish_run(run_id, run_status, verdict, outcome.final_analysis)
        if setup_error:
            title = "任务执行失败"
        elif outcome.stopped:
            title = f"任务被停止：{passed}/{total} 通过"
        else:
            title = f"执行结束：{passed}/{total} 通过"
        self._event(
            run_id,
            "run_finish",
            title,
            outcome.final_analysis[:1500],
            {"verdict": verdict, "status": run_status, "passed": passed, "total": total,
             "complete_result": outcome.complete_result},
        )
        return outcome
