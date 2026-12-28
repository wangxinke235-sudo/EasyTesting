"""CIDA/TEPManager executor agent: HTTP listener, serial worker, TEP lifecycle."""
from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..agent.store import AgentStore
from ..framework.project import load_project
from .client import CidaApi
from .protocol import (
    DEFAULT_AGENT_PORT, DEFAULT_KEEPALIVE_INTERVAL_S, CidaTask,
    clip_text, error_response, extract_request_id, success_response,
)
from .runner import (
    CidaCaseOutcome, CidaTaskOutcome, CidaTaskRunner, normalize_script_max_runtime,
)
from .server import create_http_server

logger = logging.getLogger("swarmtest.cida.agent")


@dataclass
class _PendingTask:
    task: CidaTask
    stop_event: threading.Event = field(default_factory=threading.Event)


class CidaAgent:
    def __init__(
        self,
        *,
        store: AgentStore | None = None,
        data_dir: str | Path = "var/web",
        project: str | None = None,
        config_path: str | Path | None = None,
        environment_id: str | None = None,
        force_sim: bool = False,
        case_aliases: dict[str, str] | None = None,
        script_max_runtime: float | None = None,
        run_root: str | Path | None = None,
        host: str | None = None,
        port: int | None = None,
        manager_url: str | None = None,
        advertise_host: str | None = None,
        register: bool | None = None,
        registration: dict[str, Any] | None = None,
        request_timeout_s: float | None = None,
        request_retries: int | None = None,
        request_retry_delay_s: float | None = None,
        keepalive_interval_s: float | None = None,
    ) -> None:
        cida_cfg, project_name = self._read_project_cida_config(project)
        self.project = project
        self.project_name = project_name
        self.config_path = Path(config_path) if config_path else None
        self.run_root = Path(run_root) if run_root else None
        self.force_sim = bool(force_sim or cida_cfg.get("sim") or cida_cfg.get("force_sim"))

        env_cfg = cida_cfg.get("environment")
        self.environment_id = (
            environment_id if environment_id is not None
            else (str(env_cfg) if env_cfg else None)
        )

        aliases: dict[str, str] = {}
        raw_aliases = cida_cfg.get("case_aliases")
        if isinstance(raw_aliases, dict):
            aliases.update({str(k): str(v) for k, v in raw_aliases.items() if k and v})
        if case_aliases:
            aliases.update({str(k): str(v) for k, v in case_aliases.items() if k and v})
        self.case_aliases = aliases
        raw_script_max_runtime = (
            script_max_runtime if script_max_runtime is not None
            else cida_cfg.get("script_max_runtime")
        )
        self.script_max_runtime = normalize_script_max_runtime(raw_script_max_runtime)

        self.host = str(host if host is not None else cida_cfg.get("host") or "0.0.0.0")
        port_value = port if port is not None else cida_cfg.get("port", DEFAULT_AGENT_PORT)
        self.port = int(port_value)
        self.manager_url = str(
            manager_url if manager_url is not None else cida_cfg.get("manager_url") or ""
        ).strip()
        self.advertise_host = str(
            advertise_host if advertise_host is not None
            else cida_cfg.get("advertise_host") or ""
        ).strip()
        if register is not None:
            self.register = bool(register)
        else:
            self.register = bool(cida_cfg.get("register", True))

        reg_profile: dict[str, Any] = {}
        if isinstance(cida_cfg.get("registration"), dict):
            reg_profile.update(cida_cfg["registration"])
        if registration:
            reg_profile.update(registration)
        self.registration = reg_profile
        if self.manager_url and self.register:
            product_id = str(self.registration.get("productId") or "").strip()
            if not product_id:
                label = self.project_name or project or "(未指定)"
                raise ValueError(
                    f"项目 {label} 缺少 CIDA productId，请在项目 config.json 的 "
                    "cida.registration.productId 中配置"
                )
            self.registration["productId"] = product_id

        def _number(explicit: Any, key: str, default: float, *, integer: bool = False) -> float:
            value = explicit if explicit is not None else cida_cfg.get(key, default)
            try:
                number = int(value) if integer else float(value)
            except (TypeError, ValueError):
                number = int(default) if integer else float(default)
            if integer:
                return max(1, int(number))
            return number

        self.request_timeout_s = max(0.1, float(_number(request_timeout_s, "request_timeout_s", 10.0)))
        self.request_retries = int(_number(request_retries, "request_retries", 3, integer=True))
        self.request_retry_delay_s = max(0.0, float(
            _number(request_retry_delay_s, "request_retry_delay_s", 1.0)
        ))
        self.keepalive_interval_s = max(0.05, float(_number(
            keepalive_interval_s, "keepalive_interval_s", DEFAULT_KEEPALIVE_INTERVAL_S,
        )))

        self.data_dir = Path(data_dir)
        self._owns_store = store is None
        self.store = store if store is not None else AgentStore(self.data_dir / "agent.db")

        self._resolved_advertise_host = self._resolve_advertise_host()
        self.advertise_host = self._resolved_advertise_host
        self.tep_id = ""

        self._httpd: Any = None
        self._api: CidaApi | None = None
        self._lifecycle_api: CidaApi | None = None
        self._registration_id = ""
        self._lifecycle_lock = threading.Lock()

        self._cond = threading.Condition()
        self._pending: deque[_PendingTask] = deque()
        self._current: _PendingTask | None = None
        self._worker_thread: threading.Thread | None = None
        self._serve_thread: threading.Thread | None = None
        self._lifecycle_thread: threading.Thread | None = None

        self._shutdown_event = threading.Event()
        self._shutdown_done_lock = threading.Lock()
        self._shutdown_done = False
        self._store_closed = False
        self._started = False

    @staticmethod
    def _read_project_cida_config(project: str | None) -> tuple[dict[str, Any], str]:
        try:
            proj = load_project(project)
        except Exception:  # noqa: BLE001
            return {}, project or ""
        try:
            raw = proj.load_config_dict()
        except Exception:  # noqa: BLE001
            return {}, proj.name
        cida = raw.get("cida") if isinstance(raw.get("cida"), dict) else {}
        return cida, proj.name

    def _resolve_advertise_host(self) -> str:
        if self.advertise_host:
            return self.advertise_host
        if self.manager_url:
            try:
                parsed = urlparse(self.manager_url)
                manager_host = parsed.hostname or ""
                manager_port = parsed.port or (443 if parsed.scheme == "https" else 80)
            except ValueError:
                manager_host, manager_port = "", 80
            if manager_host in ("127.0.0.1", "localhost", "::1"):
                return "127.0.0.1"
            if manager_host:
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                        sock.settimeout(1.0)
                        sock.connect((manager_host, int(manager_port)))
                        ip = sock.getsockname()[0]
                    if ip and ip != "0.0.0.0":
                        return ip
                except OSError:
                    pass
        if self.host not in ("", "0.0.0.0", "::"):
            return self.host
        try:
            ip = socket.gethostbyname(socket.gethostname())
            if ip:
                return ip
        except OSError:
            pass
        return "127.0.0.1"

    def _format_tep_id(self, host: str, port: int) -> str:
        host_part = f"[{host}]" if ":" in host and not host.startswith("[") else host
        return f"{host_part}:{port}"

    def start(self) -> int:
        if self._started:
            return int(self.port)
        try:
            httpd = create_http_server(self, self.host, self.port)
        except Exception:
            self._close_store_once()
            raise
        self._httpd = httpd
        self.port = int(httpd.server_address[1])
        self.tep_id = self._format_tep_id(self._resolved_advertise_host, self.port)

        if self.manager_url and self.register:
            common = {
                "timeout_s": self.request_timeout_s,
                "retries": self.request_retries,
                "retry_delay_s": self.request_retry_delay_s,
            }
            self._api = CidaApi(self.manager_url, self.tep_id, **common)
            self._lifecycle_api = CidaApi(self.manager_url, self.tep_id, **common)

        self._worker_thread = threading.Thread(
            target=self._worker_loop, name="cida-agent-worker", daemon=True,
        )
        self._serve_thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.2},
            name="cida-agent-http", daemon=True,
        )
        self._worker_thread.start()
        self._serve_thread.start()
        if self._lifecycle_api is not None:
            self._lifecycle_thread = threading.Thread(
                target=self._lifecycle_loop, name="cida-agent-lifecycle", daemon=True,
            )
            self._lifecycle_thread.start()
        self._started = True
        logger.info("CIDA agent listening on %s:%s (advertise %s)", self.host, self.port, self.tep_id)
        return self.port

    def wait(self) -> None:
        self._shutdown_event.wait()

    def shutdown(self) -> None:
        with self._shutdown_done_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        self._shutdown_event.set()
        with self._cond:
            if self._current is not None:
                self._current.stop_event.set()
            for pending in self._pending:
                pending.stop_event.set()
            self._cond.notify_all()

        worker = self._worker_thread
        if worker is not None and worker.is_alive():
            worker.join(timeout=20.0)
        lifecycle = self._lifecycle_thread
        if lifecycle is not None and lifecycle.is_alive():
            lifecycle.join(timeout=5.0)

        with self._lifecycle_lock:
            reg_id = self._registration_id
        if self._lifecycle_api is not None and reg_id:
            try:
                self._lifecycle_api.unregister_executor(reg_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("unregister CIDA executor failed: %s", exc)
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("close CIDA HTTP server failed: %s", exc)
        if self._lifecycle_api is not None:
            self._lifecycle_api.close()
            self._lifecycle_api = None
        if self._api is not None:
            self._api.close()
            self._api = None
        self._close_store_once()

    def _close_store_once(self) -> None:
        if self._store_closed:
            return
        self._store_closed = True
        if self._owns_store:
            try:
                self.store.close()
            except Exception:  # noqa: BLE001
                logger.exception("close AgentStore failed")

    def handle_send_tc(self, payload: Any) -> tuple[int, dict[str, Any]]:
        try:
            task = CidaTask.from_payload(payload)
        except ValueError as exc:
            logger.warning("rejected sendTC payload: %s", exc)
            return 400, error_response(str(exc))
        pending = _PendingTask(task=task)
        with self._cond:
            if self._shutdown_event.is_set():
                return 503, error_response("agent is shutting down", task.request_id)
            self._pending.append(pending)
            self._cond.notify_all()
        logger.info("queued CIDA task %s (%d cases) request=%s",
                    task.task_id, len(task.testcases), task.request_id)
        return 200, success_response(task.request_id)

    def handle_stop_tep(self, payload: Any) -> tuple[int, dict[str, Any]]:
        request_id = extract_request_id(payload)
        with self._cond:
            targets = list(self._pending)
            if self._current is not None:
                targets.append(self._current)
        for pending in targets:
            pending.stop_event.set()
        logger.info("stopTEP received: marked %d task(s) for cancellation", len(targets))
        return 200, success_response(request_id)

    def handle_close_tep(self, payload: Any) -> tuple[int, dict[str, Any]]:
        logger.info("closeTEP received request=%s", extract_request_id(payload))
        return 200, success_response(extract_request_id(payload))

    def _add_event_safe(self, run_id: str, kind: str, title: str, detail: str = "",
                        data: dict[str, Any] | None = None) -> None:
        if not run_id:
            return
        try:
            seq = self.store.next_seq(run_id)
            self.store.add_event(run_id, seq, kind, title, detail, data or {})
        except Exception:  # noqa: BLE001
            logger.debug("failed to add CIDA event %s for run %s", kind, run_id, exc_info=True)

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._shutdown_event.is_set():
                    self._cond.wait(0.5)
                if self._shutdown_event.is_set():
                    break
                pending = self._pending.popleft()
                self._current = pending
            try:
                self._run_pending(pending)
            except Exception:  # noqa: BLE001
                logger.exception("CIDA worker failed for task %s", pending.task.task_id)
            finally:
                with self._cond:
                    self._current = None
                    self._cond.notify_all()

    def _new_runner(self) -> CidaTaskRunner:
        return CidaTaskRunner(
            store=self.store,
            project=self.project,
            config_path=self.config_path,
            environment_id=self.environment_id,
            force_sim=self.force_sim,
            case_aliases=self.case_aliases,
            script_max_runtime=self.script_max_runtime,
            run_root=self.run_root,
        )

    def _upload_one(self, api: CidaApi, task: CidaTask, item: CidaCaseOutcome) -> None:
        if item.uploaded:
            return
        try:
            api.upload_results(task, [item.result])
            item.uploaded = True
            self._add_event_safe(
                item.run_id, "cida_upload",
                f"上传结果 {item.db_case_name}",
                f"Result={item.cida_code}",
                {"case": item.db_case_name, "result": item.cida_code},
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("upload result failed for task %s case %s: %s",
                           task.task_id, item.db_case_name, exc)
            self._add_event_safe(
                item.run_id, "cida_upload_failed",
                f"上传结果失败 {item.db_case_name}",
                clip_text(str(exc), 500),
                {"case": item.db_case_name},
            )

    def _run_pending(self, pending: _PendingTask) -> None:
        task = pending.task
        api = self._api
        logger.info("CIDA task %s execute (%d cases)", task.task_id, len(task.testcases))
        runner = self._new_runner()

        def on_result(item: CidaCaseOutcome) -> None:
            if api is not None:
                self._upload_one(api, task, item)

        outcome: CidaTaskOutcome | None = None
        try:
            outcome = asyncio.run(runner.execute(
                task, on_result=on_result, stop_event=pending.stop_event,
            ))
        except Exception as exc:  # noqa: BLE001
            logger.exception("CIDA task %s aborted unexpectedly", task.task_id)
            if api is not None:
                try:
                    api.complete_task(
                        task, "error",
                        f"Run task error. Error message: {type(exc).__name__}: {exc}",
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("complete error failed for task %s", task.task_id)
            return

        if api is not None:
            unuploaded = [case for case in outcome.cases if not case.uploaded]
            remaining = [case.result for case in unuploaded]
            if remaining:
                try:
                    api.upload_results(task, remaining)
                    for case in unuploaded:
                        case.uploaded = True
                    self._add_event_safe(
                        outcome.run_id, "cida_upload",
                        f"批量上传 {len(remaining)} 条结果",
                        f"Result={[case.cida_code for case in unuploaded]}",
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("batch upload failed for task %s: %s", task.task_id, exc)
                    self._add_event_safe(
                        outcome.run_id, "cida_upload_failed",
                        f"批量上传失败（{len(remaining)} 条）",
                        clip_text(str(exc), 500),
                    )
            try:
                api.complete_task(task, outcome.complete_result, outcome.complete_reason)
                self._add_event_safe(
                    outcome.run_id, "cida_complete",
                    f"complete {outcome.complete_result}",
                    outcome.complete_reason,
                    {"result": outcome.complete_result, "reason": outcome.complete_reason},
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("complete failed for task %s", task.task_id)
                self._add_event_safe(
                    outcome.run_id, "cida_complete_failed",
                    "complete 上报失败",
                    clip_text(str(exc), 500),
                )
        else:
            self._add_event_safe(
                outcome.run_id, "cida_skip",
                "未配置/禁用 TEPManager，跳过结果上传与 complete", "",
            )

    def _lifecycle_loop(self) -> None:
        api = self._lifecycle_api
        if api is None:
            return
        registered = False
        failures = 0
        last_keepalive = 0.0
        while not self._shutdown_event.is_set():
            if not registered:
                try:
                    reg_id = api.register_executor(self.registration)
                    with self._lifecycle_lock:
                        self._registration_id = reg_id
                    registered = True
                    failures = 0
                    last_keepalive = time.monotonic()
                    logger.info("registered CIDA executor %s -> id=%s", self.tep_id, reg_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("register CIDA executor failed: %s; retry in 30s", exc)
                    if self._shutdown_event.wait(30.0):
                        break
                    continue

            elapsed = time.monotonic() - last_keepalive
            wait_s = max(0.0, self.keepalive_interval_s - elapsed)
            if wait_s > 0:
                if self._shutdown_event.wait(wait_s):
                    break
                continue
            try:
                api.keep_alive(self._registration_id)
                failures = 0
                last_keepalive = time.monotonic()
            except Exception as exc:  # noqa: BLE001
                failures += 1
                logger.warning("CIDA keepalive failed (%d): %s", failures, exc)
                if failures > 2:
                    logger.warning("CIDA keepalive failed repeatedly; re-registering executor")
                    with self._lifecycle_lock:
                        self._registration_id = ""
                    registered = False
                    failures = 0
                else:
                    last_keepalive = time.monotonic()
