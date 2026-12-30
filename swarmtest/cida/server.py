"""HTTP listener for CIDA/TEPManager agent callbacks (sendTC/stopTEP/closeTEP)."""
from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .protocol import (
    AGENT_ROUTES, error_response, extract_request_id, success_response,
)

logger = logging.getLogger("swarmtest.cida.server")

MAX_BODY_BYTES = 4 * 1024 * 1024


class CidaAgentHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(agent: Any) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "SwarmTestCida/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: N802
            logger.info("cida-agent %s - %s", self.address_string(), fmt % args)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> Any:
            raw_length = self.headers.get("Content-Length")
            if raw_length is None:
                raise ValueError("missing Content-Length header")
            try:
                length = int(raw_length)
            except ValueError as exc:
                raise ValueError("invalid Content-Length header") from exc
            if length < 0:
                raise ValueError("invalid Content-Length header")
            if length > MAX_BODY_BYTES:
                raise ValueError(f"request body exceeds {MAX_BODY_BYTES} bytes")
            raw = self.rfile.read(length) if length else b""
            if not raw:
                return {}
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"invalid JSON body: {exc}") from exc

        def _with_request_id(self, payload: dict[str, Any], request_id: str) -> dict[str, Any]:
            out = dict(payload)
            header = out.get("header")
            header_out = dict(header) if isinstance(header, dict) else {}
            if request_id and not header_out.get("request_id"):
                header_out["request_id"] = request_id
            out["header"] = header_out
            return out

        def do_GET(self) -> None:  # noqa: N802
            self._send_json(404, error_response("not found"))

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if not path.endswith("/") or len(path) > 1:
                path = path.rstrip("/")
            if path not in AGENT_ROUTES:
                self._send_json(404, error_response("not found"))
                return
            try:
                payload = self._read_json()
            except ValueError as exc:
                self._send_json(400, error_response(str(exc)))
                return
            request_id = extract_request_id(payload)
            try:
                if path == "/agent/hutaf-tc/v1/sendTC":
                    status, response = agent.handle_send_tc(payload)
                elif path == "/agent/hutaf-tc/v1/stopTEP":
                    status, response = agent.handle_stop_tep(payload)
                else:
                    status, response = agent.handle_close_tep(payload)
            except ValueError as exc:
                self._send_json(400, self._with_request_id(
                    error_response(str(exc), request_id), request_id))
                return
            except Exception as exc:  # noqa: BLE001
                logger.exception("CIDA agent route %s failed", path)
                self._send_json(500, self._with_request_id(
                    error_response(f"agent error: {type(exc).__name__}: {exc}", request_id),
                    request_id))
                return
            if not isinstance(response, dict):
                response = success_response(request_id)
            self._send_json(int(status), self._with_request_id(response, request_id))

    return Handler


def create_http_server(agent: Any, host: str, port: int) -> CidaAgentHTTPServer:
    return CidaAgentHTTPServer((host, int(port)), make_handler(agent))
