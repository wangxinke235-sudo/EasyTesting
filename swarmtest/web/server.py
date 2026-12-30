"""Web workbench server (stdlib only): REST + SSE + single-page UI.

Endpoints:
  GET  /                          -> UI (web/static/index.html)
  GET  /api/health
  GET  /api/cases                 -> registered cases
  GET  /api/knowledge/summary
  GET  /api/knowledge/search?q=
  GET  /api/agent/runs            -> run list
  GET  /api/agent/runs/<id>       -> run + cases + events (cases include log events)
  GET  /api/agent/runs/<id>/cases/<name>/logs -> plain-text case log
  GET  /api/agent/runs/<id>/stream-> SSE of events (polling store)
  POST /api/agent/run             -> {"cases": [...]?, "sim": bool?} start background run
  POST /api/agent/runs/<id>/cancel
  GET  /api/chat                  -> chat history
  POST /api/chat                  -> {"message": "..."} natural-language command
  POST /api/chat/clear
  GET  /api/knowledge/files|file|download, POST /api/knowledge/file|upload|delete
"""
from __future__ import annotations

import asyncio
import errno
import json
import io
import mimetypes
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from ..agent.permissions import (
    CHAT_PROFILE, KNOWLEDGE_EDITOR_PROFILE, OPERATOR_PROFILE, Permission,
    PermissionProfile, resolve_run_profile,
)
from ..agent.runner import AgentRunner, make_agent_runner
from ..agent.store import AgentStore, new_agent_run_id
from ..cases import registry as case_registry
from ..framework.config import PlatformConfig
from ..framework.knowledge import KnowledgeBase, DEFAULT_KNOWLEDGE_DIR, COMMON_KNOWLEDGE_DIR
from ..framework.runtime_env import prepare_sim

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _chat_topic(action: str, *, cases: list[str] | None = None, tag: str = "",
                query: str = "", message: str = "", tool_calls: list[dict[str, Any]] | None = None) -> str:
    """Derive a short topic label for a chat exchange, e.g. 'DVFS_DFS_002 用例执行'."""
    names = [c for c in (cases or []) if c]
    if action == "run":
        if names:
            return f"{', '.join(names[:3])}{' 等' if len(names) > 3 else ''} 用例执行"
        if tag:
            return f"{tag} 标签用例执行"
        return "全部用例执行"
    if action == "diagnose":
        if names:
            return f"{', '.join(names[:3])}{' 等' if len(names) > 3 else ''} 问题定位"
        return "失败用例问题定位"
    if action == "status":
        return "运行状态查询"
    if action == "knowledge":
        return f"知识库检索：{query}" if query else "知识库检索"
    if action == "help":
        return "使用帮助"
    if action == "ai":
        calls = tool_calls or []
        run_cases: list[str] = []
        diag_cases: list[str] = []
        kb_query = ""
        for tc in calls:
            tool = str(tc.get("tool", ""))
            args = tc.get("args") or {}
            if tool == "run_cases":
                cs = args.get("cases") or []
                if isinstance(cs, list):
                    run_cases.extend(str(c) for c in cs if c)
                elif args.get("tag"):
                    run_cases.append(f"{args['tag']} 标签")
                elif args.get("all"):
                    run_cases.append("全部")
            elif tool == "diagnose_cases":
                cs = args.get("cases") or []
                if isinstance(cs, list):
                    diag_cases.extend(str(c) for c in cs if c)
            elif tool == "search_knowledge" and not kb_query:
                kb_query = str(args.get("query", ""))
        if diag_cases or any(t.get("tool") == "diagnose_cases" for t in calls):
            label = ", ".join(diag_cases[:3]) if diag_cases else "失败用例"
            return f"{label} 问题定位"
        if run_cases:
            label = ", ".join(run_cases[:3])
            if label in ("全部",):
                return "全部用例执行"
            if label.endswith("标签"):
                return f"{label}用例执行"
            return f"{label}{' 等' if len(run_cases) > 3 else ''} 用例执行"
        if kb_query:
            return f"知识库检索：{kb_query}"
        if any(t.get("tool") == "get_run_status" for t in calls):
            return "运行状态查询"
        return "对话咨询"
    return "对话指令"



def total_is_sim(cfg: PlatformConfig) -> bool:
    return bool((cfg.sim or {}).get("autostart"))


class KnowledgeConflict(ValueError):
    """Raised when a knowledge file was changed after the client read it."""


def _content_sha256(data: bytes) -> str:
    """Stable content version used for optimistic concurrency checks."""
    import hashlib
    return hashlib.sha256(data).hexdigest()


class AgentService:
    """Owns the agent database and active background runs."""

    def __init__(self, config: PlatformConfig, *, data_dir: Path,
                 knowledge_dir: Path | None = None, registry: Any = None) -> None:
        self.config = config
        self._registry = registry
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = AgentStore(self.data_dir / "agent.db")
        self.store.mark_interrupted_runs()
        self._knowledge_dir_fixed = Path(knowledge_dir) if knowledge_dir else None
        if knowledge_dir:
            self.knowledge_dir = Path(knowledge_dir)
        else:
            try:
                from ..framework.project import load_project
                kd = load_project().knowledge_dir
                self.knowledge_dir = kd if kd.is_dir() else DEFAULT_KNOWLEDGE_DIR
            except FileNotFoundError:
                self.knowledge_dir = DEFAULT_KNOWLEDGE_DIR
        self.common_knowledge_dir = Path(COMMON_KNOWLEDGE_DIR)
        self._runners: dict[str, AgentRunner] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()
        self._env_store = None
        self.environment_store = self._resolve_environment_store()

    # ---- case catalog / detail ------------------------------------------
    def case_classes(self) -> list[Any]:
        if self._registry is not None:
            return list(self._registry.cases)
        case_registry.reload_registry()
        return list(case_registry.ALL_CASES)

    def case_info(self, cls: Any) -> dict[str, Any]:
        return {
            "name": cls.name,
            "title": cls.title,
            "tags": list(cls.tags),
            "description": getattr(cls, "description", ""),
            "category": getattr(cls, "category", "") or "",
            "form_id": getattr(cls, "form_id", "") or "",
            "b_version": getattr(cls, "b_version", "") or "",
            "timeout": getattr(cls, "timeout", 600),
            "product": getattr(cls, "product", ""),
        }

    @staticmethod
    def _run_is_sim(run: dict[str, Any]) -> bool:
        """True when the run executed against the local simulator (not real hardware)."""
        meta = run.get("meta") or {}
        sim = meta.get("sim")
        if isinstance(sim, bool):
            return sim
        if isinstance(sim, dict):
            return bool(sim.get("forced") or sim.get("configured") or sim.get("autostart"))
        env = meta.get("environment")
        if isinstance(env, dict):
            esim = env.get("sim")
            if isinstance(esim, dict) and esim.get("autostart"):
                return True
        return False

    def case_list(self) -> list[dict[str, Any]]:
        """Case catalog with project-level case_meta.yaml overrides and last-status applied."""
        project = self._project()
        meta_all = project.case_meta() if project is not None else {}
        # simulator runs must not mark case status as passed/failed
        runs = [r for r in self.list_runs() if not self._run_is_sim(r)]
        run_ids = [r["run_id"] for r in runs]
        latest = self.store.latest_case_status(run_ids) if run_ids else {}
        out = []
        for cls in self.case_classes():
            info = self.case_info(cls)
            override = (meta_all.get(cls.name) or {}).get("b_version")
            if override:
                info["b_version"] = str(override).strip()
            info["last_status"] = (latest.get(cls.name) or {}).get("status", "")
            info["last_run_id"] = (latest.get(cls.name) or {}).get("run_id", "")
            out.append(info)
        return out

    def _case_form_row(self, cls: Any, meta_file: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Look up the Excel case-form row for a case via its form_id (or name)."""
        import json
        from ..framework.project import load_project
        try:
            project = load_project()
        except FileNotFoundError:
            return None
        fid = getattr(cls, "form_id", "") or (meta_file or {}).get("form_id", "") or cls.name
        for path in sorted(project.forms_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            rows = data.get("cases", data) if isinstance(data, dict) else data
            for row in rows:
                if isinstance(row, dict) and str(row.get("id", "")) == fid:
                    return row
        return None

    def _case_source_info(self, cls: Any) -> dict[str, Any]:
        import inspect
        src = ""
        line = 0
        try:
            src = inspect.getsourcefile(cls) or ""
            _, line = inspect.getsourcelines(cls)
        except (OSError, TypeError):
            pass
        code = ""
        if src and Path(src).is_file():
            try:
                code = Path(src).read_text(encoding="utf-8", errors="replace")
            except OSError:
                code = ""
        if not code:
            try:
                code = inspect.getsource(cls)
            except (OSError, TypeError):
                code = ""
        try:
            from ..framework.project import load_project
            root = load_project().root
            rel = str(Path(src).resolve().relative_to(root.resolve())) if src else ""
        except (FileNotFoundError, ValueError):
            rel = Path(src).name if src else ""
        return {"file": rel, "line": line, "timeout": getattr(cls, "timeout", 600),
                "code": code}

    def case_detail(self, case_name: str, *, run_limit: int = 10) -> dict[str, Any] | None:
        """Full detail payload for one case: metadata, checks contract, recent runs."""
        classes = {c.name: c for c in self.case_classes()}
        cls = classes.get(case_name)
        if cls is None:
            return None
        project = self._project()
        meta_file = project.case_meta().get(cls.name, {}) if project is not None else {}
        form = self._case_form_row(cls, meta_file)
        meta = self.case_info(cls)
        if meta_file.get("form_id"):
            meta["form_id"] = meta_file["form_id"]
        # b_version: project case_meta.yaml override wins so it can be edited from the web UI
        meta["b_version"] = (
            str(meta_file.get("b_version") or getattr(cls, "b_version", "")
                or (form or {}).get("b_version") or "").strip()
        )
        def pick(attr: str, *keys: str, default=""):
            return (getattr(cls, attr, "") or next((meta_file[k] for k in keys if meta_file.get(k)), "")
                    or next(((form or {}).get(k) for k in keys if (form or {}).get(k)), "") or default)
        steps_meta = list(getattr(cls, "steps", ()) or meta_file.get("steps") or [])
        criteria = list(getattr(cls, "success_criteria", ()) or meta_file.get("success_criteria") or [])
        alternative_validation = str(
            getattr(cls, "alternative_validation", "") or meta_file.get("alternative_validation") or ""
        )
        patch_file = str(getattr(cls, "patch_file", "") or meta_file.get("patch_file") or "")
        patch_desc = str(getattr(cls, "patch_desc", "") or meta_file.get("patch_desc") or "")
        patch_content = ""
        if patch_file and project is not None:
            try:
                patch_path = (project.root / patch_file).resolve()
                patch_path.relative_to(project.root.resolve())
                if patch_path.is_file():
                    patch_content = patch_path.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                patch_content = ""
        detail = {
            "case": {
                **meta,
                "description": pick("description", "description", "desc"),
                "preconditions": pick("preconditions", "preconditions", "pre"),
                "steps_meta": steps_meta,
                "success_criteria": criteria,
                "alternative_validation": alternative_validation,
                "patch_file": patch_file,
                "patch_desc": patch_desc,
                "patch_content": patch_content,
                "source": self._case_source_info(cls),
            },
            "form": None,
            "knowledge": {},
            "recent_runs": [],
        }
        if form:
            detail["form"] = {
                "id": form.get("id", ""),
                "name": form.get("name", ""),
                "path": form.get("path", []),
                "feature": form.get("feature", ""),
                "desc": form.get("desc", ""),
                "pre": form.get("pre", ""),
                "steps": form.get("steps", ""),
                "expect": form.get("expect", ""),
                "note": form.get("note", ""),
                "level": form.get("level", ""),
                "tp": form.get("tp", ""),
                "auto": form.get("auto", ""),
                "ver": form.get("ver", ""),
                "b_version": form.get("b_version", ""),
            }
        kb = self._kb()
        if kb is not None:
            hits = kb.search(case_name, limit=10)
            related = kb.search(meta["title"], limit=5) if meta.get("title") else []
            detail["knowledge"] = {
                "testpoints": [h for h in hits if h.get("kind") == "testpoint"][:5],
                "docs": [h for h in (hits + related) if h.get("kind") == "doc"][:5],
                "registers": [h for h in (hits + related) if h.get("kind") == "register"][:5],
            }
        # recent executions from the agent store (scoped to the active project)
        runs = []
        for r in self.list_runs():
            if len(runs) >= run_limit:
                break
            for c in self.store.get_cases(r["run_id"]):
                if c.get("case_name") != case_name:
                    continue
                runs.append(self._case_run_summary(r, c))
                break
        detail["recent_runs"] = runs
        return detail

    @staticmethod
    def _clean_case_updates(updates: dict[str, Any]) -> dict[str, Any]:
        allowed = {"b_version"}
        clean = {k: v for k, v in (updates or {}).items() if k in allowed}
        if "b_version" in clean:
            raw = str(clean["b_version"] or "").strip()
            if raw and not raw.upper().startswith("B"):
                raw = "B" + raw
            clean["b_version"] = raw
        return clean

    def update_case_meta(self, case_name: str,
                         updates: dict[str, Any]) -> dict[str, Any] | None:
        """Update per-case metadata (currently b_version) in project case_meta.yaml."""
        classes = {c.name: c for c in self.case_classes()}
        if case_name not in classes:
            return None
        project = self._project()
        if project is None:
            raise ValueError("project workspace not available")
        project.update_case_meta(case_name, self._clean_case_updates(updates))
        return self.case_detail(case_name)

    def update_cases_meta(self, case_names: list[str],
                          updates: dict[str, Any]) -> dict[str, Any]:
        """Batch-update per-case metadata (currently b_version) for many cases at once."""
        classes = {c.name for c in self.case_classes()}
        names = [str(n) for n in (case_names or []) if str(n)]
        if not names:
            raise ValueError("no cases specified")
        unknown = [n for n in names if n not in classes]
        if unknown:
            raise ValueError(f"unknown cases: {unknown}")
        project = self._project()
        if project is None:
            raise ValueError("project workspace not available")
        clean = self._clean_case_updates(updates)
        project.update_case_meta_batch({n: clean for n in names})
        return {"updated": names, "updates": clean, "cases": self.case_list()}

    @staticmethod
    def _norm_manual_status(value: Any) -> str:
        s = str(value or "").strip().lower()
        if not s:
            return ""
        if s in {"pass", "passed", "p", "ok", "成功", "通过", "true", "1", "yes"}:
            return "passed"
        if s in {"skip", "skipped", "跳过", "忽略"}:
            return "skipped"
        return "failed"

    def _parse_status_from_result_file(self, filename: str, data: bytes,
                                       case_name: str) -> str:
        """Parse a uploaded result file and pick the status for one case."""
        import csv
        import io
        name = (filename or "").lower()
        case_keys = ("用例_编号", "case", "case_name", "case_id", "name", "用例编号", "用例ID")
        result_keys = ("结果", "执行结果", "status", "result", "用例_最后一次执行结果", "最后执行结果", "state")
        rows: list[dict[str, Any]] = []
        if name.endswith(".json"):
            payload = json.loads(data.decode("utf-8-sig"))
            if isinstance(payload, dict):
                if case_name in payload:
                    v = payload[case_name]
                    rows = [{"case": case_name,
                             "result": v.get("status", v.get("result", "")) if isinstance(v, dict) else v}]
                else:
                    payload = payload.get("cases") or payload.get("results") or payload
            if isinstance(payload, list):
                rows = [r for r in payload if isinstance(r, dict)]
        elif name.endswith((".xlsx", ".xlsm")):
            from ..export import read_xlsx_rows
            import tempfile
            with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
                tmp.write(data)
                tmp_path = tmp.name
            try:
                rows = read_xlsx_rows(tmp_path)
            finally:
                try:
                    Path(tmp_path).unlink()
                except OSError:
                    pass
        else:
            text = data.decode("utf-8-sig", errors="replace")
            parsed = list(csv.reader(io.StringIO(text)))
            if parsed:
                header = [h.strip() for h in parsed[0]]
                if any(h in case_keys or h in result_keys for h in header):
                    rows = [dict(zip(header, r)) for r in parsed[1:] if any(str(x).strip() for x in r)]
                else:
                    rows = [{"case": r[0], "result": r[1] if len(r) > 1 else ""}
                            for r in parsed if str(r[0]).strip()]
        for row in rows:
            row_case = next((str(row[k]).strip() for k in case_keys
                             if k in row and str(row[k]).strip()), "")
            if not row_case:
                lowered = {str(k).strip().lower(): v for k, v in row.items()}
                row_case = next((str(lowered[k.lower()]).strip() for k in case_keys
                                 if k.lower() in lowered and str(lowered[k.lower()]).strip()), "")
            if row_case != case_name:
                continue
            raw = next((row[k] for k in result_keys if k in row and str(row[k]).strip()), "")
            if not str(raw).strip():
                lowered = {str(k).strip().lower(): v for k, v in row.items()}
                raw = next((lowered[k.lower()] for k in result_keys
                            if k.lower() in lowered and str(lowered[k.lower()]).strip()), "")
            st = self._norm_manual_status(raw)
            if st:
                return st
        return ""

    @staticmethod
    def _log_lines_to_events(text: str) -> list[dict[str, Any]]:
        import datetime
        events: list[dict[str, Any]] = []
        for line in str(text or "").splitlines():
            line = line.rstrip("\r")
            if not line.strip():
                continue
            events.append({
                "ts": datetime.datetime.now().isoformat(timespec="milliseconds"),
                "level": "error" if "fail" in line.lower() or "[ERR]" in line else "info",
                "message": line,
            })
        return events

    def upload_case_result(self, case_name: str, *,
                           status: str = "",
                           result_filename: str = "",
                           result_data: bytes = b"",
                           log_filename: str = "",
                           log_data: bytes = b"",
                           note: str = "",
                           prefix: str | None = None) -> dict[str, Any] | None:
        """Upload a single case's execution result and/or execution log.

        Creates a completed ``manual_`` run containing this case so the case status,
        history and logs become visible in the web workbench.
        """
        classes = {c.name for c in self.case_classes()}
        if case_name not in classes:
            return None
        norm = self._norm_manual_status(status)
        if not norm and result_data:
            norm = self._parse_status_from_result_file(result_filename, result_data, case_name)
        if not norm and not log_data:
            raise ValueError("请提供执行结果（通过/未通过/跳过）或执行日志文件")
        if not norm:
            norm = "failed"
        log_text = log_data.decode("utf-8", errors="replace") if log_data else ""
        log_events = self._log_lines_to_events(log_text)
        run_id = new_agent_run_id(prefix or "manual")
        meta = {
            "source": "manual_result",
            "filename": log_filename or result_filename,
            "result_filename": result_filename or None,
            "log_filename": log_filename or None,
            "sim": False,
            "cases": [case_name],
            "dut_id": self.config.dut_id,
            "project": self.project_name(),
        }
        self.store.create_run(run_id, meta=meta)
        self.store.upsert_case(
            run_id, case_name, 0, norm, 0.0,
            None if norm == "passed" else f"手动上传结果：{norm}",
            {"passed": 0, "total": 0, "source": "manual_result"},
            None, log_events,
        )
        verdict = "pass" if norm == "passed" else "fail"
        analysis = (f"手动上传用例结果：{case_name} -> {norm}"
                    + (f"；来源结果文件：{result_filename}" if result_filename else "")
                    + (f"；执行日志：{log_filename}（{len(log_events)} 行）" if log_filename else ""))
        self.store.finish_run(run_id, "completed", verdict, analysis)
        self.store.add_event(run_id, 1, "run_start", "手动上传用例执行结果", case_name)
        self.store.add_event(run_id, 2, "run_finish", f"用例 {case_name} -> {norm}",
                             analysis, {"verdict": verdict})
        if note.strip():
            self.store.update_run_notes(run_id, note=note.strip())
        return {
            "run_id": run_id,
            "case": case_name,
            "status": norm,
            "log_lines": len(log_events),
            "verdict": verdict,
        }

    @staticmethod
    def _case_run_summary(run: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
        checks = case.get("checks") or {}
        results = checks.get("checks") or checks.get("results") or []
        passed = checks.get("passed")
        total = checks.get("total")
        if passed is None and results:
            passed = sum(1 for r in results if r.get("passed"))
            total = len(results)
        return {
            "run_id": run["run_id"],
            "started_at": run.get("started_at"),
            "finished_at": run.get("finished_at"),
            "run_status": run.get("status"),
            "verdict": run.get("verdict"),
            "status": case.get("status"),
            "duration_s": case.get("duration_s"),
            "error": case.get("error"),
            "checks_passed": passed or 0,
            "checks_total": total or 0,
            "has_diagnosis": bool(case.get("diagnosis")),
        }


    # ---- project settings (firmware + run policy) ------------------------
    def _project(self):
        try:
            from ..framework.project import load_project
            return load_project()
        except FileNotFoundError:
            return None

    def export_excel_bytes(self, case_names: list[str] | None = None) -> tuple[bytes, str]:
        """Build the 21-column form xlsx for (selected) cases; returns (bytes, filename)."""
        import tempfile

        from ..export import export_excel, select_cases
        cases = select_cases(self.case_classes(), case_names)
        if not cases:
            raise ValueError("no cases to export")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cases_export.xlsx"
            export_excel(cases, path, project=self._project())
            body = path.read_bytes()
        stamp = time.strftime("%Y%m%d%H%M%S")
        filename = f"TestCase_Export_{stamp}.xlsx" if not case_names else f"cases_{len(cases)}_{stamp}.xlsx"
        return body, filename

    def export_python_bytes(self, case_names: list[str] | None = None) -> tuple[bytes, str]:
        """Build the CIDA TestScript tree for (selected) cases; returns (zip bytes, filename)."""
        import tempfile
        import zipfile

        from ..export import export_python, select_cases
        cases = select_cases(self.case_classes(), case_names)
        if not cases:
            raise ValueError("no cases to export")
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "cases_standalone"
            export_python(cases, out_dir, project=self._project())
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for p in sorted(out_dir.rglob("*.py")):
                    zf.write(p, p.relative_to(out_dir))
            body = buf.getvalue()
        stamp = time.strftime("%Y%m%d%H%M%S")
        filename = f"cases_standalone_{stamp}.zip"
        return body, filename

    def project_name(self) -> str:
        project = self._project()
        return project.name if project is not None else ""

    def list_projects(self) -> dict[str, Any]:
        from ..framework.project import active_project_name, list_project_names, workspace_root
        ws = workspace_root()
        names = list_project_names(ws)
        try:
            active = active_project_name(ws)
        except FileNotFoundError:
            active = ""
        projects = []
        for name in names:
            pdir = ws / "projects" / name
            projects.append({
                "name": name,
                "active": name == active,
                "knowledge": (pdir / "knowledge").is_dir(),
            })
        return {"projects": projects, "active": active}

    def switch_project(self, name: str) -> dict[str, Any]:
        """Activate another project workspace and rebind cases/config/knowledge/envs."""
        from ..framework.project import default_config, load_project, set_active_project
        project = load_project(name)
        cfg_path = project.config_path
        try:
            new_config = PlatformConfig.load(cfg_path) if cfg_path else default_config(project)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"failed to load project config: {exc}") from exc
        set_active_project(name)
        if self._registry is None:
            case_registry.reload_registry(name)
        if self._knowledge_dir_fixed is None:
            kd = project.knowledge_dir
            self.knowledge_dir = kd if kd.is_dir() else DEFAULT_KNOWLEDGE_DIR
        self.config = new_config
        self.environment_store = self._resolve_environment_store()
        return self.list_projects()

    def _patches_dir(self, run_id: str) -> Path:
        return self.data_dir / "runs" / run_id / "patches"

    def list_patches(self, run_id: str) -> list[dict[str, Any]]:
        return self.store.get_patches(run_id)

    def apply_patch(self, run_id: str, patch_id: str, *, actor: str = "") -> dict[str, Any]:
        """Apply a reviewed run patch to the active project workspace/firmware.

        The patch was captured after automatic restore, so file contents must
        still match the recorded baseline hash; otherwise the apply conflicts.
        Only patch files belonging to the active project are accepted.
        """
        from ..agent.edit_gateway import PatchApplyError, apply_reviewed_patch
        from ..framework.project import load_project
        run = self.store.get_run(run_id)
        meta = self.store.get_patch(run_id, patch_id)
        if run is None or meta is None:
            raise PatchApplyError("patch not found", status_code=404)
        active_project = self.project_name()
        run_project = self._run_project(run)
        if active_project and run_project and run_project != active_project:
            raise PatchApplyError(
                f"patch belongs to project {run_project!r}, active project is {active_project!r}",
                status_code=409)
        try:
            project = load_project(active_project or None)
            workspace_root = project.root.resolve()
        except FileNotFoundError:
            workspace_root = None
        firmware_root = None
        try:
            from ..framework.firmware import FirmwareWorkflow
            wf = FirmwareWorkflow(self.config.firmware)
            if wf.repo_dir.is_dir():
                firmware_root = wf.repo_dir
        except Exception:  # noqa: BLE001
            firmware_root = None
        result = apply_reviewed_patch(
            patch=meta, workspace_root=workspace_root, firmware_root=firmware_root)
        self.store.mark_patch_applied(run_id, patch_id, applied_by=actor)
        return result

    def _patch_file_path(self, run_id: str, patch_file: str) -> Path | None:
        name = str(patch_file or "")
        if not name or Path(name).name != name or "/" in name or "\\" in name or ".." in name:
            return None
        base = self._patches_dir(run_id).resolve()
        path = (base / name).resolve()
        if path.parent != base:
            return None
        return path

    def get_patch(self, run_id: str, patch_id: str) -> dict[str, Any] | None:
        meta = self.store.get_patch(run_id, patch_id)
        if meta is None:
            return None
        path = self._patch_file_path(run_id, meta.get("patch_file", ""))
        if path is None or not path.is_file():
            meta["diff"] = None
            meta["diff_error"] = "patch file not found"
            return meta
        try:
            meta["diff"] = path.read_text(encoding="utf-8")
            meta["diff_error"] = ""
        except OSError as exc:
            meta["diff"] = None
            meta["diff_error"] = f"{type(exc).__name__}: {exc}"
        return meta

    def list_runs(self) -> list[dict[str, Any]]:
        """Agent runs belonging to the active project."""
        runs = self.store.list_runs()
        active = self.project_name()
        if not active:
            return runs
        return [r for r in runs if self._run_project(r) == active]

    @staticmethod
    def _run_project(run: dict[str, Any]) -> str:
        meta = run.get("meta") or {}
        return str(meta.get("project") or (meta.get("knowledge") or {}).get("project") or "")

    def project_settings(self) -> dict[str, Any]:
        """Firmware + run policy are project-scoped and shared by every environment."""
        project = self._project()
        if project is not None:
            data = project.project_settings()
        else:
            from ..framework.config import normalize_run_policy
            data = {
                "project": "",
                "config_path": "",
                "firmware": dict(self.config.firmware.__dict__),
                "run_policy": normalize_run_policy(self.config.run_policy),
            }
        data["effective"] = {
            "firmware_repo": self.config.firmware.repo_dir,
            "defconfig": self.config.firmware.defconfig,
            "product": self.config.firmware.product,
            "artifact_name": self.config.firmware.artifact_name,
        }
        return data

    def update_project_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        project = self._project()
        if project is None:
            raise ValueError("project workspace not available")
        settings = project.update_project_settings(data or {})
        # keep the live config in sync so the next run uses the new policy/firmware
        from ..framework.config import FirmwareConfig, normalize_run_policy
        fw_raw = settings.get("firmware") or {}
        try:
            self.config.firmware = FirmwareConfig(
                **{k: v for k, v in fw_raw.items() if hasattr(FirmwareConfig, k)})
        except TypeError:
            pass
        if "run_policy" in (data or {}):
            self.config.run_policy = normalize_run_policy(settings.get("run_policy"))
        return self.project_settings()

    # ---- platform / environment management ------------------------------
    def _resolve_environment_store(self):
        from ..framework.environment import EnvironmentStore
        try:
            from ..framework.project import load_project
            project = load_project()
        except FileNotFoundError:
            return None
        store = EnvironmentStore(project.root, project.name)
        try:
            store.migrate_legacy_fields()
        except Exception:  # noqa: BLE001 - migration must never block startup
            pass
        return store

    def _env_json(self, env, *, include_config_summary: bool = False) -> dict[str, Any]:
        data = env.to_dict(redact=True)
        data["default"] = (env.id == (self.environment_store.active_id()
                                      if self.environment_store else None))
        if include_config_summary:
            try:
                cfg = self.effective_config_for_environment(env.id)
                data["effective"] = {
                    "dut_id": cfg.dut_id,
                    "targets": sorted(cfg.targets.keys()),
                    "target_hosts": {
                        n: f"{getattr(tc, 'protocol', 'telnet')}://{tc.conn.get('host', '')}:{tc.conn.get('port', '')}"
                        for n, tc in cfg.targets.items()
                    },
                    "sim_autostart": bool(cfg.sim.get("autostart")),
                    "firmware_branch": str(cfg.firmware.__dict__.get("branch", "")),
                    "llm_model": str((cfg.llm or {}).get("model", "")),
                    "llm_configured": bool((cfg.llm or {}).get("model") and
                                           (cfg.llm or {}).get("base_url")),
                }
            except Exception as exc:  # noqa: BLE001
                data["effective"] = {"error": str(exc)}
        return data

    def list_environments(self) -> list[dict[str, Any]]:
        store = self.environment_store
        if store is None:
            return []
        return [self._env_json(env, include_config_summary=True) for env in store.list()]

    def get_environment(self, env_id: str) -> dict[str, Any] | None:
        store = self.environment_store
        if store is None:
            return None
        env = store.get(env_id)
        if env is None:
            return None
        return self._env_json(env, include_config_summary=True)

    def create_environment(self, data: dict[str, Any]) -> dict[str, Any]:
        store = self.environment_store
        if store is None:
            raise ValueError("project workspace not available")
        env = store.create(data or {})
        return self._env_json(env, include_config_summary=True)

    def update_environment(self, env_id: str, data: dict[str, Any]) -> dict[str, Any]:
        store = self.environment_store
        if store is None:
            raise ValueError("project workspace not available")
        env = store.update(env_id, data or {})
        return self._env_json(env, include_config_summary=True)

    def delete_environment(self, env_id: str) -> bool:
        store = self.environment_store
        if store is None:
            return False
        return store.delete(env_id)

    def activate_environment(self, env_id: str) -> dict[str, Any]:
        store = self.environment_store
        if store is None:
            raise ValueError("project workspace not available")
        env = store.set_active(env_id)
        return self._env_json(env, include_config_summary=True)

    def duplicate_environment(self, env_id: str) -> dict[str, Any]:
        store = self.environment_store
        if store is None:
            raise ValueError("project workspace not available")
        env = store.duplicate(env_id)
        return self._env_json(env, include_config_summary=True)

    def effective_config_for_environment(self, env_id: str | None = None):
        """Base project config overlaid with the given (or active) environment."""
        base = self.config
        store = self.environment_store
        if store is None:
            return base
        env = store.get(env_id) if env_id else store.active()
        if env is None:
            return base
        return store.overlay_config(base, env)

    def check_environment(self, env_id: str) -> dict[str, Any]:
        """Lightweight connectivity check: simulate (always ok) or TCP probe targets."""
        store = self.environment_store
        if store is None:
            raise ValueError("project workspace not available")
        env = store.get(env_id)
        if env is None:
            raise KeyError(f"environment not found: {env_id}")
        cfg = store.overlay_config(self.config, env)
        import socket
        results: dict[str, Any] = {}
        if total_is_sim(cfg):
            results["mode"] = "simulator"
            results["ok"] = True
            results["sim"] = {"autostart": bool(cfg.sim.get("autostart")),
                              "port": cfg.sim.get("port", 0)}
        else:
            results["mode"] = "hardware"
            all_ok = True
            for name, tc in cfg.targets.items():
                host = str(tc.conn.get("host", ""))
                port = int(tc.conn.get("port", 0) or 0)
                protocol = getattr(tc, "protocol", "telnet") or "telnet"
                t0 = time.time()
                ok = False
                err = ""
                try:
                    with socket.create_connection((host, port), timeout=min(3.0, float(tc.read_timeout) + 2.0)):
                        ok = True
                except OSError as exc:
                    err = f"{type(exc).__name__}: {exc}"
                all_ok = all_ok and ok
                results[name] = {
                    "role": name, "protocol": protocol,
                    "host": host, "port": port, "ok": ok,
                    "latency_ms": round((time.time() - t0) * 1000, 1),
                    "error": err,
                }
            results["ok"] = all_ok
        # persist last check status
        try:
            status = "online" if results.get("ok") else "offline"
            store.update(env_id, {"status": status})
        except Exception:  # noqa: BLE001
            pass
        results["status"] = "online" if results.get("ok") else "offline"
        return results

    def knowledge_root(self, scope: str | None = None) -> Path:
        if (scope or "").strip().lower() == "common":
            return self.common_knowledge_dir
        return self.knowledge_dir

    def _kb(self) -> KnowledgeBase | None:
        try:
            return KnowledgeBase.load_layered(self.knowledge_dir, self.common_knowledge_dir)
        except FileNotFoundError:
            return None

    def knowledge_summary(self) -> dict[str, Any] | None:
        kb = self._kb()
        if kb is None:
            return None
        summary = kb.summary()
        return summary

    def knowledge_search(self, query: str) -> list[dict[str, Any]]:
        kb = self._kb()
        if kb is None:
            return []
        return kb.search(query, limit=20)

    # ---- knowledge base file management ---------------------------------
    def knowledge_files(self, scope: str | None = None) -> list[dict[str, Any]]:
        root = self.knowledge_root(scope)
        if not root.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for p in sorted(root.rglob("*")):
            if not p.is_file() or p.name.startswith("."):
                continue
            rel = p.relative_to(root).as_posix()
            st = p.stat()
            data = p.read_bytes()
            out.append({
                "path": rel, "name": p.name, "size": st.st_size,
                "modified": int(st.st_mtime),
                "version": _content_sha256(data),
                "group": "docs" if rel.startswith("docs/") else "config",
            })
        return out

    def knowledge_folders(self, scope: str | None = None) -> list[str]:
        root = self.knowledge_root(scope)
        if not root.is_dir():
            return []
        out: list[str] = []
        for p in sorted(root.rglob("*")):
            if p.is_dir() and not any(part.startswith(".") for part in p.relative_to(root).parts):
                out.append(p.relative_to(root).as_posix())
        return out

    def knowledge_mkdir(self, rel: str, scope: str | None = None, *,
                        actor: PermissionProfile) -> Path:
        actor.require(Permission.KNOWLEDGE_WRITE, "knowledge_mkdir")
        root = self.knowledge_root(scope).resolve()
        root.mkdir(parents=True, exist_ok=True)
        rel = rel.strip().strip("/")
        if not rel:
            raise ValueError("missing folder path")
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError("invalid folder path") from exc
        target.mkdir(parents=True, exist_ok=True)
        return target

    def knowledge_rmdir(self, rel: str, scope: str | None = None, *,
                        actor: PermissionProfile) -> bool:
        actor.require(Permission.KNOWLEDGE_WRITE, "knowledge_rmdir")
        root = self.knowledge_root(scope).resolve()
        rel = rel.strip().strip("/")
        if not rel:
            return False
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return False
        if not target.is_dir() or target == root:
            return False
        try:
            target.rmdir()  # only empty directories
        except OSError:
            raise ValueError("目录非空，请先删除其中的文件")
        return True

    def knowledge_path(self, rel: str, scope: str | None = None) -> Path | None:
        root = self.knowledge_root(scope).resolve()
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return None
        if not target.is_file():
            return None
        return target

    def knowledge_read(self, rel: str, scope: str | None = None) -> str | None:
        p = self.knowledge_path(rel, scope)
        if p is None:
            return None
        return p.read_text(encoding="utf-8", errors="replace")

    def knowledge_version(self, rel: str, scope: str | None = None) -> str | None:
        """Current sha256 content version of a knowledge file (None if missing)."""
        p = self.knowledge_path(rel, scope)
        if p is None:
            return None
        return _content_sha256(p.read_bytes())

    @staticmethod
    def _check_expected_version(target: Path, expected_version: str | None) -> None:
        """Optimistic lock: reject a write when the file changed since it was read.

        ``expected_version`` may be a sha256 (preferred) or a file mtime string
        from an older client; both are accepted for compatibility. A missing
        file expects ``""``/``"missing"`` or None (legacy create). When the
        caller omits it, the write proceeds only for a new file; overwriting an
        existing file requires the version.
        """
        exists = target.is_file()
        if expected_version is None:
            if exists:
                raise KnowledgeConflict(
                    "文件已被他人修改或已存在，请刷新后重试（缺少 version 乐观锁校验）")
            return
        expected = str(expected_version).strip()
        if not exists:
            if expected not in ("", "missing", "absent"):
                raise KnowledgeConflict("文件已被删除，请刷新后重试")
            return
        current_sha = _content_sha256(target.read_bytes())
        if expected in ("", "missing", "absent"):
            raise KnowledgeConflict("文件已存在，请刷新后重试")
        if expected == current_sha:
            return
        # Backward compatibility: old clients sent mtime as an integer string.
        if expected.isdigit() and int(target.stat().st_mtime) == int(expected):
            return
        raise KnowledgeConflict("文件已被他人修改，请刷新后重试")

    def knowledge_write(self, rel: str, content: str, scope: str | None = None, *,
                        actor: PermissionProfile,
                        expected_version: str | None = None) -> Path:
        actor.require(Permission.KNOWLEDGE_WRITE, "knowledge_write")
        root = self.knowledge_root(scope).resolve()
        root.mkdir(parents=True, exist_ok=True)
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError("invalid knowledge path") from exc
        self._check_expected_version(target, expected_version)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def knowledge_upload(self, rel: str, data: bytes, scope: str | None = None, *,
                         actor: PermissionProfile,
                         expected_version: str | None = None) -> Path:
        actor.require(Permission.KNOWLEDGE_WRITE, "knowledge_upload")
        root = self.knowledge_root(scope).resolve()
        root.mkdir(parents=True, exist_ok=True)
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError("invalid knowledge path") from exc
        self._check_expected_version(target, expected_version)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def knowledge_delete(self, rel: str, scope: str | None = None, *,
                         actor: PermissionProfile,
                         expected_version: str | None = None) -> bool:
        actor.require(Permission.KNOWLEDGE_WRITE, "knowledge_delete")
        p = self.knowledge_path(rel, scope)
        if p is None:
            return False
        if expected_version is not None:
            self._check_expected_version(p, expected_version)
        p.unlink()
        return True

    def start_run(self, case_names: list[str] | None = None, *,
                  sim: bool | None = None, client_id: str | None = None,
                  faults: list[dict[str, Any]] | None = None,
                  environment_id: str | None = None,
                  prefix: str | None = None,
                  profile: PermissionProfile | None = None) -> dict[str, Any]:
        requested_profile = profile or OPERATOR_PROFILE
        requested_profile.require(Permission.CASES_RUN, "start_run")
        if self._registry is not None:
            all_cases, by_name = self._registry.cases, self._registry.by_name
        else:
            case_registry.reload_registry()
            all_cases, by_name = case_registry.ALL_CASES, case_registry.CASE_BY_NAME
        if case_names:
            unknown = [n for n in case_names if n not in by_name]
            if unknown:
                raise ValueError(f"unknown cases: {unknown}")
            cases = [by_name[n] for n in case_names]
        else:
            cases = list(all_cases)
        # run prefix is bound to this run (chosen in the web run dialog / CLI --run-prefix)
        run_id = new_agent_run_id(prefix)
        project_name = self.project_name()
        # Pre-create the run row synchronously so clients polling
        # GET /api/agent/runs/<id> right after POST never race the worker thread.
        self.store.create_run(run_id, meta={"cases": [c.name for c in cases],
                                            "dut_id": self.config.dut_id,
                                            "project": project_name})
        # deep-copy config so simulator redirection does not leak between runs
        import copy
        env_used = None
        store = self.environment_store
        if store is not None:
            env = store.get(environment_id) if environment_id else store.active()
            if env is not None:
                env_used = env
        if env_used is not None:
            cfg = store.overlay_config(self.config, env_used)
        else:
            cfg = copy.deepcopy(self.config)
        # per-tab LLM override takes precedence over environment/project config
        cfg.llm = {**(cfg.llm or {}), **self.effective_llm_config(client_id)}
        if faults:
            cfg.sim = dict(cfg.sim or {})
            cfg.sim["faults"] = faults
        policy = cfg.run_policy or {}
        resolved_profile = resolve_run_profile(
            requested_profile,
            allow_diagnose_edits=bool(policy.get("allow_diagnose_edits", False)),
            project_id=project_name or "",
            firmware_allow=tuple(policy.get("firmware_edit_allow") or ()),
            firmware_deny=tuple(policy.get("firmware_edit_deny") or ()),
            high_risk_edits=bool(policy.get("high_risk_edits", False)),
        )
        runner = make_agent_runner(cfg, store=self.store, run_id=run_id,
                                   knowledge_dir=self.knowledge_dir,
                                   project=project_name or None,
                                   environment=env_used.to_dict(redact=True) if env_used else None,
                                   profile=resolved_profile,
                                   patch_dir=self.data_dir / "runs" / run_id / "patches")
        with self._lock:
            self._runners[run_id] = runner

        def _worker() -> None:
            try:
                async def _go() -> None:
                    sim_server = await prepare_sim(cfg, force_sim=bool(sim))
                    try:
                        await runner.run(cases)
                    finally:
                        if sim_server is not None:
                            await sim_server.stop()
                asyncio.run(_go())
            except Exception as exc:  # noqa: BLE001
                self.store.finish_run(run_id, "failed", "fail", f"运行异常: {exc}")
                runner.event("run_error", "运行异常", f"{type(exc).__name__}: {exc}")
            finally:
                with self._lock:
                    self._runners.pop(run_id, None)

        t = threading.Thread(target=_worker, name=f"agent-{run_id}", daemon=True)
        self._threads[run_id] = t
        t.start()
        return {"run_id": run_id, "cases": [c.name for c in cases]}

    def _case_index(self) -> tuple[list[Any], dict[str, Any], dict[str, list[str]]]:
        if self._registry is not None:
            all_cases, by_name = self._registry.cases, self._registry.by_name
        else:
            case_registry.reload_registry()
            all_cases, by_name = case_registry.ALL_CASES, case_registry.CASE_BY_NAME
        tags: dict[str, list[str]] = {}
        for cls in all_cases:
            for tag in getattr(cls, "tags", ()) or ():
                tags.setdefault(str(tag), []).append(cls.name)
        return all_cases, by_name, tags

    @staticmethod
    def _llm_setting_key(client_id: str | None) -> str:
        cid = (client_id or "").strip()
        return f"llm:{cid}" if cid else "llm"

    def effective_llm_config(self, client_id: str | None = None) -> dict[str, Any]:
        """LLM settings precedence: client override > shared override > project config."""
        merged = dict(self.config.llm or {})
        shared = self.store.get_setting("llm") or {}
        if isinstance(shared, dict):
            merged.update({k: v for k, v in shared.items() if v not in (None, "")})
        if client_id:
            own = self.store.get_setting(self._llm_setting_key(client_id)) or {}
            if isinstance(own, dict):
                merged.update({k: v for k, v in own.items() if v not in (None, "")})
        return merged

    def save_llm_config(self, data: dict[str, Any], client_id: str | None = None) -> dict[str, Any]:
        allowed = {k: data[k] for k in ("base_url", "model", "api_key", "temperature",
                                        "timeout", "enabled") if k in data}
        key = self._llm_setting_key(client_id)
        existing = self.store.get_setting(key) or {}
        if isinstance(existing, dict) and "api_key" not in allowed and allowed.get("enabled") is not False:
            # keep previously saved key when the form leaves the api key blank
            if existing.get("api_key"):
                allowed["api_key"] = existing["api_key"]
        self.store.set_setting(key, allowed)
        return self.effective_llm_config(client_id)

    def discover_llm_models(self, data: dict[str, Any],
                            client_id: str | None = None) -> list[str]:
        """Query an OpenAI-compatible /models endpoint using server-side credentials."""
        import requests
        from urllib.parse import urlparse
        base = str(data.get("base_url") or "").strip().rstrip("/")
        api_key = str(data.get("api_key") or "").strip()
        if not base:
            base = str(self.effective_llm_config(client_id).get("base_url", "")).rstrip("/")
        if not api_key:
            api_key = str(self.effective_llm_config(client_id).get("api_key", ""))
        if not base:
            raise ValueError("base_url required")
        session = requests.Session()
        host = (urlparse(base).hostname or "").lower()
        session.trust_env = host not in ("127.0.0.1", "localhost", "::1")
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        resp = session.get(f"{base}/models", headers=headers, timeout=15)
        if resp.status_code >= 400:
            raise ValueError(f"model discovery HTTP {resp.status_code}: {resp.text[:200]}")
        payload = resp.json()
        data_list = payload.get("data") if isinstance(payload, dict) else payload
        models: list[str] = []
        if isinstance(data_list, list):
            for item in data_list:
                if isinstance(item, dict) and item.get("id"):
                    models.append(str(item["id"]))
                elif isinstance(item, str):
                    models.append(item)
        return models

    def llm_status(self, client_id: str | None = None) -> dict[str, Any]:
        from ..agent.llm import LlmConfig
        cfg = LlmConfig.from_dict(self.effective_llm_config(client_id))
        return {
            "configured": cfg.usable,
            "base_url": cfg.base_url,
            "model": cfg.model,
            "enabled": cfg.enabled,
            "has_api_key": bool(cfg.api_key),
            "scope": "client" if client_id and self.store.get_setting(self._llm_setting_key(client_id)) else "shared",
        }

    def handle_chat_stream(self, message: str, emit: Any, *, use_ai: bool = True,
                           client_id: str | None = None,
                           conversation_id: int | None = None) -> dict[str, Any]:
        """Like handle_chat but streams model reasoning/tool events via `emit`."""
        from ..agent.chat_agent import ChatServiceView, ChatToolbox, run_chat_agent
        from ..agent.llm import LlmClient, LlmConfig, LlmError
        _, by_name, tags = self._case_index()
        llm_cfg = LlmConfig.from_dict(self.effective_llm_config(client_id))
        llm = LlmClient(llm_cfg) if llm_cfg.usable else None
        user_msg = self.store.add_chat("user", message, conversation_id=conversation_id)
        new_conv = self._new_conversation_reply(message, user_msg, conversation_id)
        if new_conv is not None:
            return new_conv
        if use_ai and llm is not None:
            history = [m for m in self.store.chat_history(
                limit=24, conversation_id=user_msg["conversation_id"]) if m["id"] != user_msg["id"]]
            try:
                result = run_chat_agent(message, history,
                                        ChatToolbox(ChatServiceView(self)), llm,
                                        on_event=emit)
            except LlmError as exc:
                fallback = self._rule_chat(message, user_msg, by_name, tags, llm,
                                           client_id=client_id)
                fallback["reply"]["content"] += f"\n（AI 调用失败，已使用规则指令：{exc}）"
                fallback["ai_error"] = str(exc)
                emit({"type": "error", "error": str(exc)})
                return fallback
            topic = _chat_topic("ai", message=message, tool_calls=result.tool_calls)
            self._apply_topic(user_msg, topic)
            extra: dict[str, Any] = {
                "intent": "ai",
                "ai_used": True,
                "tool_calls": result.tool_calls,
                "topic": topic,
                "conversation_id": user_msg["conversation_id"],
            }
            if result.run_id:
                extra["run_id"] = result.run_id
            reply_msg = self.store.add_chat("assistant", result.reply, result.run_id, topic=topic,
                                            conversation_id=user_msg["conversation_id"])
            return {"message": user_msg, "reply": reply_msg, **extra}
        return self._rule_chat(message, user_msg, by_name, tags, llm, client_id=client_id)

    def _apply_topic(self, user_msg: dict[str, Any], topic: str) -> None:
        """Persist the per-exchange topic and auto-name the conversation."""
        self.store.set_chat_topic(user_msg["id"], topic)
        user_msg["topic"] = topic
        conv_id = user_msg.get("conversation_id")
        if conv_id:
            conv = self.store.get_conversation(int(conv_id))
            if conv and (not conv.get("title") or conv.get("title") == "新对话"):
                self.store.touch_conversation(int(conv_id), title=topic or "新对话")

    def _new_conversation_reply(self, message: str,
                                user_msg: dict[str, Any], conversation_id: int | None) -> dict[str, Any] | None:
        """Handle /new commands: start a fresh conversation and return the reply."""
        if message.strip().lower() not in ("/new", "新对话", "新开对话", "开启新对话", "新建对话"):
            return None
        conv = self.store.create_conversation("新对话")
        user_msg["conversation_id"] = conv["id"]
        # the command belongs to the new conversation
        with self.store._lock, self.store._conn:  # noqa: SLF001 - same module store API
            self.store._execute(
                "UPDATE chat_messages SET conversation_id=? WHERE id=?",
                (conv["id"], user_msg["id"]),
            )
        topic = "新对话"
        self._apply_topic(user_msg, topic)
        reply = f"已开启新对话（#{conv['id']}）。历史对话可在对话列表中选择。"
        reply_msg = self.store.add_chat("assistant", reply, topic=topic,
                                        conversation_id=conv["id"])
        return {"message": user_msg, "reply": reply_msg, "intent": "new_conversation",
                "topic": topic, "conversation_id": conv["id"]}

    def handle_chat(self, message: str, *, use_ai: bool = True,
                    client_id: str | None = None,
                    conversation_id: int | None = None) -> dict[str, Any]:
        from ..agent.chat import classify_intent
        from ..agent.chat_agent import ChatServiceView, ChatToolbox, run_chat_agent
        from ..agent.llm import LlmClient, LlmConfig, LlmError
        all_cases, by_name, tags = self._case_index()
        llm_cfg = LlmConfig.from_dict(self.effective_llm_config(client_id))
        llm = LlmClient(llm_cfg) if llm_cfg.usable else None
        user_msg = self.store.add_chat("user", message, conversation_id=conversation_id)
        new_conv = self._new_conversation_reply(message, user_msg, conversation_id)
        if new_conv is not None:
            return new_conv
        if use_ai and llm is not None:
            history = [m for m in self.store.chat_history(
                limit=24, conversation_id=user_msg["conversation_id"]) if m["id"] != user_msg["id"]]
            try:
                result = run_chat_agent(message, history,
                                        ChatToolbox(ChatServiceView(self)), llm)
            except LlmError as exc:
                fallback = self._rule_chat(message, user_msg, by_name, tags, llm,
                                           client_id=client_id)
                fallback["reply"]["content"] += f"\n（AI 调用失败，已使用规则指令：{exc}）"
                fallback["ai_error"] = str(exc)
                return fallback
            topic = _chat_topic("ai", message=message, tool_calls=result.tool_calls)
            self._apply_topic(user_msg, topic)
            extra: dict[str, Any] = {
                "intent": "ai",
                "ai_used": True,
                "tool_calls": result.tool_calls,
                "topic": topic,
                "conversation_id": user_msg["conversation_id"],
            }
            if result.run_id:
                extra["run_id"] = result.run_id
            reply_msg = self.store.add_chat("assistant", result.reply, result.run_id, topic=topic,
                                            conversation_id=user_msg["conversation_id"])
            return {"message": user_msg, "reply": reply_msg, **extra}
        return self._rule_chat(message, user_msg, by_name, tags, llm, client_id=client_id)

    def _rule_chat(self, message: str, user_msg: dict[str, Any],
                   by_name: dict[str, Any], tags: dict[str, list[str]],
                   llm: Any = None, client_id: str | None = None) -> dict[str, Any]:
        from ..agent.chat import classify_intent
        intent = classify_intent(message, list(by_name), tags, llm)
        reply = intent.reply
        extra: dict[str, Any] = {"intent": intent.action}
        if intent.action == "run":
            names = intent.cases
            if not intent.cases and intent.tag:
                names = tags.get(intent.tag, [])
                if not names:
                    reply = f"标签 {intent.tag!r} 下没有用例。"
                    extra["error"] = True
                else:
                    reply = f"将运行标签 {intent.tag} 的 {len(names)} 个用例…"
            if "error" not in extra:
                started = self.start_run(names or None, sim=True, client_id=client_id,
                                         profile=CHAT_PROFILE)
                extra["run_id"] = started["run_id"]
                extra["cases"] = started["cases"]
                if not reply:
                    reply = f"已启动运行 {started['run_id']}（{len(started['cases'])} 个用例）"
                else:
                    reply = f"{reply}\n已启动运行 {started['run_id']}"
        elif intent.action == "diagnose":
            names = intent.cases
            if not names:
                # latest run's failed cases
                runs = self.store.list_runs()
                failed: list[str] = []
                run_id = None
                for run in runs:
                    cases = self.store.get_cases(run["run_id"])
                    failed = [c["case_name"] for c in cases if c["status"] != "passed"]
                    if failed:
                        run_id = run["run_id"]
                        break
                if failed:
                    reply = f"上次运行 {run_id} 的失败用例：{', '.join(failed)}；重新运行并定位…"
                    names = failed
                else:
                    reply = "最近运行没有失败用例；请指定要定位的用例，例如：定位 CASE_ID"
            if names and "run_id" not in extra and "没有" not in reply:
                started = self.start_run(names, sim=True, client_id=client_id,
                                         profile=CHAT_PROFILE)
                extra["run_id"] = started["run_id"]
                extra["cases"] = started["cases"]
                if "重新运行" not in reply:
                    reply = f"将运行并定位：{', '.join(names)}\n已启动运行 {started['run_id']}"
            elif names:
                started = self.start_run(names, sim=True, client_id=client_id,
                                         profile=CHAT_PROFILE)
                extra["run_id"] = started["run_id"]
                extra["cases"] = started["cases"]
                reply = f"{reply}\n已启动运行 {started['run_id']}"
        elif intent.action == "status":
            runs = self.store.list_runs()
            if not runs:
                reply = "还没有运行记录。"
            else:
                run = runs[0]
                cases = self.store.get_cases(run["run_id"])
                passed = sum(1 for c in cases if c["status"] == "passed")
                failed = [c["case_name"] for c in cases if c["status"] != "passed"]
                reply = (
                    f"最近运行：{run['run_id']}\n"
                    f"状态：{run['status']}；结论：{run.get('verdict') or '-'}\n"
                    f"用例：{passed}/{len(cases)} 通过"
                    + (f"；失败：{', '.join(failed)}" if failed else "")
                )
                extra["run_id"] = run["run_id"]
        elif intent.action == "knowledge":
            hits = self.knowledge_search(intent.query)
            if not hits:
                reply = f"知识库未命中：{intent.query}"
            else:
                lines = [f"知识库检索 {intent.query!r}，命中 {len(hits)} 条："]
                for h in hits[:8]:
                    kind = h.get("kind", "")
                    name = h.get("name") or h.get("snippet") or ""
                    desc = h.get("description") or h.get("base") or ""
                    lines.append(f"- [{kind}] {name} {desc}".strip()[:220])
                reply = "\n".join(lines)
            extra["hits"] = len(hits)
        elif intent.action == "help":
            reply = intent.reply
        else:
            reply = intent.reply or "没有理解该指令。"
        topic = _chat_topic(
            str(extra.get("intent") or ""),
            cases=intent.cases, tag=intent.tag, query=intent.query, message=message,
        )
        self._apply_topic(user_msg, topic)
        reply_msg = self.store.add_chat("assistant", reply, extra.get("run_id"), topic=topic,
                                        conversation_id=user_msg.get("conversation_id"))
        extra["topic"] = topic
        extra["conversation_id"] = user_msg.get("conversation_id")
        return {"message": user_msg, "reply": reply_msg, **extra}

    def cancel_run(self, run_id: str) -> bool:
        with self._lock:
            runner = self._runners.get(run_id)
        if runner is None:
            return False
        runner.cancel()
        return True


def _make_handler(service: AgentService):
    class Handler(BaseHTTPRequestHandler):
        server_version = "FpgaAutotest/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet
            pass

        def _send_json(self, obj: Any, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path, content_type: str) -> None:
            if not path.is_file():
                self._send_json({"error": "not found"}, 404)
                return
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _client_id(self) -> str | None:
            cid = self.headers.get("X-Client-Id")
            return cid.strip()[:64] if cid else None

        def _read_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                return {}

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if path in ("/api/export/excel", "/api/export/python"):
                raw_cases = (qs.get("cases") or [""])[0]
                names = [unquote(n).strip() for n in raw_cases.split(",") if n.strip()] or None
                try:
                    if path == "/api/export/excel":
                        body, filename = service.export_excel_bytes(names)
                        ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                    else:
                        body, filename = service.export_python_bytes(names)
                        ctype = "text/x-python; charset=utf-8"
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, 404)
                    return
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/" or path == "/index.html":
                self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
                return
            if not path.startswith("/api/"):
                # Vite build output (hashed assets) + SPA fallback.
                rel = path.lstrip("/")
                candidate = (STATIC_DIR / rel).resolve()
                try:
                    candidate.relative_to(STATIC_DIR.resolve())
                except ValueError:
                    candidate = None
                if candidate is not None and candidate.is_file():
                    ctype, _ = mimetypes.guess_type(candidate.name)
                    if candidate.suffix == ".js":
                        ctype = "application/javascript; charset=utf-8"
                    elif candidate.suffix == ".css":
                        ctype = "text/css; charset=utf-8"
                    self._send_file(candidate, ctype or "application/octet-stream")
                    return
                self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
                return
            if path == "/api/health":
                active_env = None
                if service.environment_store is not None:
                    env = service.environment_store.active()
                    if env is not None:
                        active_env = {"id": env.id, "name": env.name,
                                      "dut_id": env.dut.get("dut_id", "")}
                self._send_json({"ok": True, "dut_id": service.config.dut_id,
                                 "project": service.project_name(),
                                 "environment": active_env})
                return
            if path == "/api/projects":
                self._send_json(service.list_projects())
                return
            if path == "/api/cases":
                self._send_json(service.case_list())
                return
            if path.startswith("/api/cases/"):
                name = unquote(path[len("/api/cases/"):])
                limit_raw = (qs.get("run_limit") or ["10"])[0]
                limit = int(limit_raw) if str(limit_raw).isdigit() else 10
                detail = service.case_detail(name, run_limit=limit)
                if detail is None:
                    self._send_json({"error": "case not found"}, 404)
                    return
                self._send_json(detail)
                return
            if path == "/api/project/settings":
                self._send_json(service.project_settings())
                return
            if path == "/api/knowledge/summary":
                self._send_json({"knowledge": service.knowledge_summary()})
                return
            if path == "/api/knowledge/files":
                scope = (qs.get("scope") or ["project"])[0]
                self._send_json({"scope": scope,
                                 "files": service.knowledge_files(scope),
                                 "folders": service.knowledge_folders(scope)})
                return
            if path == "/api/knowledge/file":
                rel = (qs.get("path") or [""])[0]
                scope = (qs.get("scope") or ["project"])[0]
                if not rel:
                    self._send_json({"error": "missing path"}, 400)
                    return
                content = service.knowledge_read(rel, scope)
                if content is None:
                    self._send_json({"error": "file not found"}, 404)
                    return
                version = service.knowledge_version(rel, scope) or ""
                self._send_json({"path": rel, "content": content, "version": version,
                                 "scope": scope})
                return
            if path == "/api/knowledge/download":
                rel = (qs.get("path") or [""])[0]
                scope = (qs.get("scope") or ["project"])[0]
                fp = service.knowledge_path(rel, scope) if rel else None
                if fp is None:
                    self._send_json({"error": "file not found"}, 404)
                    return
                body = fp.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{fp.name}"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/environments":
                self._send_json({
                    "environments": service.list_environments(),
                    "active_id": service.environment_store.active_id() if service.environment_store else None,
                    "project": service.environment_store.project_name if service.environment_store else "",
                })
                return
            if path.startswith("/api/environments/"):
                env_id = path[len("/api/environments/"):]
                env = service.get_environment(env_id)
                if env is None:
                    self._send_json({"error": "environment not found"}, 404)
                    return
                self._send_json({"environment": env,
                                 "active_id": service.environment_store.active_id()})
                return
            if path == "/api/settings/llm":
                self._send_json({"llm": service.llm_status(self._client_id())})
                return
            if path == "/api/chat/conversations":
                self._send_json({"conversations": service.store.list_conversations(),
                                 "current_id": service.store.latest_conversation_id()})
                return
            if path == "/api/chat":
                cid_raw = (qs.get("conversation_id") or [""])[0]
                conv_id = int(cid_raw) if cid_raw.isdigit() else None
                if conv_id is None:
                    conv_id = service.store.latest_conversation_id()
                self._send_json({"messages": service.store.chat_history(conversation_id=conv_id),
                                 "conversation_id": conv_id})
                return
            if path == "/api/knowledge/search":
                q = (qs.get("q") or [""])[0]
                self._send_json({"query": q, "hits": service.knowledge_search(q)})
                return
            if path == "/api/agent/runs":
                self._send_json({"runs": service.list_runs()})
                return
            if path.startswith("/api/agent/runs/") and "/cases/" in path and path.endswith("/logs"):
                rest = path[len("/api/agent/runs/"):-len("/logs")]
                run_id, _, case_name = rest.partition("/cases/")
                logs = service.store.get_case_logs(run_id, case_name)
                if logs is None:
                    self._send_json({"error": "case not found"}, 404)
                    return
                lines = []
                for ev in logs:
                    ts = (ev.get("ts") or "")[11:23]
                    level = str(ev.get("level", "info")).upper()
                    lines.append(f"[{ts}] {level:5s} {ev.get('message', '')}")
                body = "\n".join(lines).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Disposition", f'inline; filename="{case_name}.log"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path.startswith("/api/agent/runs/") and path.endswith("/patches"):
                run_id = unquote(path[len("/api/agent/runs/"):-len("/patches")])
                if service.store.get_run(run_id) is None:
                    self._send_json({"error": "run not found"}, 404)
                    return
                self._send_json({"patches": service.list_patches(run_id)})
                return
            if path.startswith("/api/agent/runs/") and "/patches/" in path:
                rest = path[len("/api/agent/runs/"):]
                run_id, _, tail = rest.partition("/patches/")
                run_id = unquote(run_id)
                patch_id, _, suffix = tail.partition("/")
                patch_id = unquote(patch_id)
                if not run_id or not patch_id or suffix not in ("", "download"):
                    self._send_json({"error": "not found"}, 404)
                    return
                detail = service.get_patch(run_id, patch_id)
                if detail is None:
                    self._send_json({"error": "patch not found"}, 404)
                    return
                if suffix == "download":
                    if detail.get("diff") is None:
                        self._send_json({"error": detail.get("diff_error") or "patch file not found"}, 404)
                        return
                    body = str(detail["diff"]).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Disposition", f'attachment; filename="{patch_id}.patch"')
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if detail.get("diff") is None:
                    self._send_json({"error": detail.get("diff_error") or "patch file not found"}, 404)
                    return
                self._send_json({"patch": detail})
                return
            if path.startswith("/api/agent/runs/") and path.endswith("/stream"):
                run_id = path[len("/api/agent/runs/"):-len("/stream")]
                self._stream_events(run_id, last_event_id=int(self.headers.get("Last-Event-ID") or 0))
                return
            if path.startswith("/api/agent/runs/"):
                run_id = path[len("/api/agent/runs/"):]
                run = service.store.get_run(run_id)
                if run is None:
                    self._send_json({"error": "run not found"}, 404)
                    return
                self._send_json({
                    "run": run,
                    "cases": service.store.get_cases(run_id),
                    "events": service.store.get_events(run_id),
                    "patches": service.list_patches(run_id),
                })
                return
            self._send_json({"error": "not found"}, 404)

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/api/projects/active":
                body = self._read_body()
                name = str(body.get("name", "")).strip()
                if not name:
                    self._send_json({"error": "missing project name"}, 400)
                    return
                try:
                    result = service.switch_project(name)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, 404)
                    return
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json(result)
                return
            if path == "/api/project/settings":
                body = self._read_body()
                try:
                    settings = service.update_project_settings(body)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json(settings)
                return
            if path == "/api/cases/batch":
                body = self._read_body()
                try:
                    res = service.update_cases_meta(
                        list(body.get("cases") or []),
                        {"b_version": body.get("b_version", "")},
                    )
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json(res)
                return
            if path.startswith("/api/cases/"):
                name = unquote(path[len("/api/cases/"):])
                body = self._read_body()
                try:
                    detail = service.update_case_meta(name, body)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                if detail is None:
                    self._send_json({"error": "case not found"}, 404)
                    return
                self._send_json(detail)
                return
            if path.startswith("/api/agent/runs/") and "/" not in path[len("/api/agent/runs/"):]:
                run_id = unquote(path[len("/api/agent/runs/"):])
                body = self._read_body()
                tags_val = body.get("tags")
                if isinstance(tags_val, str):
                    tags_list = [t.strip() for t in tags_val.replace("，", ",").split(",") if t.strip()]
                elif isinstance(tags_val, list):
                    tags_list = [str(t).strip() for t in tags_val if str(t).strip()]
                else:
                    tags_list = None
                note_val = body.get("note") if "note" in body else None
                run = service.store.update_run_notes(
                    run_id,
                    note=str(note_val) if note_val is not None else None,
                    tags=tags_list,
                )
                if run is None:
                    self._send_json({"error": "run not found"}, 404)
                    return
                self._send_json({"run": run})
                return
            if path.startswith("/api/environments/"):
                env_id = path[len("/api/environments/"):]
                body = self._read_body()
                try:
                    env = service.update_environment(env_id, body)
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, 404)
                    return
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json({"environment": env})
                return
            self._send_json({"error": "not found"}, 404)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if path.startswith("/api/cases/") and path.endswith("/result/upload"):
                name = unquote(path[len("/api/cases/"):-len("/result/upload")])
                length = int(self.headers.get("Content-Length") or 0)
                ctype = self.headers.get("Content-Type", "")
                raw = self.rfile.read(length) if length > 0 else b""
                status = ""
                note = ""
                prefix = ""
                result_filename = ""
                result_data = b""
                log_filename = ""
                log_data = b""
                if "multipart/form-data" in ctype:
                    fields = _parse_multipart_fields(raw, _content_type_boundary(ctype))
                    status = fields.get("status", b"").decode("utf-8", errors="replace")
                    note = fields.get("note", b"").decode("utf-8", errors="replace")
                    prefix = fields.get("prefix", b"").decode("utf-8", errors="replace")
                    log_data = fields.get("log", b"")
                    log_filename = fields.get("__filename__log__", b"").decode("utf-8", errors="replace")
                    if not log_data and fields.get("log_text"):
                        log_data = fields["log_text"]
                        log_filename = "manual.log"
                    result_data = fields.get("result", b"")
                    result_filename = fields.get("__filename__result__", b"").decode("utf-8", errors="replace")
                else:
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        body = {}
                    status = str(body.get("status", ""))
                    note = str(body.get("note", ""))
                    prefix = str(body.get("prefix", ""))
                    if body.get("log_text"):
                        log_data = str(body["log_text"]).encode("utf-8")
                        log_filename = str(body.get("log_filename") or "manual.log")
                    if body.get("log_base64"):
                        import base64
                        log_data = base64.b64decode(body["log_base64"])
                        log_filename = str(body.get("log_filename") or "manual.log")
                    if body.get("result_base64"):
                        import base64
                        result_data = base64.b64decode(body["result_base64"])
                        result_filename = str(body.get("result_filename") or "result.csv")
                try:
                    res = service.upload_case_result(
                        name, status=status,
                        result_filename=result_filename, result_data=result_data,
                        log_filename=log_filename, log_data=log_data,
                        note=note, prefix=prefix or None,
                    )
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                except Exception as exc:  # noqa: BLE001
                    self._send_json({"error": f"解析失败: {type(exc).__name__}: {exc}"}, 400)
                    return
                if res is None:
                    self._send_json({"error": "case not found"}, 404)
                    return
                self._send_json(res, 202)
                return
            if path == "/api/agent/run":
                body = self._read_body()
                cases = body.get("cases") or None
                if isinstance(cases, str):
                    cases = [c.strip() for c in cases.split(",") if c.strip()]
                try:
                    res = service.start_run(cases, sim=body.get("sim"),
                                            client_id=self._client_id(),
                                            faults=body.get("faults"),
                                            environment_id=body.get("environment_id"),
                                            prefix=body.get("prefix") or body.get("run_prefix"))
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json(res, 202)
                return
            if path.startswith("/api/agent/runs/") and "/patches/" in path and path.endswith("/apply"):
                rest = path[len("/api/agent/runs/"):-len("/apply")]
                run_id, _, tail = rest.partition("/patches/")
                run_id, patch_id = unquote(run_id), unquote(tail)
                if not run_id or not patch_id:
                    self._send_json({"error": "not found"}, 404)
                    return
                from ..agent.edit_gateway import PatchApplyError
                try:
                    result = service.apply_patch(run_id, patch_id, actor=self._client_id() or "")
                except PatchApplyError as exc:
                    self._send_json({"error": str(exc)}, exc.status_code)
                    return
                self._send_json({"ok": True, **result})
                return
            if path.startswith("/api/agent/runs/") and path.endswith("/cancel"):
                run_id = path[len("/api/agent/runs/"):-len("/cancel")]
                ok = service.cancel_run(run_id)
                self._send_json({"cancelled": ok}, 200 if ok else 404)
                return
            if path == "/api/knowledge/folder":
                body = self._read_body()
                rel = str(body.get("path", "")).strip()
                scope = body.get("scope")
                if not rel:
                    self._send_json({"error": "missing path"}, 400)
                    return
                try:
                    service.knowledge_mkdir(rel, scope, actor=KNOWLEDGE_EDITOR_PROFILE)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json({"ok": True, "path": rel.strip().strip("/")})
                return
            if path == "/api/knowledge/folder/delete":
                body = self._read_body()
                rel = str(body.get("path", "")).strip()
                scope = body.get("scope")
                try:
                    ok = (service.knowledge_rmdir(rel, scope, actor=KNOWLEDGE_EDITOR_PROFILE)
                          if rel else False)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json({"deleted": ok}, 200 if ok else 404)
                return
            if path == "/api/knowledge/file":
                body = self._read_body()
                rel = str(body.get("path", "")).strip()
                scope = body.get("scope")
                if not rel:
                    self._send_json({"error": "missing path"}, 400)
                    return
                try:
                    service.knowledge_write(rel, str(body.get("content", "")), scope,
                                            actor=KNOWLEDGE_EDITOR_PROFILE,
                                            expected_version=body.get("version"))
                except KnowledgeConflict as exc:
                    self._send_json({"error": str(exc), "conflict": True}, 409)
                    return
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json({"ok": True, "path": rel,
                                 "version": service.knowledge_version(rel, scope) or ""})
                return
            if path == "/api/knowledge/upload":
                length = int(self.headers.get("Content-Length") or 0)
                ctype = self.headers.get("Content-Type", "")
                boundary = None
                if "multipart/form-data" in ctype:
                    for part in ctype.split(";")[1:]:
                        k, _, v = part.strip().partition("=")
                        if k.lower() == "boundary":
                            boundary = v.strip('"')
                raw = self.rfile.read(length) if length > 0 else b""
                rel = ""
                data = b""
                if boundary:
                    rel, data = _parse_multipart(raw, boundary.encode("utf-8"))
                if not rel:
                    rel = str(qs_get(self.path, "path") or "")
                if not rel:
                    self._send_json({"error": "missing path"}, 400)
                    return
                scope = str(qs_get(self.path, "scope") or "") or None
                version = qs_get(self.path, "version")
                try:
                    service.knowledge_upload(rel, data, scope, actor=KNOWLEDGE_EDITOR_PROFILE,
                                             expected_version=version)
                except KnowledgeConflict as exc:
                    self._send_json({"error": str(exc), "conflict": True}, 409)
                    return
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json({"ok": True, "path": rel, "size": len(data),
                                 "version": service.knowledge_version(rel, scope) or ""})
                return
            if path == "/api/knowledge/delete":
                body = self._read_body()
                rel = str(body.get("path", "")).strip()
                ok = (service.knowledge_delete(rel, body.get("scope"),
                                               actor=KNOWLEDGE_EDITOR_PROFILE,
                                               expected_version=body.get("version"))
                      if rel else False)
                self._send_json({"deleted": ok}, 200 if ok else 404)
                return
            if path == "/api/environments":
                body = self._read_body()
                try:
                    env = service.create_environment(body)
                except (ValueError, KeyError) as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json({"environment": env}, 201)
                return
            if path.startswith("/api/environments/") and path.endswith("/activate"):
                env_id = path[len("/api/environments/"):-len("/activate")]
                try:
                    env = service.activate_environment(env_id)
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, 404)
                    return
                self._send_json({"environment": env, "ok": True})
                return
            if path.startswith("/api/environments/") and path.endswith("/duplicate"):
                env_id = path[len("/api/environments/"):-len("/duplicate")]
                try:
                    env = service.duplicate_environment(env_id)
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, 404)
                    return
                self._send_json({"environment": env}, 201)
                return
            if path.startswith("/api/environments/") and path.endswith("/check"):
                env_id = path[len("/api/environments/"):-len("/check")]
                try:
                    result = service.check_environment(env_id)
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, 404)
                    return
                self._send_json(result)
                return
            if path.startswith("/api/environments/") and path.endswith("/delete"):
                env_id = path[len("/api/environments/"):-len("/delete")]
                ok = service.delete_environment(env_id)
                self._send_json({"deleted": ok,
                                 "active_id": service.environment_store.active_id()
                                 if service.environment_store else None},
                                200 if ok else 404)
                return
            if path.startswith("/api/environments/"):
                env_id = path[len("/api/environments/"):]
                body = self._read_body()
                try:
                    env = service.update_environment(env_id, body)
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, 404)
                    return
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json({"environment": env})
                return
            if path == "/api/settings/llm/discover":
                body = self._read_body()
                cid = self._client_id()
                try:
                    models = service.discover_llm_models(body, cid)
                except Exception as exc:  # noqa: BLE001
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json({"models": models})
                return
            if path == "/api/settings/llm":
                body = self._read_body()
                cid = self._client_id()
                service.save_llm_config(body, cid)
                self._send_json({"ok": True, "llm": service.llm_status(cid)})
                return
            if path == "/api/chat/stream":
                body = self._read_body()
                message = str(body.get("message", "")).strip()
                if not message:
                    self._send_json({"error": "missing message"}, 400)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()

                def _emit(ev: dict[str, Any]) -> None:
                    try:
                        payload = json.dumps(ev, ensure_ascii=False, default=str)
                        self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass

                try:
                    conv_id = body.get("conversation_id")
                    conv_id = int(conv_id) if str(conv_id or "").isdigit() else None
                    res = service.handle_chat_stream(
                        message, _emit, use_ai=body.get("use_ai", True),
                        client_id=self._client_id(),
                        conversation_id=conv_id,
                    )
                    _emit({"type": "done", "result": res})
                except Exception as exc:  # noqa: BLE001
                    _emit({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
                return
            if path == "/api/chat":
                body = self._read_body()
                message = str(body.get("message", "")).strip()
                if not message:
                    self._send_json({"error": "missing message"}, 400)
                    return
                conv_id = body.get("conversation_id")
                conv_id = int(conv_id) if str(conv_id or "").isdigit() else None
                res = service.handle_chat(message, use_ai=body.get("use_ai", True),
                                          client_id=self._client_id(),
                                          conversation_id=conv_id)
                self._send_json(res)
                return
            if path == "/api/chat/conversations":
                body = self._read_body()
                conv = service.store.create_conversation(str(body.get("title") or "新对话"))
                self._send_json({"conversation": conv})
                return
            if path == "/api/chat/conversations/delete":
                body = self._read_body()
                cid = body.get("id")
                ok = service.store.delete_conversation(int(cid)) if cid is not None else False
                self._send_json({"deleted": ok,
                                 "current_id": service.store.latest_conversation_id()},
                                200 if ok else 404)
                return
            if path == "/api/chat/clear":
                body = self._read_body()
                cid = body.get("conversation_id")
                cid = int(cid) if str(cid or "").isdigit() else None
                service.store.clear_chat(cid)
                self._send_json({"ok": True})
                return
            self._send_json({"error": "not found"}, 404)

        def _stream_events(self, run_id: str, last_event_id: int = 0) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            sent_seq = last_event_id
            deadline = time.time() + 900
            try:
                while time.time() < deadline:
                    run = service.store.get_run(run_id)
                    events = service.store.get_events(run_id)
                    for ev in events:
                        if ev["seq"] > sent_seq:
                            payload = json.dumps(ev, ensure_ascii=False, default=str)
                            self.wfile.write(f"id: {ev['seq']}\nevent: agent\ndata: {payload}\n\n".encode("utf-8"))
                            self.wfile.flush()
                            sent_seq = ev["seq"]
                    if run is None:
                        break
                    if run.get("finished_at"):
                        finished = json.dumps({"run_id": run_id, "status": run["status"],
                                               "verdict": run.get("verdict")})
                        self.wfile.write(f"event: done\ndata: {finished}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        break
                    time.sleep(0.3)
            except (BrokenPipeError, ConnectionResetError):
                pass

    return Handler


def serve_web(config: PlatformConfig, *, host: str = "127.0.0.1", port: int = 8080,
              data_dir: Path | None = None, knowledge_dir: Path | None = None) -> None:
    data = Path(data_dir) if data_dir else Path("var") / "web"
    service = AgentService(config, data_dir=data, knowledge_dir=knowledge_dir)
    try:
        httpd = ThreadingHTTPServer((host, port), _make_handler(service))
    except OSError as exc:
        service.store.close()
        if exc.errno == errno.EADDRINUSE:
            print(
                f"启动失败：端口 {port} 已被占用（{host}:{port}）。\n"
                f"  1) 查看占用进程：lsof -iTCP:{port} -sTCP:LISTEN -P -n\n"
                f"  2) 停止占用进程后重试，或改用其他端口：swarmtest web --port {port + 1}",
                file=sys.stderr,
            )
            raise SystemExit(1) from None
        print(f"启动失败：无法监听 {host}:{port}：{exc}", file=sys.stderr)
        raise SystemExit(1) from None
    bound_port = httpd.server_address[1]
    print(f"SwarmTest 工作台: http://{host}:{bound_port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        service.store.close()


def qs_get(raw_path: str, key: str) -> str | None:
    vals = parse_qs(urlparse(raw_path).query).get(key)
    return vals[0] if vals else None


def _content_type_boundary(ctype: str) -> bytes:
    for part in ctype.split(";")[1:]:
        k, _, v = part.strip().partition("=")
        if k.lower() == "boundary":
            return v.strip('"').encode("utf-8")
    return b""


def _parse_multipart_fields(raw: bytes, boundary: bytes) -> dict[str, bytes]:
    """Parse multipart/form-data into {field_name: raw_bytes}."""
    fields: dict[str, bytes] = {}
    if not boundary:
        return fields
    delim = b"--" + boundary
    for part in raw.split(delim):
        if b"\r\n\r\n" not in part:
            continue
        head, _, body = part.partition(b"\r\n\r\n")
        if body.endswith(b"\r\n"):
            body = body[:-2]
        header_text = head.decode("utf-8", errors="replace")
        marker = 'name="'
        if marker not in header_text:
            continue
        name = header_text.split(marker, 1)[1].split('"', 1)[0]
        fields[name] = body
        fmarker = 'filename="'
        if fmarker in header_text:
            fname = header_text.split(fmarker, 1)[1].split('"', 1)[0]
            fields[f"__filename__{name}__"] = fname.encode("utf-8")
    return fields


def _parse_multipart(raw: bytes, boundary: bytes) -> tuple[str, bytes]:
    delim = b"--" + boundary
    rel = ""
    data = b""
    for part in raw.split(delim):
        if b"\r\n\r\n" not in part:
            continue
        head, _, body = part.partition(b"\r\n\r\n")
        if body.endswith(b"\r\n"):
            body = body[:-2]
        header_text = head.decode("utf-8", errors="replace")
        marker = 'name="'
        if marker not in header_text:
            continue
        name = header_text.split(marker, 1)[1].split('"', 1)[0]
        if name == "path":
            rel = body.decode("utf-8", errors="replace").strip()
        elif name == "file":
            data = body
    return rel, data
