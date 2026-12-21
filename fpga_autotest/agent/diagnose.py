"""Failure diagnosis: deterministic hypotheses + optional LLM tool loop.

Flow on a failing case:
1. Collect failed checks and the case's own command/response steps.
2. Rule-based probes (knowledge lookups + read-only target commands) produce
   `Hypothesis` entries (cause, evidence, suggested fix, confidence).
3. If an LLM is configured and reachable, run a bounded tool-calling loop over
   the same probes to produce a narrative root-cause analysis. LLM failures
   degrade to the rule-based result, never abort the run.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Type

from ..framework.case import CaseResult, TestContext
from ..framework.knowledge import KnowledgeBase
from .llm import LlmClient, LlmError
from .tools import TOOL_SCHEMAS, AgentToolkit

MAX_LLM_STEPS = 8


@dataclass
class Hypothesis:
    cause: str
    evidence: str
    suggestion: str
    confidence: str = "medium"  # high / medium / low

    def to_dict(self) -> dict[str, Any]:
        return {
            "cause": self.cause, "evidence": self.evidence,
            "suggestion": self.suggestion, "confidence": self.confidence,
        }


@dataclass
class Diagnosis:
    case_name: str
    summary: str = ""
    root_cause: str = ""
    hypotheses: list[Hypothesis] = field(default_factory=list)
    probes: list[dict[str, Any]] = field(default_factory=list)
    knowledge_hits: list[dict[str, Any]] = field(default_factory=list)
    llm_used: bool = False
    llm_error: str = ""
    analysis: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_name": self.case_name,
            "summary": self.summary,
            "root_cause": self.root_cause,
            "hypotheses": [h.to_dict() for h in self.hypotheses],
            "probes": self.probes,
            "knowledge_hits": self.knowledge_hits,
            "llm_used": self.llm_used,
            "llm_error": self.llm_error,
            "analysis": self.analysis,
        }


def _failed_checks(result: CaseResult) -> list[dict[str, Any]]:
    checks = result.checks.get("checks", [])
    return [c for c in checks if not c.get("passed")]


def _extract_commands(steps: list[str]) -> list[str]:
    cmds: list[str] = []
    for s in steps:
        s = s.strip()
        if s.startswith(">>> "):
            cmds.append(s[4:].strip())
    return cmds


def _extract_replies(steps: list[str]) -> list[str]:
    return [s for s in steps if s.startswith("    ") and s.strip()]


EmitFn = Callable[[str, str, str], None]


async def rule_based_diagnosis(
    result: CaseResult,
    toolkit: AgentToolkit | None,
    kb: KnowledgeBase | None,
    emit: EmitFn | None = None,
) -> Diagnosis:
    diag = Diagnosis(case_name=result.name)
    def _emit(kind: str, title: str, detail: str = "") -> None:
        if emit is not None:
            emit(kind, title, detail)
    failed = _failed_checks(result)
    diag.summary = result.error or (
        f"{len(failed)}/{result.checks.get('total', 0)} checks failed" if failed else "case failed"
    )

    # 1. Error signature classification from error text and failed checks.
    failed_text = " ".join(
        f"{c.get('name', '')} {c.get('expected', '')} {c.get('actual', '')} {c.get('detail', '')}"
        for c in failed
    )
    combined = f"{result.error or ''} {failed_text}"
    lower = combined.lower()

    if "timeout" in lower or result.status == "timeout":
        diag.hypotheses.append(Hypothesis(
            cause="目标机无响应或命令超时",
            evidence=result.error or combined[:300],
            suggestion="检查串口/telnet 连接、提示符 idle_resp 配置和 read_timeout；确认固件未卡死",
            confidence="high",
        ))
    if "did not respond" in lower or "connect" in lower or "refused" in lower:
        diag.hypotheses.append(Hypothesis(
            cause="无法连接目标机",
            evidence=(result.error or "")[:300],
            suggestion="确认模拟器/串口服务已启动，target 配置的 host/port 正确",
            confidence="high",
        ))
    if "command not found" in lower:
        diag.hypotheses.append(Hypothesis(
            cause="固件不支持该命令或命令拼写/分支未编译",
            evidence=combined[:300],
            suggestion="对照固件源码确认 1650L 分支是否实现该命令，必要时更新用例或固件",
            confidence="high",
        ))
    if "[err]" in lower:
        diag.hypotheses.append(Hypothesis(
            cause="命令返回错误码（[ERR]）",
            evidence=combined[:300],
            suggestion="回读相关寄存器与固件分支，确认参数/频率/状态是否满足命令前置条件",
            confidence="medium",
        ))
    _emit("diagnosis", "失败签名分析", diag.summary)
    if failed and not diag.hypotheses:
        diag.hypotheses.append(Hypothesis(
            cause="检查点断言不匹配",
            evidence=failed_text[:400],
            suggestion="按 expected/actual 对照固件寄存器回读值，确认是固件行为差异还是用例预期过严",
            confidence="medium",
        ))

    # 2. Knowledge lookups tied to the failing case's module/commands.
    if kb is not None:
        queries = {result.name.split("_")[0]} | {c.split()[0] for c in _extract_commands(result.steps) if c}
        seen: set[str] = set()
        for q in queries:
            if not q or q.lower() in seen:
                continue
            seen.add(q.lower())
            hits = kb.search(q, limit=3)
            for hit in hits:
                diag.knowledge_hits.append(hit)
            _emit("knowledge", f"检索知识库 {q!r}", f"{len(hits)} 条匹配")
        if diag.knowledge_hits:
            for h in diag.knowledge_hits[:3]:
                if h.get("kind") == "register":
                    diag.hypotheses.append(Hypothesis(
                        cause=f"寄存器相关：{h.get('name')}",
                        evidence=f"offset={h.get('offset')} {h.get('description', '')[:120]}",
                        suggestion=f"用 md 回读该寄存器并核对位域定义（{h.get('description', '')[:80]}）",
                        confidence="low",
                    ))

    # 3. Live read-only probes for context.
    if toolkit is not None and result.status in ("error", "timeout"):
        try:
            await toolkit.connect()
            out = await toolkit.run_command("cur_freq")
            diag.probes.append({"command": "cur_freq", "output": out[:800]})
            _emit("probe", "执行只读探针 cur_freq", out[:300])
        except Exception as exc:  # noqa: BLE001
            diag.probes.append({"command": "cur_freq", "output": f"probe failed: {exc}"})

    if diag.hypotheses:
        top = max(diag.hypotheses, key=lambda h: {"high": 3, "medium": 2, "low": 1}[h.confidence])
        diag.root_cause = top.cause
    else:
        diag.root_cause = diag.summary

    diag.analysis = _render_analysis(diag)
    return diag


def _render_analysis(diag: Diagnosis) -> str:
    lines = [f"用例 {diag.case_name} 失败原因分析："]
    if diag.root_cause:
        lines.append(f"最可能根因：{diag.root_cause}")
    for i, h in enumerate(diag.hypotheses, 1):
        lines.append(
            f"{i}. [{h.confidence}] {h.cause}；证据：{h.evidence[:200]}；建议：{h.suggestion}"
        )
    if diag.knowledge_hits:
        lines.append(f"相关知识条目：{len(diag.knowledge_hits)} 条")
    return "\n".join(lines)


def _build_system_prompt(kb: KnowledgeBase | None) -> str:
    kb_ctx = kb.prompt_context(max_chars=4000) if kb else "(no knowledge base)"
    return (
        "你是 FPGA 低功耗固件自动化测试平台的失败诊断 Agent。\n"
        "目标：定位用例失败根因并给出可执行的修复/排查建议。\n"
        "只能使用只读探针命令（md/cur_freq/temp dumpall/ppu dfx/amu read/pmc_stat/thermal read/dpm scale）。\n"
        "先看失败检查点和用例步骤，再查知识库，再用探针验证，最后输出 JSON：\n"
        '{"root_cause": "...", "summary": "...", "hypotheses": [{"cause":"...","evidence":"...","suggestion":"...","confidence":"high|medium|low"}], "analysis": "..."}\n\n'
        f"项目知识库：\n{kb_ctx}\n"
    )


async def llm_diagnosis(
    result: CaseResult,
    toolkit: AgentToolkit,
    kb: KnowledgeBase | None,
    client: LlmClient,
    emit: EmitFn | None = None,
) -> Diagnosis:
    """Bounded OpenAI-style tool loop. Falls back by raising LlmError on failure."""
    diag = Diagnosis(case_name=result.name, llm_used=True)
    failed = _failed_checks(result)
    user = json.dumps({
        "case": result.name,
        "title": result.title,
        "status": result.status,
        "error": result.error,
        "failed_checks": failed[:8],
        "commands": _extract_commands(result.steps)[:12],
        "recent_steps": [s for s in result.steps[-30:] if not s.startswith("    ")][:20],
    }, ensure_ascii=False)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _build_system_prompt(kb)},
        {"role": "user", "content": user},
    ]
    for _ in range(MAX_LLM_STEPS):
        if emit is not None:
            emit("llm", "模型推理", "向 LLM 请求下一步动作/结论")
        msg = client.chat(messages, tools=TOOL_SCHEMAS)
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            content = msg.get("content") or ""
            diag.analysis = content
            parsed = _parse_final(content)
            diag.root_cause = str(parsed.get("root_cause") or parsed.get("cause") or "")
            diag.summary = str(parsed.get("summary") or "")
            for h in parsed.get("hypotheses", []) if isinstance(parsed.get("hypotheses"), list) else []:
                if isinstance(h, dict):
                    diag.hypotheses.append(Hypothesis(
                        cause=str(h.get("cause", "")),
                        evidence=str(h.get("evidence", "")),
                        suggestion=str(h.get("suggestion", "")),
                        confidence=str(h.get("confidence", "medium")),
                    ))
            diag.probes = list(toolkit.probe_log)
            return diag
        messages.append(msg)
        for tc in tool_calls:
            fn = tc.get("function", {})
            name = fn.get("name", "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            output = await toolkit.call(name, args if isinstance(args, dict) else {})
            if emit is not None:
                emit("tool_call", f"调用工具 {name}", f"参数 {json.dumps(args, ensure_ascii=False)[:200]}\n结果 {output[:300]}")
            messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id", ""),
                "content": output,
            })
    raise LlmError(f"LLM diagnosis exceeded {MAX_LLM_STEPS} steps")


def _parse_final(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text
        if text.endswith("```"):
            text = text[:-3]
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {"analysis": content}
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", content, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
                return data if isinstance(data, dict) else {"analysis": content}
            except json.JSONDecodeError:
                pass
        return {"analysis": content}


async def diagnose_case(
    result: CaseResult,
    ctx: TestContext,
    kb: KnowledgeBase | None,
    case_classes: dict[str, Type],
    llm: LlmClient | None,
    emit: EmitFn | None = None,
) -> Diagnosis:
    toolkit = AgentToolkit(ctx, kb, case_classes)
    rule_diag = await rule_based_diagnosis(result, toolkit, kb, emit)
    if llm is None or not llm.cfg.usable:
        return rule_diag
    try:
        llm_diag = await llm_diagnosis(result, toolkit, kb, llm, emit)
    except LlmError as exc:
        rule_diag.llm_error = str(exc)
        return rule_diag
    # merge: LLM narrative + rule-based hypotheses (dedup by cause)
    seen = {h.cause for h in llm_diag.hypotheses}
    for h in rule_diag.hypotheses:
        if h.cause not in seen:
            llm_diag.hypotheses.append(h)
    if not llm_diag.knowledge_hits:
        llm_diag.knowledge_hits = rule_diag.knowledge_hits
    if not llm_diag.probes:
        llm_diag.probes = rule_diag.probes
    if not llm_diag.root_cause:
        llm_diag.root_cause = rule_diag.root_cause
    if not llm_diag.summary:
        llm_diag.summary = rule_diag.summary
    return llm_diag
