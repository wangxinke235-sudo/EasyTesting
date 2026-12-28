"""LLM-driven conversational agent for the web workbench (fe2-style).

When an LLM endpoint is configured, chat messages are handled by a bounded
tool-calling loop instead of rule matching:

  user message -> LLM (tools) -> list_cases / run_cases / get_run_status /
  diagnose_cases / search_knowledge / read_knowledge_file / list_knowledge_files
  -> final natural-language answer

The toolbox executes against the live AgentService (starts runs, queries the
SQLite store, reads the knowledge base). When no LLM is configured or the call
fails, the caller falls back to rule-based intent classification.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

from .llm import LlmClient, LlmError
from .permissions import (
    CHAT_PROFILE, Permission, PermissionDenied, PermissionProfile,
)

MAX_STEPS = 16
FORCE_FINAL_PROMPT = (
    "已达到工具调用步数上限，请不要再调用工具。"
    "请基于以上所有工具返回结果，直接给出面向用户的最终回答。"
)

CHAT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_cases",
            "description": "List registered test cases (id, title, tags).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_cases",
            "description": "Start an agent run (execute + diagnose) and return the run id. "
                           "Pass case ids, a tag, or all=true to run every case.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cases": {"type": "array", "items": {"type": "string"},
                              "description": "case ids to run"},
                    "tag": {"type": "string", "description": "run cases with this tag"},
                    "all": {"type": "boolean", "description": "run all cases"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_run_status",
            "description": "Get status, verdict, case results and final analysis of a run "
                           "(defaults to the most recent run).",
            "parameters": {
                "type": "object",
                "properties": {"run_id": {"type": "string"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "diagnose_cases",
            "description": "Run the given cases (or the failed cases of the latest run) "
                           "with failure diagnosis enabled.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cases": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "Search the project knowledge base (address map, registers, "
                           "testpoints, module docs).",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_knowledge_files",
            "description": "List files in the project knowledge base.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_knowledge_file",
            "description": "Read a file from the project knowledge base by relative path.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
]

TOOL_PERMISSION: dict[str, Permission] = {
    "list_cases": Permission.CASES_READ,
    "run_cases": Permission.CASES_RUN,
    "get_run_status": Permission.RUN_STATUS_READ,
    "diagnose_cases": Permission.DIAGNOSE_RUN,
    "search_knowledge": Permission.KNOWLEDGE_READ,
    "list_knowledge_files": Permission.KNOWLEDGE_READ,
    "read_knowledge_file": Permission.KNOWLEDGE_READ,
}

SYSTEM_PROMPT = """你是自动化测试平台的智能助手，负责帮助用户执行测试、查看结果、定位失败和查询项目知识库。

你可以调用工具：
- list_cases: 列出用例
- run_cases: 启动一次运行（执行 + 失败自动诊断），返回 run_id
- get_run_status: 查看某次运行（默认最近一次）的状态、用例结果和最终分析
- diagnose_cases: 对指定用例或最近失败用例重新运行并定位
- search_knowledge / list_knowledge_files / read_knowledge_file: 查询项目知识库

规则：
1. 用户要求“运行/跑/测试”用例时，先确认用例 ID 或全部，然后调用 run_cases，把 run_id 告诉用户。
2. 用户询问“状态/结果/进度”时调用 get_run_status。
3. 用户要求“定位/分析/为什么失败”时调用 diagnose_cases 或 get_run_status，再给出根因与建议。
4. 用户询问寄存器/地址/模块时调用 search_knowledge 并基于命中结果回答。
5. 回答使用简体中文、简洁、具体；不要编造工具没有返回的信息。
6. 知识库只读：你只能检索和读取知识库（search_knowledge / list_knowledge_files / read_knowledge_file），不能新建、修改、删除或上传任何知识库文件。用户要求修改知识库时，明确说明你没有修改权限，并引导用户在“知识库”页面手动编辑。
7. 你不能修改用例脚本、固件代码，也不能执行 git 提交；用户要求时说明当前权限不支持。"""


@dataclass
class ChatResult:
    reply: str
    run_id: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    llm_used: bool = True


class ChatServiceView:
    """Narrow facade of AgentService exposed to chat tools.

    Only the operations the chat assistant may perform are exposed; knowledge
    mutations (/api/knowledge/*) and file-editing capabilities are deliberately
    absent.
    """

    def __init__(self, service: Any, profile: PermissionProfile = CHAT_PROFILE) -> None:
        self._service = service
        self.profile = profile

    def case_index(self) -> tuple[list[Any], dict[str, Any], dict[str, list[str]]]:
        self.profile.require(Permission.CASES_READ, "list_cases")
        return self._service._case_index()

    def start_run(self, case_names: list[str] | None) -> dict[str, Any]:
        self.profile.require(Permission.CASES_RUN, "run_cases")
        return self._service.start_run(case_names, sim=True, profile=self.profile)

    def list_runs(self) -> list[dict[str, Any]]:
        self.profile.require(Permission.RUN_STATUS_READ, "list_runs")
        return self._service.store.list_runs()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        self.profile.require(Permission.RUN_STATUS_READ, "get_run_status")
        return self._service.store.get_run(run_id)

    def get_cases(self, run_id: str) -> list[dict[str, Any]]:
        self.profile.require(Permission.RUN_STATUS_READ, "get_cases")
        return self._service.store.get_cases(run_id)

    def knowledge_search(self, query: str) -> list[dict[str, Any]]:
        self.profile.require(Permission.KNOWLEDGE_READ, "search_knowledge")
        return self._service.knowledge_search(query)

    def knowledge_files(self) -> list[dict[str, Any]]:
        self.profile.require(Permission.KNOWLEDGE_READ, "list_knowledge_files")
        return self._service.knowledge_files()

    def knowledge_read(self, path: str) -> str | None:
        self.profile.require(Permission.KNOWLEDGE_READ, "read_knowledge_file")
        return self._service.knowledge_read(path)


class ChatToolbox:
    """Tool implementations bound to the narrow chat service view."""

    def __init__(self, view: ChatServiceView) -> None:
        self.view = view
        self.profile = view.profile
        self.last_run_id: str | None = None

    def _case_index(self) -> tuple[list[Any], dict[str, Any], dict[str, list[str]]]:
        _, by_name, tags = self.view.case_index()
        return list(by_name), by_name, tags

    def list_cases(self) -> str:
        case_names, by_name, _ = self._case_index()
        items = []
        for name in case_names:
            cls = by_name[name]
            items.append({"name": name, "title": getattr(cls, "title", ""),
                          "tags": list(getattr(cls, "tags", ()) or ())})
        return json.dumps(items, ensure_ascii=False)

    def run_cases(self, cases: list[str] | None = None, tag: str = "",
                  all_cases: bool = False) -> str:
        case_names, _, tags = self._case_index()
        names = list(cases or [])
        if not case_names:
            pass
        if tag:
            names = tags.get(tag, [])
            if not names:
                return json.dumps({"error": f"no cases with tag {tag!r}"}, ensure_ascii=False)
        unknown = [n for n in names if n not in case_names]
        if unknown:
            return json.dumps({"error": f"unknown cases: {unknown}"}, ensure_ascii=False)
        started = self.view.start_run(names or None)
        self.last_run_id = started["run_id"]
        return json.dumps(started, ensure_ascii=False)

    def get_run_status(self, run_id: str | None = None) -> str:
        rid = run_id or self.last_run_id
        if rid is None:
            runs = self.view.list_runs()
            if not runs:
                return json.dumps({"error": "no runs yet"}, ensure_ascii=False)
            rid = runs[0]["run_id"]
        run = self.view.get_run(rid)
        if run is None:
            return json.dumps({"error": f"run {rid} not found"}, ensure_ascii=False)
        cases = self.view.get_cases(rid)
        return json.dumps({
            "run_id": rid,
            "status": run["status"],
            "verdict": run.get("verdict"),
            "final_analysis": run.get("final_analysis"),
            "cases": [
                {
                    "name": c["case_name"], "status": c["status"],
                    "error": c.get("error"),
                    "root_cause": (c.get("diagnosis") or {}).get("root_cause"),
                }
                for c in cases
            ],
        }, ensure_ascii=False)

    def diagnose_cases(self, cases: list[str] | None = None) -> str:
        names = list(cases or [])
        if not names:
            runs = self.view.list_runs()
            for run in runs:
                failed = [c["case_name"] for c in self.view.get_cases(run["run_id"])
                          if c["status"] != "passed"]
                if failed:
                    names = failed
                    break
            if not names:
                return json.dumps({"error": "no failed cases in recent runs"}, ensure_ascii=False)
        return self.run_cases(cases=names)

    def search_knowledge(self, query: str) -> str:
        hits = self.view.knowledge_search(query)
        return json.dumps(hits[:8], ensure_ascii=False)

    def list_knowledge_files(self) -> str:
        files = self.view.knowledge_files()
        return json.dumps([f["path"] for f in files], ensure_ascii=False)

    def read_knowledge_file(self, path: str) -> str:
        content = self.view.knowledge_read(path)
        if content is None:
            return json.dumps({"error": f"file {path!r} not found"}, ensure_ascii=False)
        return content[:6000]

    def _denied(self, name: str, permission: Permission | None, reason: str) -> str:
        return json.dumps({
            "error": reason,
            "permission_denied": True,
            "tool": name,
            "required_permission": permission.value if permission else None,
            "profile_id": self.profile.id.value,
        }, ensure_ascii=False)

    def call(self, name: str, args: dict[str, Any]) -> str:
        permission = TOOL_PERMISSION.get(name)
        if permission is None:
            return self._denied(name, None, f"unknown tool {name!r}")
        try:
            self.profile.require(permission, f"tool {name}")
        except PermissionDenied as exc:
            return self._denied(name, permission, str(exc))
        try:
            if name == "list_cases":
                return self.list_cases()
            if name == "run_cases":
                return self.run_cases(
                    cases=args.get("cases"),
                    tag=str(args.get("tag", "")),
                    all_cases=bool(args.get("all", False)),
                )
            if name == "get_run_status":
                return self.get_run_status(args.get("run_id"))
            if name == "diagnose_cases":
                return self.diagnose_cases(cases=args.get("cases"))
            if name == "search_knowledge":
                return self.search_knowledge(str(args.get("query", "")))
            if name == "list_knowledge_files":
                return self.list_knowledge_files()
            if name == "read_knowledge_file":
                return self.read_knowledge_file(str(args.get("path", "")))
            return self._denied(name, permission, f"unknown tool {name!r}")
        except PermissionDenied as exc:
            return self._denied(name, permission, str(exc))
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)


def run_chat_agent(
    message: str,
    history: list[dict[str, Any]],
    toolbox: ChatToolbox,
    llm: LlmClient,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> ChatResult:
    """Run the LLM tool loop; raises LlmError if the LLM is unreachable/invalid.

    When `on_event` is given the model is called in streaming mode and events are
    emitted live: {"type": "thinking", "text": ...}, {"type": "answer", "text": ...},
    {"type": "tool_start", "tool": ..., "args": ...}, {"type": "tool_end", ...}.
    """
    def emit(ev: dict[str, Any]) -> None:
        if on_event is not None:
            try:
                on_event(ev)
            except Exception:  # noqa: BLE001
                pass

    messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for m in history[-12:]:
        role = m.get("role")
        content = m.get("content")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": str(content)})
    messages.append({"role": "user", "content": message})

    called: list[dict[str, Any]] = []
    for step in range(MAX_STEPS):
        force_final = step == MAX_STEPS - 1
        emit({"type": "step", "step": step + 1})
        if force_final:
            messages.append({"role": "user", "content": FORCE_FINAL_PROMPT})
        tools = None if force_final else CHAT_TOOLS
        if on_event is not None:
            reply = llm.chat_stream(
                messages, tools=tools,
                on_reasoning=lambda t: emit({"type": "thinking", "text": t}),
                on_content=lambda t: emit({"type": "answer", "text": t}),
            )
        else:
            reply = llm.chat(messages, tools=tools)
        tool_calls = reply.get("tool_calls") or []
        if force_final or not tool_calls:
            content = (reply.get("content") or "").strip()
            if not content:
                if force_final:
                    raise LlmError(f"chat agent exceeded {MAX_STEPS} tool steps")
                content = "（模型没有返回内容）"
            return ChatResult(reply=content, run_id=toolbox.last_run_id,
                              tool_calls=called, llm_used=True)
        messages.append(reply)
        for tc in tool_calls:
            fn = tc.get("function", {})
            name = fn.get("name", "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            emit({"type": "tool_start", "tool": name, "args": args})
            output = toolbox.call(name, args)
            entry: dict[str, Any] = {"tool": name, "args": args, "output": output[:500]}
            try:
                parsed_output = json.loads(output)
            except (json.JSONDecodeError, TypeError):
                parsed_output = None
            if isinstance(parsed_output, dict) and parsed_output.get("permission_denied"):
                entry["permission_denied"] = True
                emit({"type": "tool_denied", "tool": name,
                      "error": str(parsed_output.get("error", ""))})
            called.append(entry)
            emit({"type": "tool_end", "tool": name, "output": output[:300]})
            messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id", ""),
                "content": output,
            })
    raise LlmError(f"chat agent exceeded {MAX_STEPS} tool steps")
