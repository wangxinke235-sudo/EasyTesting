"""Tools exposed to the diagnosis agent: target probes and knowledge lookups."""
from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any, Type

from ..framework.case import TestContext
from ..framework.knowledge import KnowledgeBase
from ..framework.target_machine import TargetMachine
from .edit_gateway import EditGateway, EditGatewayError
from .permissions import Permission, PermissionDenied

# Read-only probes are always safe to run during diagnosis; anything else is
# only replayed when explicitly allowed.
READ_ONLY_PREFIXES = (
    "md ", "cur_freq", "temp dumpall", "temp tempall", "temp max_history",
    "ppu dfx", "pmu", "amu read", "pmc_stat", "thermal read", "dpm scale",
    "dfs status", "dfs crg", "simctl info", "cat ", "ls",
)


def is_read_only_command(cmd: str) -> bool:
    c = cmd.strip()
    return any(c == p.strip() or c.startswith(p) for p in READ_ONLY_PREFIXES)


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Send a command to the DUT console (e.g. md 0x7c73300, cur_freq, temp dumpall core) and return its output lines.",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string", "description": "Shell command to send"}},
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "Search the local project knowledge base (chip arch, address map, registers, testpoints, module docs).",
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
            "name": "resolve_address",
            "description": "Resolve a symbolic address spec such as PPU_CPU_ATS_BASE[0]+0x3300 to an absolute hex address.",
            "parameters": {
                "type": "object",
                "properties": {"spec": {"type": "string"}},
                "required": ["spec"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_knowledge_doc",
            "description": "Read a module documentation file from the knowledge base.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "Doc stem, e.g. dfs"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_case_source",
            "description": "Read the Python source of a registered test case by name.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
]

CASE_SCRIPT_EDIT_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_case_script",
            "description": ("Read a project case script by path relative to the project cases/ "
                            "directory (e.g. low_power.py)."),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Case script path under cases/"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_case_script",
            "description": ("Temporarily modify a project case script under cases/ by replacing exactly "
                            "one exact occurrence of old_text with new_text. Changes are restored at run "
                            "end and backed up as a patch; never commit to git."),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Case script path under cases/"},
                    "old_text": {"type": "string", "description": "Exact existing text to replace"},
                    "new_text": {"type": "string", "description": "Replacement text"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
]

FIRMWARE_SOURCE_EDIT_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_firmware_file",
            "description": ("Read a firmware source file by path relative to the firmware repository "
                            "root (e.g. src/main.c)."),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Path relative to firmware repo root"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_firmware_file",
            "description": ("Temporarily modify a firmware source file by replacing exactly one exact "
                            "occurrence of old_text with new_text. Build outputs are excluded; changes are "
                            "restored at run end and backed up as a patch; never commit to git."),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path relative to firmware repo root"},
                    "old_text": {"type": "string", "description": "Exact existing text to replace"},
                    "new_text": {"type": "string", "description": "Replacement text"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
]

EDIT_TOOL_NAMES = {
    "read_case_script", "edit_case_script",
    "read_firmware_file", "edit_firmware_file",
}


def available_tool_schemas(gateway: EditGateway | None = None) -> list[dict[str, Any]]:
    """Return base diagnosis tools plus edit tools granted by the gateway profile."""
    schemas = list(TOOL_SCHEMAS)
    if gateway is not None:
        if gateway.allows("case"):
            schemas.extend(CASE_SCRIPT_EDIT_TOOL_SCHEMAS)
        if gateway.allows("firmware"):
            schemas.extend(FIRMWARE_SOURCE_EDIT_TOOL_SCHEMAS)
    return schemas


class AgentToolkit:
    """Executes agent tools against a live target and the project knowledge base."""

    def __init__(self, ctx: TestContext, kb: KnowledgeBase | None,
                 case_classes: dict[str, Type],
                 edit_gateway: EditGateway | None = None) -> None:
        self.ctx = ctx
        self.kb = kb
        self.case_classes = case_classes
        self.edit_gateway = edit_gateway
        self.target: TargetMachine | None = None
        self.probe_log: list[dict[str, Any]] = []
        self.edit_log: list[dict[str, Any]] = []
        # Populated per LLM tool step so edit audits record the triggering context.
        self.edit_step_id: str = ""
        self.edit_context: str = ""

    async def connect(self, target_name: str = "ipu") -> TargetMachine:
        tm = await self.ctx.target(target_name)
        tm.set_idle_resp(tm.idle_resp)
        self.target = tm
        return tm

    async def run_command(self, command: str, *, timeout: int = 15) -> str:
        if self.target is None:
            await self.connect()
        assert self.target is not None
        lines = await self.target.run_command(command, timeout=timeout)
        out = "\n".join(l.rstrip("\r") for l in lines)
        self.probe_log.append({"command": command, "output": out})
        return out[:4000] if len(out) > 4000 else out

    def search_knowledge(self, query: str) -> str:
        if self.kb is None:
            return "knowledge base not configured"
        hits = self.kb.search(query, limit=8)
        if not hits:
            return "no matches"
        import json
        return json.dumps(hits, ensure_ascii=False, indent=1)[:4000]

    def resolve_address(self, spec: str) -> str:
        if self.kb is None:
            return "knowledge base not configured"
        try:
            addr = self.kb.resolve_address(spec)
            return f"{spec} = 0x{addr:08x}"
        except Exception as exc:  # noqa: BLE001
            return f"error: {exc}"

    def read_knowledge_doc(self, name: str) -> str:
        if self.kb is None:
            return "knowledge base not configured"
        for stem, text in self.kb.docs.items():
            if stem.lower() == name.lower():
                return text[:4000]
        return f"doc {name!r} not found (have: {sorted(self.kb.docs)})"

    def read_case_source(self, name: str) -> str:
        cls = self.case_classes.get(name)
        if cls is None:
            return f"unknown case {name!r}"
        try:
            source = inspect.getsource(cls)
        except (OSError, TypeError) as exc:
            return f"source unavailable: {exc}"
        if self.edit_gateway is not None:
            rel = self.edit_gateway.case_relative_for_class(cls)
            if rel:
                return f"# file: {rel}\n{source}"[:4000]
        return source[:4000]

    @staticmethod
    def _edit_error(tool: str, exc: Exception, *, permission_denied: bool = False) -> str:
        return json.dumps({
            "ok": False, "permission_denied": permission_denied, "tool": tool, "error": str(exc),
        }, ensure_ascii=False)

    def _require_gateway(self, scope: str, tool: str) -> tuple[EditGateway | None, str | None]:
        gw = self.edit_gateway
        if gw is None:
            return None, self._edit_error(
                tool, EditGatewayError("code edits are not enabled for this run"),
                permission_denied=True)
        if not gw.allows(scope):
            permission = (Permission.CASE_SCRIPT_EDIT if scope == "case"
                          else Permission.FIRMWARE_SOURCE_EDIT)
            return None, self._edit_error(
                tool, PermissionDenied(permission, gw.profile.id, f"edit {scope}"),
                permission_denied=True)
        return gw, None

    def _read_code_file(self, scope: str, tool: str, path: Any) -> str:
        gw, err = self._require_gateway(scope, tool)
        if err or gw is None:
            return err or self._edit_error(
                tool, EditGatewayError("edit gateway unavailable"), permission_denied=True)
        try:
            res = gw.read_file(scope, path)
        except PermissionDenied as exc:
            return self._edit_error(tool, exc, permission_denied=True)
        except EditGatewayError as exc:
            return self._edit_error(tool, exc)
        content = res.get("content", "")
        truncated = len(content) > 6000
        if truncated:
            content = content[:6000]
        return json.dumps({
            "ok": True, "tool": tool, "scope": res["scope"], "path": res["path"],
            "display": res["display"], "content": content, "truncated": truncated,
        }, ensure_ascii=False)

    def _apply_code_edit(self, scope: str, tool: str, args: dict[str, Any]) -> str:
        gw, err = self._require_gateway(scope, tool)
        if err or gw is None:
            return err or self._edit_error(
                tool, EditGatewayError("edit gateway unavailable"), permission_denied=True)
        try:
            record = gw.apply_edit(
                scope, args.get("path"), args.get("old_text", ""), args.get("new_text", ""),
                step_id=self.edit_step_id, context=self.edit_context,
            )
        except PermissionDenied as exc:
            return self._edit_error(tool, exc, permission_denied=True)
        except EditGatewayError as exc:
            return self._edit_error(tool, exc)
        self.edit_log.append(record)
        return json.dumps({
            "ok": True, "tool": tool, **record,
            "note": "修改将在本次运行结束后自动还原并备份为 patch；不会提交到 git。",
        }, ensure_ascii=False)

    async def call(self, name: str, args: dict[str, Any]) -> str:
        try:
            return await self._call_inner(name, args)
        except Exception as exc:  # noqa: BLE001 - tool errors go back to the model
            return f"error: {type(exc).__name__}: {exc}"

    async def _call_inner(self, name: str, args: dict[str, Any]) -> str:
        if name == "run_command":
            cmd = str(args.get("command", "")).strip()
            if not cmd:
                return "error: empty command"
            if not is_read_only_command(cmd):
                return (
                    f"error: {cmd!r} is not a read-only probe. "
                    f"Allowed prefixes: {', '.join(READ_ONLY_PREFIXES)}"
                )
            return await self.run_command(cmd)
        if name == "search_knowledge":
            return self.search_knowledge(str(args.get("query", "")))
        if name == "resolve_address":
            return self.resolve_address(str(args.get("spec", "")))
        if name == "read_knowledge_doc":
            return self.read_knowledge_doc(str(args.get("name", "")))
        if name == "read_case_source":
            return self.read_case_source(str(args.get("name", "")))
        if name == "read_case_script":
            return self._read_code_file("case", name, args.get("path", ""))
        if name == "edit_case_script":
            return self._apply_code_edit("case", name, args)
        if name == "read_firmware_file":
            return self._read_code_file("firmware", name, args.get("path", ""))
        if name == "edit_firmware_file":
            return self._apply_code_edit("firmware", name, args)
        return f"error: unknown tool {name!r}"
