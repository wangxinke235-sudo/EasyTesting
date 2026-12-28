"""Minimal CIDA TEPManager v6 HTTP client.

Paths/bodies mirror iAutosAgent/commander.py, but with bounded timeouts and
retries instead of the original 300s infinite loop.
"""
from __future__ import annotations

import logging
import time
import uuid
from typing import Any

import requests

from .protocol import DEFAULT_REGISTRATION, REGISTRATION_FIELDS, CidaTask

logger = logging.getLogger("swarmtest.cida.client")


class CidaApiError(RuntimeError):
    def __init__(self, message: str, *, http_status: int = 0) -> None:
        super().__init__(message)
        self.http_status = http_status


def _response_status(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    if "status" in data:
        return str(data.get("status"))
    inner = data.get("param")
    if isinstance(inner, dict) and "status" in inner:
        return str(inner.get("status"))
    return None


def _response_result(data: Any) -> Any:
    if not isinstance(data, dict):
        return None
    if "result" in data:
        return data.get("result")
    inner = data.get("param")
    if isinstance(inner, dict) and "result" in inner:
        return inner.get("result")
    return None


class CidaApi:
    def __init__(
        self,
        manager_url: str,
        tep_id: str,
        *,
        timeout_s: float = 10.0,
        retries: int = 3,
        retry_delay_s: float = 1.0,
        verify_tls: bool = False,
    ) -> None:
        base_url = str(manager_url or "").strip().rstrip("/")
        if not base_url:
            raise ValueError("manager_url is required")
        self.base_url = base_url
        self.tep_id = str(tep_id or "")
        self.timeout_s = float(timeout_s)
        self.retries = max(1, int(retries))
        self.retry_delay_s = max(0.0, float(retry_delay_s))
        self.verify_tls = bool(verify_tls)
        self.session = requests.Session()
        # Never pick up proxy/netrc settings from the host environment.
        self.session.trust_env = False

    def close(self) -> None:
        self.session.close()

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        retries: int | None = None,
        ok_required: bool = True,
        tolerate_404: bool = False,
    ) -> Any:
        url = f"{self.base_url}{path}"
        attempts = max(1, int(retries if retries is not None else self.retries))
        last_error: CidaApiError | None = None
        for attempt in range(1, attempts + 1):
            headers = {"request_id": str(uuid.uuid4())}
            try:
                resp = self.session.request(
                    method,
                    url,
                    json=body,
                    headers=headers,
                    timeout=self.timeout_s,
                    verify=self.verify_tls,
                    proxies={"http": None, "https": None},
                )
                if tolerate_404 and resp.status_code == 404:
                    return {}
                if resp.status_code >= 400:
                    raise CidaApiError(
                        f"{method} {path}: HTTP {resp.status_code}: {resp.text[:200]}",
                        http_status=resp.status_code,
                    )
                try:
                    data = resp.json() if resp.content else {}
                except ValueError as exc:
                    raise CidaApiError(f"{method} {path}: invalid JSON response") from exc
                status = _response_status(data)
                if ok_required and status != "ok":
                    raise CidaApiError(
                        f"{method} {path}: unexpected response status={status!r}: {str(data)[:200]}"
                    )
                return data
            except requests.RequestException as exc:
                last_error = CidaApiError(
                    f"{method} {path}: {type(exc).__name__}: {exc}"
                )
            except CidaApiError as exc:
                last_error = exc
                if 400 <= exc.http_status < 500:
                    break
            if attempt < attempts:
                logger.warning("TEPManager %s %s failed (attempt %d/%d): %s",
                               method, path, attempt, attempts, last_error)
                if self.retry_delay_s:
                    time.sleep(self.retry_delay_s)
        assert last_error is not None
        logger.error("TEPManager %s %s failed after %d attempt(s): %s",
                     method, path, attempts, last_error)
        raise last_error

    def register_executor(self, registration: dict[str, Any] | None = None) -> str:
        profile = dict(DEFAULT_REGISTRATION)
        for key in REGISTRATION_FIELDS:
            value = (registration or {}).get(key)
            if value not in (None, ""):
                profile[key] = str(value)
        product_id = str(profile.get("productId") or "").strip()
        if not product_id:
            raise CidaApiError(
                "register executor requires CIDA productId "
                "(config.json -> cida.registration.productId)"
            )
        profile["productId"] = product_id
        url = f"http://{self.tep_id}"
        body = [{
            "rgId": profile["rgId"],
            "productId": profile["productId"],
            "groupId": url,
            "name": self.tep_id,
            "status": "idle",
            "type": profile["type"],
            "url": url,
            "version": profile["version"],
            "workspaceId": profile["workspaceId"],
        }]
        data = self._request_json("POST", "/hutaf-tep/v1/teps", body=body)
        result = _response_result(data)
        if isinstance(result, dict) and result.get("id"):
            return str(result["id"])
        if (isinstance(result, list) and result and isinstance(result[0], dict)
                and result[0].get("id")):
            return str(result[0]["id"])
        raise CidaApiError("register response missing result[0].id")

    def unregister_executor(self, step_id: str) -> None:
        if not step_id:
            return
        self._request_json(
            "DELETE",
            f"/hutaf-tep/v1/teps/{step_id}",
            body=[],
            retries=1,
            ok_required=False,
            tolerate_404=True,
        )

    def keep_alive(self, step_id: str) -> Any:
        if not step_id:
            raise CidaApiError("keep_alive called without a registered id")
        return self._request_json(
            "POST", "/hutaf-tep/v1/teps/actions/alivetime", body=[step_id],
        )

    def upload_results(self, task: CidaTask, results: list[dict[str, Any]]) -> Any:
        if not results:
            return {}
        body = {
            "param": {
                "result": "executing",
                "results": results,
                "round": task.round,
                "tepID": self.tep_id,
                "testcaseBlockID": task.testcase_block_id,
            }
        }
        return self._request_json("POST", "/hutaf-tc/v1/upload", body=body)

    def complete_task(self, task: CidaTask, result: str = "complete",
                      reason: str = "") -> Any:
        if result not in ("complete", "error"):
            result = "complete"
        body = {
            "taskID": task.task_id,
            "schedulerID": task.scheduler_block_id,
            "tcBlockID": task.testcase_block_id,
            "groupID": self.tep_id,
            "result": result,
            "exceptionReason": reason or "",
        }
        return self._request_json("POST", "/hutaf-tc/v1/complete", body=body)
