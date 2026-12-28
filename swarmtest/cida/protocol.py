"""CIDA/iAutos v6 protocol helpers: task parsing, result schema, redaction.

The saved ``task.json`` wraps the real sendTC body one extra time
(``{"param": {"param": {...task fields...}, "header": {...}}, "header": {...}}``).
Parsing accepts both the wrapped and unwrapped shapes.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

# CIDA result codes (RESULT_MAP in the original iAutos Agent).
RESULT_CODES: dict[str, str] = {
    "passed": "0",
    "pass": "0",
    "failed": "1",
    "fail": "1",
    "investigate": "2",
    "error": "3",
    "timeout": "3",
    "block": "4",
    "blocked": "4",
    "cancelled": "4",
    "canceled": "4",
    "skipped": "4",
    "unknown": "4",
}

DEFAULT_ERROR_TEXT = "执行器未上报任何错误,Agent自动回填原因。"
DEFAULT_AGENT_PORT = 1024
DEFAULT_KEEPALIVE_INTERVAL_S = 60.0

# TEP registration profile from the original iAutos Agent v6 protocol.
# productId is project/product specific and comes from project config
# (config.json -> cida.registration.productId) instead of a global default.
REGISTRATION_FIELDS = ("rgId", "productId", "type", "version", "workspaceId")
DEFAULT_REGISTRATION: dict[str, str] = {
    "rgId": "TICC",
    "type": "TEP_xCloud",
    "version": "v17.07.30-debug",
    "workspaceId": "3748f8af-80b9-4c77-9f8b-cb99770b9d1b",
}

AGENT_ROUTES = (
    "/agent/hutaf-tc/v1/sendTC",
    "/agent/hutaf-tc/v1/stopTEP",
    "/agent/hutaf-tc/v1/closeTEP",
)

_SENSITIVE_KEY_RE = re.compile(
    r"(password|passwd|pwd|secret|token|privatekey|private_key|api_key|apikey|"
    r"credential|authorization|topokey)",
    re.IGNORECASE,
)


def _request_id_from(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ""
    header = obj.get("header")
    if isinstance(header, dict):
        for key in ("requestID", "request_id", "requestId"):
            if header.get(key):
                return str(header[key])
    for key in ("requestID", "request_id", "requestId"):
        if obj.get(key):
            return str(obj[key])
    return ""


def extract_request_id(payload: Any, depth: int = 0) -> str:
    if depth > 5 or not isinstance(payload, dict):
        return ""
    request_id = _request_id_from(payload)
    if request_id:
        return request_id
    inner = payload.get("param")
    if isinstance(inner, dict):
        return extract_request_id(inner, depth + 1)
    return ""


def extract_task_fields(payload: Any) -> tuple[dict[str, Any], str]:
    """Return ``(task_fields, request_id)`` from a sendTC body or saved task.json."""
    data = payload
    request_id = ""
    for _ in range(5):
        if not isinstance(data, dict):
            raise ValueError("payload must be a JSON object")
        request_id = request_id or _request_id_from(data)
        param = data.get("param")
        if isinstance(param, dict):
            request_id = request_id or _request_id_from(param)
            if isinstance(param.get("param"), dict):
                data = param
                continue
            if "testcase" in param or "taskID" in param:
                return param, request_id
            if "header" in param:
                data = param
                continue
            raise ValueError("param object does not contain task fields")
        if "testcase" in data or "taskID" in data:
            return data, request_id
        raise ValueError("unrecognized CIDA payload shape: missing param/taskID/testcase")
    raise ValueError("CIDA payload nesting is too deep")


def _extract_env_field(env_data: str, name: str) -> str:
    if not env_data:
        return ""
    pattern = re.compile(rf"{re.escape(name)}[\"']?\s*[^>]*>\s*([^<\s]+)\s*<")
    match = pattern.search(env_data)
    return match.group(1) if match else ""


@dataclass
class CidaTestCase:
    tcid: str
    number: str
    name: str
    real_number: str = ""
    case_id: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CidaTestCase":
        number = raw.get("number")
        if number in (None, ""):
            number = raw.get("realNumber")
        if number in (None, ""):
            number = raw.get("name")
        if number in (None, ""):
            number = raw.get("id")
        return cls(
            tcid=str(raw.get("uri") or raw.get("testCaseUri") or ""),
            number=str(number or ""),
            name=str(raw.get("name") or ""),
            real_number=str(raw.get("realNumber") or ""),
            case_id=str(raw.get("id") or ""),
        )

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "tcid": self.tcid,
            "number": self.number,
            "real_number": self.real_number,
            "name": self.name,
            "case_id": self.case_id,
        }


@dataclass
class CidaTask:
    request_id: str
    task_id: str
    task_name: str = ""
    scheduler_block_id: str = ""
    testcase_block_id: str = ""
    round: Any = 1
    group_id: str = ""
    tep_id: str = ""
    tep_url: str = ""
    task_project_id: str = ""
    task_project_name: str = ""
    author: str = ""
    ver_name: str = ""
    env_id: str = ""
    env_name: str = ""
    env_type: str = ""
    env_data: str = ""
    env_dut_id: str = ""
    env_host_ip: str = ""
    testcases: list[CidaTestCase] = field(default_factory=list)

    @classmethod
    def from_payload(cls, payload: Any) -> "CidaTask":
        fields, request_id = extract_task_fields(payload)
        task_id = str(fields.get("taskID") or fields.get("taskId") or "").strip()
        if not task_id:
            raise ValueError("task payload missing taskID")
        raw_cases = fields.get("testcase")
        if not isinstance(raw_cases, list):
            raise ValueError("task payload missing testcase list")
        cases: list[CidaTestCase] = []
        for index, raw in enumerate(raw_cases):
            if not isinstance(raw, dict):
                raise ValueError(f"testcase[{index}] must be an object")
            cases.append(CidaTestCase.from_dict(raw))

        env = fields.get("environment")
        if not isinstance(env, dict):
            env = {}
        raw_env_data = env.get("envData")
        if isinstance(raw_env_data, (dict, list)):
            env_data = json.dumps(raw_env_data, ensure_ascii=False)
        else:
            env_data = str(raw_env_data or "")

        round_value = fields.get("round")
        if round_value is None or round_value == "":
            round_value = fields.get("runRound", 1)

        env_type = str(env.get("envType") or _extract_env_field(env_data, "envType") or "")
        env_dut_id = str(
            env.get("dut_id")
            or _extract_env_field(env_data, "dut_id")
            or env.get("testbedid")
            or ""
        )
        env_host_ip = str(_extract_env_field(env_data, "HostIP") or "")

        return cls(
            request_id=request_id or uuid.uuid4().hex,
            task_id=task_id,
            task_name=str(fields.get("taskName") or ""),
            scheduler_block_id=str(fields.get("schedulerBlockID") or ""),
            testcase_block_id=str(fields.get("testcaseBlockID") or ""),
            round=round_value,
            group_id=str(fields.get("groupId") or ""),
            tep_id=str(fields.get("tepId") or ""),
            tep_url=str(fields.get("tepUrl") or ""),
            task_project_id=str(fields.get("taskProjectID") or ""),
            task_project_name=str(fields.get("taskProjectName") or ""),
            author=str(fields.get("author") or ""),
            ver_name=str(fields.get("verName") or ""),
            env_id=str(env.get("envID") or env.get("envId") or ""),
            env_name=str(env.get("envName") or ""),
            env_type=env_type,
            env_data=env_data,
            env_dut_id=env_dut_id,
            env_host_ip=env_host_ip,
            testcases=cases,
        )

    def to_safe_summary(self) -> dict[str, Any]:
        """Safe task summary for DB meta/logs; never includes credentials or raw envData."""
        return {
            "request_id": self.request_id,
            "task_id": self.task_id,
            "task_name": self.task_name,
            "scheduler_block_id": self.scheduler_block_id,
            "testcase_block_id": self.testcase_block_id,
            "round": self.round,
            "group_id": self.group_id,
            "task_project_id": self.task_project_id,
            "task_project_name": self.task_project_name,
            "author": self.author,
            "ver_name": self.ver_name,
            "environment": {
                "env_id": self.env_id,
                "env_name": self.env_name,
                "env_type": self.env_type,
                "dut_id": self.env_dut_id,
                "host_ip": self.env_host_ip,
            },
            "testcases": [tc.to_safe_dict() for tc in self.testcases],
        }


def map_case_status(status: str) -> str:
    return RESULT_CODES.get(str(status or "").lower(), "4")


def clip_text(text: str, limit: int) -> str:
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def build_result_item(
    tc: CidaTestCase,
    *,
    code: str,
    begin_ms: int,
    end_ms: int,
    error_reason: str = "",
    failure_cause: str = "",
    detail_info: str = "",
    case_log_uri: str = "",
) -> dict[str, Any]:
    return {
        "tcid": tc.tcid,
        "number": tc.number,
        "Result": str(code),
        "BeginTime": int(begin_ms),
        "EndTime": int(end_ms),
        "errorReason": clip_text(error_reason, 500),
        "failureCause": clip_text(failure_cause, 500),
        "DetailInfo": clip_text(detail_info, 4000),
        "caseLogUri": str(case_log_uri or ""),
    }


def _try_json(text: str) -> Any | None:
    stripped = text.strip()
    if not stripped or stripped[0] not in "[{":
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def redact_payload(value: Any) -> Any:
    """Recursively mask credential-like keys, including JSON embedded in strings."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if _SENSITIVE_KEY_RE.search(key_text):
                out[key] = "***" if item not in (None, "") else item
            else:
                out[key] = redact_payload(item)
        return out
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, str):
        parsed = _try_json(value)
        if isinstance(parsed, (dict, list)):
            cleaned = redact_payload(parsed)
            if cleaned != parsed:
                return json.dumps(cleaned, ensure_ascii=False)
        return value
    return value


def success_response(request_id: str = "") -> dict[str, Any]:
    return {
        "param": {"status": "ok", "result": "success"},
        "header": {"request_id": request_id or uuid.uuid4().hex},
    }


def error_response(message: str, request_id: str = "") -> dict[str, Any]:
    return {
        "param": {"status": "error", "result": clip_text(message, 500)},
        "header": {"request_id": request_id or uuid.uuid4().hex},
    }
