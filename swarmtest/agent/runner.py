"""Agent run orchestration: execute cases, stream reasoning events, diagnose failures."""
from __future__ import annotations

import asyncio
import datetime
import json
from pathlib import Path
from typing import Any, Type

from ..framework.case import TestCase
from ..framework.checks import CheckRecorder
from ..framework.config import PlatformConfig
from ..framework.engine import TestEngine
from ..framework.knowledge import KnowledgeBase
from ..framework.workspace_guard import (
    GuardResult, acquire_guard_lock, build_workspace_guard,
)
from .diagnose import Diagnosis, diagnose_case
from .edit_gateway import build_edit_gateway
from .llm import LlmClient, LlmConfig
from .permissions import Permission, OPERATOR_PROFILE, PermissionProfile
from .store import AgentStore, new_agent_run_id


def _diff_stats(diff: str) -> tuple[int, int]:
    additions = deletions = 0
    for line in diff.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            additions += 1
        elif line.startswith("-") and not line.startswith("---"):
            deletions += 1
    return additions, deletions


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
        patch_dir: Path | None = None,
        emit: Any = None,
        environment: dict[str, Any] | None = None,
        project: str | None = None,
        profile: PermissionProfile = OPERATOR_PROFILE,
    ) -> None:
        self.config = config
        self.profile = profile
        self.environment = environment
        self.project = project
        self.store = store
        self.run_id = run_id
        self.kb = knowledge
        self.llm = llm
        self.run_root = run_root or Path("runs") / "agent" / run_id
        self.patch_dir = Path(patch_dir) if patch_dir else self.run_root / "patches"
        self._emit = emit
        self._seq = 1
        self._cancelled = False
        self.case_results: list[dict[str, Any]] = []
        self.diagnoses: dict[str, Diagnosis] = {}
        self.patches: list[dict[str, Any]] = []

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

    def _on_edit_audit(self, entry: dict[str, Any]) -> None:
        """Record every edit attempt (allowed or denied) for prompt-injection review."""
        action = entry.get("action", "edit")
        title = ("代码修改已执行" if action == "edit" else "代码修改被拒绝")
        self.event(
            "code_edit_audit",
            f"{title}：{entry.get('path', '')}",
            f"profile={entry.get('profile', '')} step={entry.get('step_id', '')} "
            f"reason={entry.get('reason', '')}",
            entry,
        )

    def _persist_patches(self, result: GuardResult) -> list[str]:
        """Write each unified diff to disk and persist metadata in SQLite."""
        errors: list[str] = []
        if not result.patches:
            self.patches = []
            return errors
        try:
            self.patch_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            errors.append(f"create patch dir: {type(exc).__name__}: {exc}")
        persisted: list[dict[str, Any]] = []
        manifest_entries: list[dict[str, Any]] = []
        for patch in result.patches:
            meta = patch.to_dict()
            diff_text = meta.pop("diff", "") or ""
            filename = f"{patch.patch_id}.patch"
            file_path = self.patch_dir / filename
            try:
                if not self.patch_dir.is_dir():
                    raise OSError(f"patch dir unavailable: {self.patch_dir}")
                tmp = file_path.with_suffix(".patch.tmp")
                tmp.write_text(diff_text, encoding="utf-8")
                tmp.replace(file_path)
            except OSError as exc:
                errors.append(f"{filename}: {type(exc).__name__}: {exc}")
            additions, deletions = _diff_stats(diff_text)
            meta.update({
                "run_id": self.run_id,
                "patch_file": filename,
                "additions": additions,
                "deletions": deletions,
                "file_count": len(patch.files),
            })
            try:
                self.store.record_patch(self.run_id, meta)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"record {patch.patch_id}: {type(exc).__name__}: {exc}")
            persisted.append({**meta, "diff": diff_text})
            manifest_entries.append(meta)
        try:
            if self.patch_dir.is_dir():
                tmp = self.patch_dir / "manifest.json.tmp"
                tmp.write_text(json.dumps(
                    {"run_id": self.run_id, "patches": manifest_entries},
                    ensure_ascii=False, indent=1), encoding="utf-8")
                tmp.replace(self.patch_dir / "manifest.json")
        except OSError as exc:
            errors.append(f"manifest.json: {type(exc).__name__}: {exc}")
        self.patches = persisted
        return errors

    def _emit_guard_events(self, result: GuardResult, persist_errors: list[str]) -> None:
        for patch in self.patches:
            desc = ", ".join(f"{f['action']} {f['display']}" for f in patch.get("files", [])[:5])
            if len(patch.get("files", [])) > 5:
                desc += f" 等 {len(patch['files'])} 个文件"
            self.event(
                "patch_captured",
                f"捕获修改补丁：{patch.get('case_name', 'run')}",
                desc + (f"；备份 {patch.get('patch_file')}" if patch.get("patch_file") else ""),
                {
                    "patch_id": patch.get("patch_id"),
                    "case_name": patch.get("case_name"),
                    "kind": patch.get("kind"),
                    "files": patch.get("files", []),
                    "file_count": patch.get("file_count", len(patch.get("files", []))),
                    "additions": patch.get("additions", 0),
                    "deletions": patch.get("deletions", 0),
                    "patch_file": patch.get("patch_file", ""),
                    "restored": patch.get("restored", True),
                    "restore_error": patch.get("restore_error", ""),
                    "truncated": patch.get("truncated", False),
                },
            )
        for violation in result.vcs_violations:
            self.event("vcs_violation", "检测到禁止的 VCS 状态变化",
                       json.dumps(violation, ensure_ascii=False), violation)
        for err in persist_errors:
            self.event("patch_persist_error", "补丁备份落盘失败", err,
                       {"error": err})
        if result.errors or not result.restored:
            self.event("restore_error", "现场恢复存在异常",
                       "\n".join(result.errors)[:1500],
                       {"errors": result.errors, "restored_files": result.restored_files})
        self.event(
            "restore_done",
            "现场已恢复" if result.restored else "现场恢复未完全成功",
            f"已恢复 {result.restored_files} 个修改文件；补丁 {len(result.patches)} 个",
            {"restored": result.restored, "restored_files": result.restored_files,
             "patches": len(result.patches), "errors": result.errors,
             "vcs_violations": len(result.vcs_violations),
             "patch_persist_errors": persist_errors},
        )

    def _finish_guard(self, guard: Any) -> None:
        result = guard.finalize()
        persist_errors = self._persist_patches(result)
        self._emit_guard_events(result, persist_errors)

    async def run(self, case_classes: list[Type[TestCase]]) -> dict[str, Any]:
        guard = build_workspace_guard(
            self.config, project=self.project,
            snapshot_dir=self.run_root / "snapshot",
        )
        # Runs holding code-edit capability take an exclusive workspace lock;
        # read-only runs share it so they can run concurrently.
        edit_capable = (
            self.profile.allows(Permission.CASE_SCRIPT_EDIT)
            or self.profile.allows(Permission.FIRMWARE_SOURCE_EDIT)
        )
        lock = (acquire_guard_lock(guard.lock_key, exclusive=edit_capable)
                if guard.active else None)
        guard_started = False
        try:
            llm_meta = None
            if self.llm is not None and self.llm.cfg.usable:
                # audit which model was used; never record credentials
                llm_meta = {"model": self.llm.cfg.model, "tool_loop": self.llm.cfg.tool_loop}
            meta: dict[str, Any] = {
                "cases": [c.name for c in case_classes],
                "dut_id": self.config.dut_id,
                "knowledge": self.kb.summary() if self.kb else None,
                "llm": llm_meta,
                "faults": self.config.sim.get("faults") or None,
                "sim": bool((self.config.sim or {}).get("active")),
                "environment": self.environment,
                "permission_profile": self.profile.to_dict(),
                "edit_capable": edit_capable,
            }
            if self.project:
                meta["project"] = self.project
            self.store.create_run(self.run_id, meta=meta)
            self.event("run_start", f"开始执行 {len(case_classes)} 个用例",
                       f"run_id={self.run_id}")
            if guard.active:
                guard.begin()
                guard_started = True
                roots = guard.roots_summary()
                self.event("guard_snapshot", "已建立现场快照",
                           f"保护 {len(roots)} 个根路径: "
                           + ", ".join(f"{r['kind']}={r['root']}" for r in roots),
                           {"roots": roots})
                for rec in guard.stale_recoveries:
                    self.event("stale_recovery",
                               "恢复上次异常中断的运行现场",
                               "成功" if rec.get("ok") else "存在错误", rec)

            for seq, cls in enumerate(case_classes):
                if self._cancelled:
                    self.event("run_cancel", "运行已取消", "")
                    break
                await self._run_one(cls, seq)
                if guard_started:
                    guard.checkpoint(cls.name)

            passed = sum(1 for c in self.case_results if c["status"] == "passed")
            failed = [c for c in self.case_results if c["status"] != "passed"]
            verdict = "pass" if not failed and len(self.case_results) == len(case_classes) else (
                "partial" if passed else "fail"
            )
            final_analysis = self._build_final_analysis(passed, len(self.case_results), failed)
            status = "completed" if not self._cancelled else "cancelled"
            if guard_started:
                guard_started = False
                self._finish_guard(guard)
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
                "patches": self.patches,
            }
        except BaseException:
            if guard_started:
                guard_started = False
                try:
                    self._finish_guard(guard)
                except Exception:  # noqa: BLE001 - preserve original failure
                    pass
            raise
        finally:
            if guard_started:
                guard_started = False
                try:
                    self._finish_guard(guard)
                except Exception:  # noqa: BLE001
                    pass
            if lock is not None:
                lock.release()

    async def _run_one(self, cls: Type[TestCase], seq: int) -> None:
        name = cls.name
        title = getattr(cls, "title", name)
        t0 = asyncio.get_running_loop().time()
        self.event("case_start", f"开始用例 {name}", title, {"case": name, "seq": seq})
        engine = TestEngine(self.config, self.run_root)
        try:
            result = await engine.run_case(cls)
        except Exception as exc:  # noqa: BLE001
            self.event("case_error", f"用例 {name} 执行异常", f"{type(exc).__name__}: {exc}")
            self.store.upsert_case(self.run_id, name, seq, "error",
                                   round(asyncio.get_running_loop().time() - t0, 2),
                                   f"{type(exc).__name__}: {exc}", {})
            self.case_results.append({"name": name, "title": title, "status": "error",
                                      "duration_s": 0.0, "error": str(exc), "checks": {}})
            engine.close()
            return
        engine.close()

        status = result.status
        self.event(
            "case_pass" if status == "passed" else "case_fail",
            f"用例 {name} -> {status}",
            f"{result.checks.get('passed', 0)}/{result.checks.get('total', 0)} 检查点通过"
            + (f"；错误：{result.error}" if result.error else ""),
            {"case": name, "status": status, "checks": result.checks},
        )
        diagnosis_dict: dict[str, Any] | None = None
        auto_diag = bool((self.config.run_policy or {}).get("auto_diagnose", True))
        if status != "passed" and auto_diag:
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
        from ..cases import registry as case_registry
        case_registry.reload_registry(self.project)
        CASE_BY_NAME = case_registry.CASE_BY_NAME
        self.event("diagnosis_start", f"开始定位 {name}", result.error or "")

        # minimal context for the toolkit; no engine logger needed for probes
        from ..framework.case import StepLogger, TestContext
        log_path = self.run_root / name / "diagnose.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        logger = StepLogger(log_path)
        ctx = TestContext(config=self.config, case_name=name, run_dir=self.run_root,
                          logger=logger, checks=CheckRecorder())
        edit_gateway = None
        allow_edits = bool((self.config.run_policy or {}).get("allow_diagnose_edits", False))
        if allow_edits and (
                self.profile.allows(Permission.CASE_SCRIPT_EDIT)
                or self.profile.allows(Permission.FIRMWARE_SOURCE_EDIT)):
            edit_gateway = build_edit_gateway(
                self.config, profile=self.profile, project=self.project,
                audit=lambda entry: self._on_edit_audit(entry),
            )
        tool_loop = bool(self.llm and self.llm.cfg.usable and self.llm.cfg.tool_loop)
        if edit_gateway is not None and edit_gateway.available_scopes() and not tool_loop:
            self.event("edit_skipped", "定位代码修改未启用",
                       "项目已允许定位时修改代码，但当前未配置可用的 AI 工具循环（llm.tool_loop=true）")
        try:
            diag = await diagnose_case(
                result, ctx, self.kb, CASE_BY_NAME, self.llm,
                emit=lambda k, t, d="": self.event(k, t, d),
                edit_gateway=edit_gateway,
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
        if diag.edits:
            self.event("code_edit_summary",
                       f"{name} 定位期间修改了 {len(diag.edits)} 个文件",
                       "；".join(f"{e.get('action')} {e.get('display')}" for e in diag.edits[:8]),
                       {"edits": diag.edits, "restored_at_run_end": True})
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
                      environment: dict[str, Any] | None = None,
                      project: str | None = None,
                      profile: PermissionProfile = OPERATOR_PROFILE,
                      patch_dir: Path | None = None) -> AgentRunner:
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
        project=project,
        profile=profile,
        patch_dir=patch_dir,
    )
