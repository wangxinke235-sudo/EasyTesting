"""Tools exposed to the diagnosis agent: target probes and knowledge lookups."""
from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any, Type

from ..framework.case import TestContext
from ..framework.knowledge import KnowledgeBase
from ..framework.target_machine import TargetMachine

# Only trusted templates reach the console. No shell/path/string interpolation.
PROBES = {
    "frequency": "cur_freq", "statistics": "pmc_stat", "history": "temp max_history",
    "image": "simctl info", "dfx": "ppu dfx all",
    **{f"{op}_{area}": f"temp {op} {area}" for op in ("dumpall", "tempall")
       for area in ("core", "uncore", "sram")},
    **{f"amu_{area}": f"amu read {area}" for area in ("ppu", "datamem")},
    **{f"thermal_{area}": f"thermal read {area}" for area in ("ppu", "datamem", "tsensor")},
}


def probe_command(args):
    if not isinstance(args, dict):
        raise ValueError("PROBE_DENIED")
    if set(args) == {"action"} and isinstance(args["action"], str) and args["action"] in PROBES:
        return PROBES[args["action"]]
    if set(args) == {"action", "address"} and args["action"] == "read_word":
        addr = args["address"]
        if type(addr) is int and 0 <= addr <= 0xfffffffc and addr % 4 == 0:
            return f"md .4 0x{addr:08x} 0x4"
    raise ValueError("PROBE_DENIED")


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "probe",
            "description": "Run a named read-only probe. Only read_word takes a uint32 aligned address.",
            "parameters": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "action": {"enum": [*PROBES, "read_word"]},
                    "address": {"type": "integer", "minimum": 0, "maximum": 4294967292, "multipleOf": 4},
                },
                "required": ["action"],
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


class AgentToolkit:
    """Executes agent tools against a live target and the project knowledge base."""

    def __init__(self, ctx: TestContext, kb: KnowledgeBase | None,
                 case_classes: dict[str, Type]) -> None:
        self.ctx = ctx
        self.kb = kb
        self.case_classes = case_classes
        self.target: TargetMachine | None = None
        self.probe_log: list[dict[str, Any]] = []

    async def connect(self, target_name: str = "ipu") -> TargetMachine:
        tm = await self.ctx.target(target_name)
        tm.set_idle_resp(tm.idle_resp)
        self.target = tm
        return tm

    async def probe(self, args: dict) -> str:
        command = probe_command(args)
        timeout = 15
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
            return inspect.getsource(cls)[:4000]
        except (OSError, TypeError) as exc:
            return f"source unavailable: {exc}"

    async def call(self, name: str, args: dict[str, Any]) -> str:
        try:
            return await self._call_inner(name, args)
        except Exception as exc:  # noqa: BLE001 - tool errors go back to the model
            return f"error: {type(exc).__name__}: {exc}"

    async def _call_inner(self, name: str, args: dict[str, Any]) -> str:
        if name == "probe":
            return await self.probe(args)
        if name == "search_knowledge":
            return self.search_knowledge(str(args.get("query", "")))
        if name == "resolve_address":
            return self.resolve_address(str(args.get("spec", "")))
        if name == "read_knowledge_doc":
            return self.read_knowledge_doc(str(args.get("name", "")))
        if name == "read_case_source":
            return self.read_case_source(str(args.get("name", "")))
        return "error: PROBE_DENIED"
