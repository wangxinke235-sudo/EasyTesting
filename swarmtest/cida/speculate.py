"""Shallow, rule-based "preliminary speculation" for CIDA results.

CIDA only needs a short conclusion, not deep on-device diagnosis. These
functions never probe hardware or call an LLM; they classify the error text,
failed checks and log tail already captured by SwarmTest.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .protocol import DEFAULT_ERROR_TEXT, CidaTestCase, clip_text

_STATUS_LABEL = {
    "failed": "用例失败",
    "error": "用例执行异常",
    "timeout": "用例执行超时",
    "cancelled": "用例已取消",
    "blocked": "用例未执行",
    "unknown": "用例未找到",
}

_CONNECT_RE = re.compile(
    r"connection refused|connection reset|not connected|connect(?:ion)? (?:error|fail|timed? out)|"
    r"unreachable|did not respond|no route|telnet|socket|eof",
    re.IGNORECASE,
)
_COMMAND_NOT_FOUND_RE = re.compile(
    r"command not found|unknown command|invalid command|unsupported command|"
    r"not support(?:ed)?|不可用命令|未知命令",
    re.IGNORECASE,
)
_CMD_ERR_RE = re.compile(r"\[err\]|error code|\berr\b", re.IGNORECASE)


@dataclass
class Speculation:
    error_reason: str
    failure_cause: str
    detail_info: str
    root_cause: str
    evidence: str
    suggestion: str
    confidence: str = "low"
    blocked: bool = False

    @property
    def empty(self) -> bool:
        return not (self.error_reason or self.failure_cause or self.detail_info)

    def to_diagnosis(self, *, case_name: str, tc: CidaTestCase, status: str) -> dict[str, Any]:
        return {
            "case_name": case_name,
            "summary": self.error_reason,
            "root_cause": self.root_cause,
            "hypotheses": [{
                "cause": self.root_cause,
                "evidence": self.evidence,
                "suggestion": self.suggestion,
                "confidence": self.confidence,
            }],
            "probes": [],
            "knowledge_hits": [],
            "llm_used": False,
            "llm_error": "",
            "analysis": self.detail_info,
            "preliminary": True,
            "blocked": self.blocked,
            "cida_number": tc.number,
            "cida_name": tc.name,
            "cida_status": status,
        }


def _case_line(case_name: str, tc: CidaTestCase) -> str:
    return (
        f"用例: {case_name}（CIDA number={tc.number or '-'}, name={tc.name or '-'}, "
        f"tcid={tc.tcid or '-'}）"
    )


def _compose_detail(
    *,
    case_name: str,
    tc: CidaTestCase,
    status: str,
    duration_s: float,
    primary_error: str,
    cause: str,
    suggestion: str,
    checks: dict[str, Any] | None = None,
    failed_checks: list[dict[str, Any]] | None = None,
    log_events: list[dict[str, Any]] | None = None,
) -> str:
    lines = [
        "初步推测结论（SwarmTest CIDA 执行机自动生成，未做深度定位）",
        _case_line(case_name, tc),
        f"状态: {status}，耗时: {duration_s:.2f}s",
        f"错误: {primary_error}",
        f"推测: {cause}",
        f"建议: {suggestion}",
    ]
    if checks:
        lines.append(f"检查点: {checks.get('passed', 0)}/{checks.get('total', 0)} 通过")
        for chk in (failed_checks or [])[:5]:
            name = chk.get("name") or "未命名检查点"
            lines.append(
                f"- {name}: expected={chk.get('expected')!r}, actual={chk.get('actual')!r}"
                + (f", detail={clip_text(str(chk.get('detail') or ''), 160)}"
                   if chk.get("detail") else "")
            )
    messages: list[tuple[str, str]] = []
    for ev in log_events or []:
        msg = str(ev.get("message") or ev.get("detail") or "").strip()
        if msg:
            messages.append((str(ev.get("ts") or ""), msg))
    if messages:
        lines.append("日志尾部:")
        for ts, msg in messages[-12:]:
            lines.append(f"[{ts}] {clip_text(msg, 300)}")
    return clip_text("\n".join(lines), 4000)


def speculate_result(
    *,
    tc: CidaTestCase,
    case_name: str,
    status: str,
    duration_s: float = 0.0,
    error: str | None = None,
    checks: dict[str, Any] | None = None,
    log_events: list[dict[str, Any]] | None = None,
) -> Speculation:
    """Build a preliminary conclusion for one engine result."""
    if status == "passed":
        return Speculation("", "", "", "", "", "", "high")
    if status == "cancelled":
        return speculate_stop(tc=tc, case_name=case_name, started=True, duration_s=duration_s)

    checks = checks or {}
    failed_checks = [
        chk for chk in (checks.get("checks") or []) if isinstance(chk, dict) and not chk.get("passed")
    ]
    total = checks.get("total")
    if error:
        primary_error = str(error)
    elif failed_checks:
        first = failed_checks[0]
        primary_error = (
            f"{len(failed_checks)}/{total or len(failed_checks)} 检查点未通过，"
            f"首个：{first.get('name') or '未命名检查点'}"
        )
    else:
        primary_error = DEFAULT_ERROR_TEXT

    messages = [
        str(ev.get("message") or ev.get("detail") or "")
        for ev in (log_events or [])
        if isinstance(ev, dict)
    ]
    blob = "\n".join([primary_error, *messages]).lower()

    if status == "timeout" or "exceeded timeout" in blob or "timed out" in blob:
        cause = (
            f"疑似目标机响应超时或固件未进入预期状态（{primary_error}），可能与串口/Telnet 连接、"
            "提示符识别或固件启动状态有关"
        )
        suggestion = "先确认目标机串口/端口或模拟器模式与固件启动状态，再核对用例超时阈值"
        confidence = "medium"
        evidence = primary_error
    elif _CONNECT_RE.search(blob):
        cause = (
            f"疑似无法连接目标机或连接中途断开（{primary_error}），可能目标地址/端口配置错误、"
            "模拟器未启动或目标机异常重启"
        )
        suggestion = "核对当前 environment 的目标地址/端口及 --sim 配置，确认目标机/模拟器在线后重试"
        confidence = "medium"
        evidence = primary_error
    elif _COMMAND_NOT_FOUND_RE.search(blob):
        cause = (
            "疑似当前固件不支持该命令，可能命令名/大小写不符、固件分支未包含该命令，"
            "或用例与固件版本不匹配"
        )
        suggestion = "核对固件版本与命令名，确认用例和当前固件版本匹配"
        confidence = "medium"
        evidence = primary_error
    elif failed_checks:
        first = failed_checks[0]
        name = first.get("name") or "未命名检查点"
        cause = (
            f"疑似检查点预期与实际不一致（{len(failed_checks)}/{total or len(failed_checks)} 项未通过，"
            f"首个：{name}），可能为固件行为差异、用例预期过严或前置状态未建立"
        )
        suggestion = (
            f"优先核对失败检查点「{name}」的期望值/回读值"
            f"（expected={first.get('expected')!r}, actual={first.get('actual')!r}），"
            "并确认固件版本与用例匹配"
        )
        confidence = "medium"
        evidence = f"{name}: expected={first.get('expected')!r}, actual={first.get('actual')!r}"
    elif _CMD_ERR_RE.search(blob):
        cause = "疑似命令返回错误码或固件处理异常，可能前置条件/参数不满足或用例步骤顺序不当"
        suggestion = "检查错误前后的命令输出与前置步骤是否完成"
        confidence = "low"
        evidence = primary_error
    else:
        cause = "疑似用例执行过程中出现异常，可能为固件行为差异、目标机状态异常或用例自身问题"
        suggestion = "结合用例日志尾部与固件版本进一步确认"
        confidence = "low"
        evidence = primary_error

    status_label = _STATUS_LABEL.get(status, f"用例状态 {status}")
    error_reason = clip_text(f"{status_label}：{primary_error}", 500)
    failure_cause = clip_text(f"初步推测：{cause}", 500)
    detail = _compose_detail(
        case_name=case_name,
        tc=tc,
        status=status,
        duration_s=duration_s,
        primary_error=primary_error,
        cause=cause,
        suggestion=suggestion,
        checks=checks,
        failed_checks=failed_checks,
        log_events=log_events,
    )
    return Speculation(
        error_reason=error_reason,
        failure_cause=failure_cause,
        detail_info=detail,
        root_cause=cause,
        evidence=evidence,
        suggestion=suggestion,
        confidence=confidence,
        blocked=False,
    )


def speculate_not_found(
    *, tc: CidaTestCase, case_name: str, project: str, detail: str = "",
) -> Speculation:
    suffix = f"（{detail}）" if detail else ""
    primary = (
        f"未找到 SwarmTest 用例：CIDA number={tc.number!r}, name={tc.name!r}，"
        f"project={project or '-'}{suffix}"
    )
    cause = "疑似该 CIDA 用例尚未移植到 SwarmTest，或 number/name 与用例的映射缺失"
    suggestion = (
        "在项目 cases/ 中补充对应用例，或在项目 config.json 配置 cida.case_aliases "
        "显式映射后重新下发"
    )
    detail_info = _compose_detail(
        case_name=case_name, tc=tc, status="unknown", duration_s=0.0,
        primary_error=primary, cause=cause, suggestion=suggestion,
    )
    return Speculation(
        error_reason=clip_text(primary, 500),
        failure_cause=clip_text(f"初步推测：{cause}", 500),
        detail_info=detail_info,
        root_cause=cause,
        evidence=detail or "SwarmTest 工程中无匹配的 case name/title/alias",
        suggestion=suggestion,
        confidence="high",
        blocked=True,
    )


def speculate_setup_error(
    *, tc: CidaTestCase, case_name: str, reason: str,
) -> Speculation:
    primary = f"任务准备失败，用例未执行：{reason}"
    cause = "疑似 SwarmTest 工程配置/用例加载或运行环境准备失败，导致用例无法执行"
    suggestion = "检查 CIDA 执行机的 project/environment 配置及目标机/模拟器连接"
    detail_info = _compose_detail(
        case_name=case_name, tc=tc, status="blocked", duration_s=0.0,
        primary_error=primary, cause=cause, suggestion=suggestion,
    )
    return Speculation(
        error_reason=clip_text(primary, 500),
        failure_cause=clip_text(f"初步推测：{cause}", 500),
        detail_info=detail_info,
        root_cause=cause,
        evidence=clip_text(reason, 300),
        suggestion=suggestion,
        confidence="high",
        blocked=True,
    )


def speculate_stop(
    *, tc: CidaTestCase, case_name: str, started: bool, duration_s: float = 0.0,
) -> Speculation:
    if started:
        primary = "任务被 stopTEP 中止：当前用例执行被取消"
        cause = "疑似上级调度通过 stopTEP 主动中止了当前用例，执行被取消"
    else:
        primary = "任务被 stopTEP 中止：该用例未开始执行"
        cause = "疑似上级调度通过 stopTEP 主动中止了任务，该用例未执行"
    suggestion = "如需继续验证，请重新下发该任务块"
    detail_info = _compose_detail(
        case_name=case_name, tc=tc, status="cancelled" if started else "blocked",
        duration_s=duration_s, primary_error=primary, cause=cause, suggestion=suggestion,
    )
    return Speculation(
        error_reason=clip_text(primary, 500),
        failure_cause=clip_text(f"初步推测：{cause}", 500),
        detail_info=detail_info,
        root_cause=cause,
        evidence="收到 CIDA stopTEP",
        suggestion=suggestion,
        confidence="high",
        blocked=not started,
    )
