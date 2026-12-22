"""Natural-language chat commands for the web workbench.

Supports conversational control of the test platform:

  "运行 DVFS_DFS_001" / "跑全部用例" / "运行 dfs 标签用例"
  "定位 DVFS_DFS_002" / "分析上次失败"
  "上次运行状态" / "进度"
  "查知识库 DPM" / "PPU 地址"
  "帮助"

Intent classification is rule-based first; when an LLM endpoint is configured
and the rules do not match, the LLM is asked for a single JSON intent.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from .llm import LlmClient, LlmError


@dataclass
class ChatIntent:
    action: str  # run / diagnose / status / knowledge / help / chat
    cases: list[str] = field(default_factory=list)
    tag: str = ""
    query: str = ""
    message: str = ""
    sim: bool | None = None
    reply: str = ""


_KEY_CASE = re.compile(r"\b([A-Z][A-Z0-9_]{2,})\b")


def _known_cases(message: str, case_names: list[str]) -> list[str]:
    upper = message.upper()
    found = [name for name in case_names if name.upper() in upper]
    if found:
        return found
    return [m for m in _KEY_CASE.findall(message) if m in case_names]


def _detect_tag(message: str, tags: dict[str, list[str]]) -> str:
    low = message.lower()
    for tag in tags:
        if tag.lower() in low:
            return tag
    return ""


def classify_intent(message: str, case_names: list[str],
                    tags: dict[str, list[str]], llm: LlmClient | None = None) -> ChatIntent:
    text = message.strip()
    low = text.lower()
    matched_cases = _known_cases(text, case_names)
    # Keyword checks must not match inside case IDs (e.g. LOCAL_STATUS contains "status").
    low_no_cases = low
    for name in list(case_names) + matched_cases:
        low_no_cases = low_no_cases.replace(name.lower(), " ")

    if not text:
        return ChatIntent(action="help", reply="请输入指令，例如“运行全部用例”或“定位 CASE_NAME”。")

    help_words = ("帮助", "help", "怎么用", "能做什么", "命令")
    if any(w == low or w in low for w in help_words) and not matched_cases:
        return ChatIntent(action="help", reply=_help_text())

    diag_words = ("定位", "分析", "排查", "为什么", "失败原因", "diagnose", "debug")
    if any(w in low_no_cases for w in diag_words):
        if "上次" in text or "上一个" in text or not matched_cases:
            return ChatIntent(action="diagnose", cases=matched_cases,
                              reply="正在分析最近一次运行的失败用例…")
        return ChatIntent(action="diagnose", cases=matched_cases,
                          reply=f"将运行并定位：{', '.join(matched_cases)}")

    status_words = ("状态", "进度", "结果", "status", "上次运行", "最近运行")
    if any(w in low_no_cases for w in status_words) and not matched_cases:
        return ChatIntent(action="status", reply="")

    kb_words = ("知识库", "寄存器", "地址", "registers", "knowledge", "查一下", "查找", "search")
    if any(w in low for w in kb_words) and not any(w in low for w in ("运行", "跑", "run")):
        q = text
        for w in ("查知识库", "知识库", "查一下", "查找", "搜索", "知识库里", "查"):
            q = q.replace(w, " ")
        q = re.sub(r"\s+", " ", q).strip()
        return ChatIntent(action="knowledge", query=q or text,
                          reply=f"正在检索知识库：{q or text}")

    run_words = ("运行", "跑", "执行", "测试", "run", "start")
    if any(w in low for w in run_words):
        if any(w in text for w in ("全部", "所有", "all")):
            return ChatIntent(action="run", cases=[], reply="将运行全部用例…")
        if matched_cases:
            return ChatIntent(action="run", cases=matched_cases,
                              reply=f"将运行：{', '.join(matched_cases)}")
        tag = _detect_tag(text, tags)
        if tag:
            return ChatIntent(action="run", tag=tag, reply=f"将运行标签 {tag} 的用例…")
        return ChatIntent(action="run", cases=[], reply="未指定用例，将运行全部用例…")

    # no rule matched: try LLM intent
    if llm is not None and llm.cfg.usable:
        try:
            data = llm.complete_json(
                "将用户指令映射到 JSON: {\"action\": \"run|diagnose|status|knowledge|help\", "
                "\"cases\": [用例ID], \"tag\": \"\", \"query\": \"\"}。只输出 JSON。",
                f"可用用例: {case_names}\n可用标签: {sorted(tags)}\n用户指令: {text}",
                max_tokens=300,
            )
            action = str(data.get("action", "chat"))
            if action in ("run", "diagnose", "status", "knowledge", "help"):
                cases = [c for c in (data.get("cases") or []) if c in case_names]
                return ChatIntent(
                    action=action,
                    cases=cases,
                    tag=str(data.get("tag", "")),
                    query=str(data.get("query", "")),
                    reply="",
                )
        except LlmError:
            pass

    return ChatIntent(action="chat", message=text, reply=_default_reply(text))


def _help_text() -> str:
    return (
        "可用指令：\n"
        "- 运行全部用例 / 运行 <CASE_ID> / 运行 <标签> 用例\n"
        "- 定位 <CASE_ID> / 分析上次失败\n"
        "- 上次运行状态 / 进度\n"
        "- 查知识库 <关键字>（寄存器名、地址或模块）\n"
        "示例：运行全部用例；定位 DVFS_DFS_002；查知识库 DPM"
    )


def _default_reply(text: str) -> str:
    return (
        f"没有识别指令：{text}\n" + _help_text()
    )
