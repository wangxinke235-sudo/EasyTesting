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
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from ..agent.runner import AgentRunner, make_agent_runner
from ..agent.store import AgentStore, new_agent_run_id
from ..cases import registry as case_registry
from ..framework.config import PlatformConfig
from ..framework.knowledge import KnowledgeBase, DEFAULT_KNOWLEDGE_DIR
from ..framework.runtime_env import prepare_sim

STATIC_DIR = Path(__file__).resolve().parent / "static"


class AgentService:
    """Owns the agent database and active background runs."""

    def __init__(self, config: PlatformConfig, *, data_dir: Path,
                 knowledge_dir: Path | None = None, registry: Any = None) -> None:
        self.config = config
        self._registry = registry
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = AgentStore(self.data_dir / "agent.db")
        if knowledge_dir:
            self.knowledge_dir = Path(knowledge_dir)
        else:
            try:
                from ..framework.project import load_project
                kd = load_project().knowledge_dir
                self.knowledge_dir = kd if kd.is_dir() else DEFAULT_KNOWLEDGE_DIR
            except FileNotFoundError:
                self.knowledge_dir = DEFAULT_KNOWLEDGE_DIR
        self._runners: dict[str, AgentRunner] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

    def knowledge_summary(self) -> dict[str, Any] | None:
        try:
            return KnowledgeBase.load(self.knowledge_dir).summary()
        except FileNotFoundError:
            return None

    def knowledge_search(self, query: str) -> list[dict[str, Any]]:
        try:
            return KnowledgeBase.load(self.knowledge_dir).search(query, limit=20)
        except FileNotFoundError:
            return []

    def start_run(self, case_names: list[str] | None = None, *,
                  sim: bool | None = None) -> dict[str, Any]:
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
        run_id = new_agent_run_id()

        # deep-copy config so simulator redirection does not leak between runs
        import copy
        cfg = copy.deepcopy(self.config)
        runner = make_agent_runner(cfg, store=self.store, run_id=run_id,
                                   knowledge_dir=self.knowledge_dir)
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
            if path in ("/", "/index.html"):
                self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
                return
            if path == "/api/health":
                self._send_json({"ok": True, "dut_id": service.config.dut_id})
                return
            if path == "/api/cases":
                if service._registry is not None:
                    all_cases = service._registry.cases
                else:
                    case_registry.reload_registry()
                    all_cases = case_registry.ALL_CASES
                self._send_json([
                    {"name": c.name, "title": c.title, "tags": list(c.tags),
                     "description": getattr(c, "description", "")}
                    for c in all_cases
                ])
                return
            if path == "/api/knowledge/summary":
                self._send_json({"knowledge": service.knowledge_summary()})
                return
            if path == "/api/knowledge/search":
                q = (qs.get("q") or [""])[0]
                self._send_json({"query": q, "hits": service.knowledge_search(q)})
                return
            if path == "/api/agent/runs":
                self._send_json({"runs": service.store.list_runs()})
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
                })
                return
            self._send_json({"error": "not found"}, 404)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/api/agent/run":
                body = self._read_body()
                cases = body.get("cases") or None
                if isinstance(cases, str):
                    cases = [c.strip() for c in cases.split(",") if c.strip()]
                try:
                    res = service.start_run(cases, sim=body.get("sim"))
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json(res, 202)
                return
            if path.startswith("/api/agent/runs/") and path.endswith("/cancel"):
                run_id = path[len("/api/agent/runs/"):-len("/cancel")]
                ok = service.cancel_run(run_id)
                self._send_json({"cancelled": ok}, 200 if ok else 404)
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
    httpd = ThreadingHTTPServer((host, port), _make_handler(service))
    print(f"FPGA 自动化测试工作台: http://{host}:{port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        service.store.close()
