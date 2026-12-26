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
import mimetypes
import re
from ..agent.access import Access, Denied, authenticate
from .knowledge_writer import edit
import sys
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from ..agent import archive, recovery, repair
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


class AgentService:
    """Owns the agent database and active background runs."""

    def __init__(self, config: PlatformConfig, *, data_dir: Path,
                 knowledge_dir: Path | None = None, registry: Any = None) -> None:
        self.config = config
        self._registry = registry
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = AgentStore(self.data_dir / "agent.db")
        from ..framework.project import load_project
        try:
            self.workspace = load_project()
        except FileNotFoundError:
            self.workspace = None
        self.project = self.workspace.name if self.workspace else "local"
        self.store._execute("INSERT OR IGNORE INTO settings VALUES ('bound_project', ?)",
                            (json.dumps(self.project),))
        self.store._conn.commit()
        if self.store.get_setting("bound_project") != self.project:
            self.store.close()
            raise ValueError("PROJECT_DATA_DIR_MISMATCH")
        recovery.recover(self.store, archive.publish)
        self.store.mark_interrupted_runs()
        if knowledge_dir:
            self.knowledge_dir = Path(knowledge_dir)
        else:
            self.knowledge_dir = self.workspace.knowledge_dir if self.workspace else DEFAULT_KNOWLEDGE_DIR
        self.common_knowledge_dir = Path(COMMON_KNOWLEDGE_DIR)
        self._runners: dict[str, AgentRunner] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()
        self._env_store = None
        self.environment_store = self._resolve_environment_store()

    # ---- platform / environment management ------------------------------
    def _resolve_environment_store(self):
        from ..framework.environment import EnvironmentStore
        if self.workspace:
            return EnvironmentStore(self.workspace.root, self.workspace.name)
        return None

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
        summary.pop("root", None)
        summary.pop("common_root", None)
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
            if not p.is_file() or p.is_symlink() or p.name.startswith("."):
                continue
            rel = p.relative_to(root).as_posix()
            st = p.stat()
            out.append({
                "path": rel, "name": p.name, "size": st.st_size,
                "modified": int(st.st_mtime),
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

    def knowledge_mkdir(self, rel, scope=None, *, access=None):
        return edit(self, access, "mkdir", rel, scope)

    def knowledge_rmdir(self, rel, scope=None, *, access=None):
        return edit(self, access, "rmdir", rel, scope)

    def knowledge_path(self, rel: str, scope: str | None = None) -> Path | None:
        root = self.knowledge_root(scope).resolve()
        target = (root / rel).resolve()
        if Path(rel).is_absolute() or target != (root / rel) or target.is_symlink():
            return None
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

    def knowledge_write(self, rel, content, scope=None, *, access=None):
        return edit(self, access, "save", rel, scope, content.encode("utf-8"))

    def knowledge_upload(self, rel, data, scope=None, *, access=None):
        return edit(self, access, "upload", rel, scope, data)

    def knowledge_delete(self, rel, scope=None, *, access=None):
        return edit(self, access, "delete", rel, scope)

    def visible_runs(self, access):
        return [r for r in self.store.list_runs() if self.can_view(r, access)]

    def can_view(self, run, access):
        meta = run["meta"]
        owner = meta.get("access") or {}
        return (access.project == self.project == owner.get("project", self.project)
                and (not meta.get("source_run_id") or "patch" in access.actions))

    def start_repair(self, source, access, body):
        run = self.store.get_run(source)
        code = repair.reason(self, access, run)
        if not code and (set(body) != {"case_id", "sim", "targets"} or body.get("sim") is not True
                         or body.get("targets") != ["case", "firmware"]
                         or run["meta"]["cases"] != [body.get("case_id")]):
            code = "INVALID_REPAIR_SCOPE"
        if code:
            self.store.audit(access, "repair", code)
            raise Denied(code)
        ticket = access.narrow("repair", task=new_agent_run_id(), environment="sim")
        return repair.Experiment(self, ticket, body["case_id"], run).start()

    def start_run(self, case_names: list[str] | None = None, *,
                  sim: bool | None = None, client_id: str | None = None,
                  faults: list[dict[str, Any]] | None = None,
                  environment_id: str | None = None, access: Access | None = None) -> dict[str, Any]:
        if not access or access.project != self.project:
            raise Denied("RUN_DENIED")
        if sim is not None and type(sim) is not bool:
            raise ValueError("INVALID_SIM_FLAG")
        if case_names is not None and (not isinstance(case_names, list)
                                       or not all(isinstance(n, str) for n in case_names)):
            raise ValueError("INVALID_CASE")
        access.require("run", "RUN_DENIED")
        isolated = access.source == "chat"
        if not case_names and repair.policy(self).get("cases"):
            names = list(self._case_index()[1])
            if len(names) == 1:
                case_names = names
        if (case_names and len(case_names) == 1
                and case_names[0] in repair.policy(self).get("cases", {})):
            if (sim is not True or environment_id or faults
                    or (self.environment_store and self.environment_store.active())):
                raise Denied("SIM_ONLY")
            ticket = access.narrow(access.source, task=new_agent_run_id(), environment="sim")
            ticket = replace(ticket, actions=ticket.actions.intersection({"read", "run"}))
            return repair.Experiment(self, ticket, case_names[0]).start()
        if isolated:
            from ..agent.sandbox import available
            available()
            all_cases, by_name, _ = self._case_index()
        elif self._registry is not None:
            all_cases, by_name = self._registry.cases, self._registry.by_name
        else:
            registry = self.workspace.load_cases() if self.workspace else case_registry.case_metadata(None)
            all_cases, by_name = registry.cases, registry.by_name
        if case_names:
            unknown = [n for n in case_names if n not in by_name]
            if unknown:
                raise ValueError(f"unknown cases: {unknown}")
            cases = [by_name[n] for n in case_names]
        else:
            cases = list(all_cases)
        if any(not re.fullmatch(r"[\w.-]{1,100}", c.name) or c.name.startswith(".") for c in cases):
            raise ValueError("INVALID_CASE")
        run_id = new_agent_run_id()

        # deep-copy config so simulator redirection does not leak between runs
        import copy
        env_used = None
        store = self.environment_store
        if store is not None and not isolated:
            env = store.get(environment_id) if environment_id else store.active()
            if env is not None:
                env_used = env
        if env_used is not None:
            cfg = store.overlay_config(self.config, env_used)
        else:
            cfg = copy.deepcopy(self.config)
        if isolated:
            cfg = PlatformConfig(ftp={}, sim={"autostart": True}, case_options=cfg.case_options)
            sim = True
        if environment_id and env_used is None:
            raise Denied("INVALID_ENVIRONMENT")
        if not sim and not total_is_sim(cfg):
            access.require("hardware", "HARDWARE_DENIED")
        access = access.narrow(access.source, task=run_id,
                               environment=env_used.id if env_used else ("sim" if sim or total_is_sim(cfg) else "hardware"))
        # Runners can execute the selected test and diagnose, never edit or repair.
        access = replace(access, actions=access.actions.intersection({"read", "run", "hardware"}))
        # per-tab LLM override takes precedence over environment/project config
        cfg.llm = {**(cfg.llm or {}), **self.effective_llm_config(client_id)}
        if faults:
            cfg.sim = dict(cfg.sim or {})
            cfg.sim["faults"] = faults
        runner = make_agent_runner(cfg, store=self.store, run_id=run_id,
                                   knowledge_dir=self.knowledge_dir,
                                   environment=env_used.to_dict(redact=True) if env_used else None)
        runner.access = access
        runner.reserve(cases)
        with self._lock:
            self._runners[run_id] = runner

        def _worker() -> None:
            try:
                async def _go() -> None:
                    sim_server = None if isolated else await prepare_sim(cfg, force_sim=bool(sim))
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
        reg = self._registry or case_registry.case_metadata(self.workspace)
        all_cases, by_name = reg.cases, reg.by_name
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

    def handle_chat_stream(self, message, emit, **kwargs):
        return self.handle_chat(message, emit=emit, **kwargs)

    def handle_chat(self, message: str, *, use_ai=True, client_id=None,
                    conversation_id=None, emit=None, access=None):
        from ..agent.chat_agent import ChatPorts, ChatToolbox, run_chat_agent
        from ..agent.llm import LlmClient, LlmConfig, LlmError
        if not access:
            access = authenticate(self.project, None)
        if access.project != self.project:
            raise Denied("ACCESS_DENIED")
        access = access.narrow("chat", environment="sim")
        access.require("read")
        _, by_name, tags = self._case_index()
        user_msg = self.store.add_chat("user", message, conversation_id=conversation_id)
        new_conv = self._new_conversation_reply(message, user_msg, conversation_id)
        if new_conv is not None:
            return new_conv

        def refuse(code):
            self.store.audit(access, "chat.tool", code)
            text = code + " · 对话仅能查询资料和运行获授权的模拟测试。知识库修改请生成 Markdown 草稿，由有权限的人到知识库页确认保存。"
            reply = self.store.add_chat("assistant", text, conversation_id=user_msg["conversation_id"])
            return dict(message=user_msg, reply=reply, intent="denied", error=code,
                        conversation_id=user_msg["conversation_id"])

        if (re.search(r"补进|写入|更新|修改|删除|添加到|保存|上传|改写|追加|新建|覆盖", message)
                and re.search(r"知识库|文档|寄存器|公共库|项目库", message)):
            return refuse("KB_WRITE_DENIED")
        if re.search(r"隔离修复|自动修复|改码|刷写|应用补丁", message):
            return refuse("REPAIR_DENIED")

        ports = ChatPorts(self._case_index,
                          lambda names: self.start_run(names, sim=True, client_id=client_id, access=access),
                          lambda: self.visible_runs(access), self.store.get_cases,
                          self.knowledge_search, self.knowledge_files, self.knowledge_read,
                          lambda: self.store.audit(access, "chat.tool", "KB_WRITE_DENIED"))
        cfg = LlmConfig.from_dict(self.effective_llm_config(client_id))
        if use_ai and cfg.usable and access.actor != "anonymous":
            history = [m for m in self.store.chat_history(
                limit=24, conversation_id=user_msg["conversation_id"]) if m["id"] != user_msg["id"]]
            toolbox = ChatToolbox(ports)
            try:
                result = run_chat_agent(message, history, toolbox, LlmClient(cfg), on_event=emit)
            except (LlmError, ValueError, TypeError, AttributeError):
                if toolbox.last_run_id:
                    from ..agent.chat_agent import ChatResult
                    result = ChatResult("已启动运行 " + toolbox.last_run_id, toolbox.last_run_id)
                else:
                    result = None
                    if emit:
                        emit({"type": "error", "error": "AI 调用失败，已使用规则指令"})
            if result:
                topic = _chat_topic("ai", message=message, tool_calls=result.tool_calls)
                self._apply_topic(user_msg, topic)
                reply = self.store.add_chat("assistant", result.reply, result.run_id, topic=topic,
                                            conversation_id=user_msg["conversation_id"])
                return dict(message=user_msg, reply=reply, intent="ai", ai_used=True,
                            tool_calls=result.tool_calls, topic=topic, run_id=result.run_id,
                            conversation_id=user_msg["conversation_id"])
        try:
            return self._rule_chat(message, user_msg, by_name, tags, ports)
        except Denied as exc:
            return refuse(str(exc))

    def _rule_chat(self, message: str, user_msg: dict[str, Any],
                   by_name: dict[str, Any], tags: dict[str, list[str]],
                   ports) -> dict[str, Any]:
        from ..agent.chat import classify_intent
        intent = classify_intent(message, list(by_name), tags)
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
                started = ports.start(names or None)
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
                runs = ports.runs()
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
                started = ports.start(names)
                extra["run_id"] = started["run_id"]
                extra["cases"] = started["cases"]
                if "重新运行" not in reply:
                    reply = f"将运行并定位：{', '.join(names)}\n已启动运行 {started['run_id']}"
            elif names:
                started = ports.start(names)
                extra["run_id"] = started["run_id"]
                extra["cases"] = started["cases"]
                reply = f"{reply}\n已启动运行 {started['run_id']}"
        elif intent.action == "status":
            runs = ports.runs()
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
    def guarded(handle):
        def request(self):
            path = urlparse(self.path).path
            try:
                self.access = authenticate(service.project, self.headers.get("Authorization"))
                self.access.require("read")
                requested_project = qs_get(self.path, "project")
                if requested_project and requested_project != service.project:
                    raise Denied("ACCESS_DENIED")
                if self.command != "GET":
                    origin = self.headers.get("Origin")
                    if (self.headers.get("Sec-Fetch-Site") == "cross-site" or
                            (origin and urlparse(origin).netloc != self.headers.get("Host"))):
                        raise Denied("ORIGIN_DENIED")
                    if (path.startswith(("/api/environments", "/api/settings/"))
                            or path in ("/api/chat/clear", "/api/chat/conversations/delete")):
                        self.access.require("manage")
                    if path.endswith("/cancel"):
                        self.access.require("run")
                if path.startswith("/api/agent/runs/"):
                    rid = path.split("/")[4]
                    run = service.store.get_run(rid)
                    if (not run or not service.can_view(run, self.access)
                            or ("/patches" in path and "patch" not in self.access.actions)):
                        return self._send_json({"error": "not found"}, 404)
                return handle(self)
            except Denied as exc:
                if str(exc) == "RESOURCE_BUSY":
                    return self._send_json({"error": "RESOURCE_BUSY"}, 409)
                service.store.audit(getattr(self, "access", None), "http", str(exc))
                return self._send_json({"error": str(exc)}, 401 if str(exc) == "AUTH_REQUIRED" else 403)
            except (TypeError, ValueError):
                return self._send_json({"error": "INVALID_REQUEST"}, 400)
        return request

    class Handler(BaseHTTPRequestHandler):
        server_version = "FpgaAutotest/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet
            pass

        def _send_json(self, obj: Any, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            if status == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="EasyTesting"')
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
                if isinstance(data, dict) and data.get("project", service.project) != service.project:
                    raise Denied("ACCESS_DENIED")
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                return {}

        @guarded
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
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
                                 "environment": active_env})
                return
            if path == "/api/cases":
                all_cases, _, _ = service._case_index()
                self._send_json([
                    {"name": c.name, "title": c.title, "tags": list(c.tags),
                     "description": getattr(c, "description", ""),
                     "category": getattr(c, "category", "") or ""}
                    for c in all_cases
                ])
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
                self._send_json({"path": rel, "content": content})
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
                self._send_json({"runs": service.visible_runs(self.access)})
                return
            match = re.fullmatch(r"/api/agent/runs/([^/]+)/patches(?:/([a-f0-9]{32})(/download)?)?", path)
            if match:
                run_id, pid, download = match.groups()
                if not pid:
                    self._send_json(archive.summary(service.store, run_id, qs.get("case", [None])[0]))
                    return
                try:
                    payload = archive.patch_response(service.store, run_id, pid, bool(download))
                except OSError:
                    self._send_json({"error": "not found"}, 404)
                    return
                if not download:
                    self._send_json(payload)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{pid}.patch"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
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
                if run.get("verdict") == "fail" and not run["meta"].get("source_run_id"):
                    run["repair_disabled"] = repair.reason(service, self.access, run)
                    if run["repair_disabled"] is None:
                        run["repair_targets"] = repair.grants_for(service, run["meta"]["cases"][0])
                if "patch" in self.access.actions:
                    run["diagnostics"] = archive.summary(service.store, run_id)
                self._send_json({
                    "run": run,
                    "cases": service.store.get_cases(run_id),
                    "events": service.store.get_events(run_id),
                })
                return
            self._send_json({"error": "not found"}, 404)

        @guarded
        def do_PUT(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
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

        @guarded
        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            match = re.fullmatch(r"/api/agent/runs/([^/]+)/repair", path)
            if match:
                self._send_json(service.start_repair(match[1], self.access, self._read_body()), 202)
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
                                            environment_id=body.get("environment_id"), access=self.access)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json(res, 202)
                return
            if path.startswith("/api/agent/runs/") and path.endswith("/cancel"):
                run_id = path[len("/api/agent/runs/"):-len("/cancel")]
                run = service.store.get_run(run_id)
                if run and run["meta"].get("source_run_id"):
                    self.access.require("repair")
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
                    service.knowledge_mkdir(rel, scope, access=self.access)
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
                    ok = service.knowledge_rmdir(rel, scope, access=self.access) if rel else False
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
                    service.knowledge_write(rel, str(body.get("content", "")), scope, access=self.access)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json({"ok": True, "path": rel})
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
                try:
                    service.knowledge_upload(rel, data, scope, access=self.access)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                self._send_json({"ok": True, "path": rel, "size": len(data)})
                return
            if path == "/api/knowledge/delete":
                body = self._read_body()
                rel = str(body.get("path", "")).strip()
                ok = service.knowledge_delete(rel, body.get("scope"), access=self.access) if rel else False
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
                        conversation_id=conv_id, access=self.access,
                    )
                    _emit({"type": "done", "result": res})
                except Exception:
                    _emit({"type": "error", "error": "CHAT_FAILED"})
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
                                          conversation_id=conv_id, access=self.access)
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
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            sent_seq = last_event_id
            deadline = time.time() + 900
            try:
                while time.time() < deadline:
                    try:
                        current = authenticate(service.project, self.headers.get("Authorization"))
                    except Denied:
                        break
                    run = service.store.get_run(run_id)
                    if not run or not service.can_view(run, current):
                        break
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
                f"  2) 停止占用进程后重试，或改用其他端口：autotest web --port {port + 1}",
                file=sys.stderr,
            )
            raise SystemExit(1) from None
        print(f"启动失败：无法监听 {host}:{port}：{exc}", file=sys.stderr)
        raise SystemExit(1) from None
    bound_port = httpd.server_address[1]
    print(f"自动化测试工作台: http://{host}:{bound_port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        for rid in list(service._runners):
            service.cancel_run(rid)
        for thread in list(service._threads.values()):
            thread.join()
        service.store.close()


def qs_get(raw_path: str, key: str) -> str | None:
    vals = parse_qs(urlparse(raw_path).query).get(key)
    return vals[0] if vals else None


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
