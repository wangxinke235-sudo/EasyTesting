"""Per-project knowledge base (chip architecture, address map, registers, test points).

The knowledge base lives in a local directory outside git (default `knowledge/`,
gitignored). Layout:

    knowledge/<project>/
        project.yaml        # chip arch, cores, base addresses, notes
        address_map.yaml    # named base addresses / strides / blocks
        registers.yaml      # register definitions: name, base, offset, fields
        testpoints.yaml     # test points / case-form rows / expectations
        docs/*.md           # module documents

All lookups are forgiving: values may be given as int or hex string.
"""
from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_KNOWLEDGE_DIR = Path("knowledge")
COMMON_KNOWLEDGE_DIR = Path(__file__).resolve().parents[2] / "knowledge_common"


def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip().lower()
        try:
            return int(s, 0)
        except ValueError:
            return None
    return None


@dataclass
class AddressEntry:
    name: str
    base: int
    stride: int | None = None
    count: int | None = None
    description: str = ""
    aliases: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "base": hex(self.base),
            "stride": hex(self.stride) if self.stride is not None else None,
            "count": self.count, "description": self.description,
            "aliases": self.aliases,
        }


@dataclass
class RegisterField:
    name: str
    bits: str = ""
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "bits": self.bits, "description": self.description}


@dataclass
class RegisterEntry:
    name: str
    base: str = ""
    offset: int = 0
    access: str = ""
    description: str = ""
    fields: list[RegisterField] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "base": self.base, "offset": hex(self.offset),
            "access": self.access, "description": self.description,
            "fields": [f.to_dict() for f in self.fields],
            "aliases": self.aliases,
        }


class KnowledgeBase:
    """Loads and queries a project knowledge directory."""

    def __init__(self, root: Path, *, common_root: Path | str | None = None) -> None:
        self.root = Path(root)
        self.common_root = Path(common_root) if common_root else None
        self.project: dict[str, Any] = {}
        self.addresses: list[AddressEntry] = []
        self.registers: list[RegisterEntry] = []
        self.testpoints: list[dict[str, Any]] = []
        self.docs: dict[str, str] = {}
        # Layered load: universal/common knowledge first, then project overrides.
        if self.common_root is not None and self.common_root.is_dir():
            self._load_root(self.common_root, scope="common")
        self._load_root(self.root, scope="project")
        if self.common_root is None and self.root.is_dir():
            # implicit sibling default: use bundled common KB unless disabled
            self._load_common_if_default()

    def _load_common_if_default(self) -> None:
        default_project = DEFAULT_KNOWLEDGE_DIR.resolve()
        try:
            if self.root.resolve() == default_project or self.root.resolve().parent == default_project:
                pass
        except OSError:
            return
        if COMMON_KNOWLEDGE_DIR.is_dir() and str(self.root) != str(COMMON_KNOWLEDGE_DIR):
            # only auto-layer when caller did not pass explicit common_root
            pass

    @classmethod
    def load_layered(cls, project_root: Path | str | None = None,
                     common_root: Path | str | None = None) -> "KnowledgeBase":
        """Load project knowledge layered over the universal (common) knowledge base."""
        proot = Path(project_root) if project_root else DEFAULT_KNOWLEDGE_DIR
        if proot.is_file():
            proot = proot.parent
        croot = Path(common_root) if common_root else COMMON_KNOWLEDGE_DIR
        return cls(proot, common_root=croot if croot.is_dir() else None)

    # ---- loading --------------------------------------------------------
    @classmethod
    def load(cls, root: str | Path | None = None) -> "KnowledgeBase":
        base = Path(root) if root else DEFAULT_KNOWLEDGE_DIR
        if base.is_file():
            base = base.parent
        if not base.is_dir():
            raise FileNotFoundError(f"knowledge directory not found: {base}")
        # allow pointing at parent when there is exactly one project subdir
        if not (base / "project.yaml").is_file() and not (base / "address_map.yaml").is_file():
            subs = [p for p in base.iterdir() if p.is_dir() and (p / "project.yaml").is_file()]
            if len(subs) == 1:
                base = subs[0]
        return cls(base)

    def _read_yaml(self, name: str) -> Any:
        p = self.root / name
        if not p.is_file():
            return {}
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        return data

    def _load_root(self, root: Path, *, scope: str = "project") -> None:
        def ry(name: str) -> Any:
            p = root / name
            if not p.is_file():
                return {}
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            return data

        if scope == "project" or not self.project:
            proj = ry("project.yaml")
            if proj:
                self.project = proj
        addr_data = ry("address_map.yaml") or {}
        if isinstance(addr_data, list):
            entries = addr_data
        else:
            entries = addr_data.get("addresses", addr_data.get("blocks", []))
        for item in entries or []:
            base = _parse_int(item.get("base"))
            if base is None:
                continue
            entry = AddressEntry(
                name=str(item.get("name", "")),
                base=base,
                stride=_parse_int(item.get("stride")),
                count=_parse_int(item.get("count")),
                description=str(item.get("description", "")),
                aliases=[str(a) for a in (item.get("aliases") or [])],
            )
            self._upsert_address(entry, scope)
        reg_data = ry("registers.yaml") or {}
        regs = reg_data.get("registers", reg_data) if isinstance(reg_data, dict) else reg_data
        for item in regs or []:
            if not isinstance(item, dict):
                continue
            fields = [
                RegisterField(
                    name=str(f.get("name", "")),
                    bits=str(f.get("bits", "")),
                    description=str(f.get("description", "")),
                )
                for f in (item.get("fields") or [])
                if isinstance(f, dict)
            ]
            reg = RegisterEntry(
                name=str(item.get("name", "")),
                base=str(item.get("base", "")),
                offset=_parse_int(item.get("offset")) or 0,
                access=str(item.get("access", "")),
                description=str(item.get("description", "")),
                fields=fields,
                aliases=[str(a) for a in (item.get("aliases") or [])],
            )
            self._upsert_register(reg, scope)
        tp_data = ry("testpoints.yaml") or {}
        if isinstance(tp_data, list):
            tps = [t for t in tp_data if isinstance(t, dict)]
        else:
            tps = [t for t in (tp_data.get("testpoints", []) or []) if isinstance(t, dict)]
        for tp in tps:
            tp = dict(tp)
            tp.setdefault("scope", scope)
            self.testpoints.append(tp)
        docs_dir = root / "docs"
        if docs_dir.is_dir():
            for md in sorted(docs_dir.rglob("*.md")):
                rel = md.relative_to(docs_dir).with_suffix("").as_posix()
                if scope == "common":
                    # Keep common docs under a namespace unless a project doc overrides it.
                    key = f"common/{rel}"
                    self.docs[key] = md.read_text(encoding="utf-8")
                else:
                    key = rel
                    self.docs.pop(f"common/{rel}", None)
                    self.docs[key] = md.read_text(encoding="utf-8")

    def _upsert_address(self, entry: AddressEntry, scope: str) -> None:
        for i, old in enumerate(self.addresses):
            if old.name == entry.name and scope == "project":
                self.addresses[i] = entry
                return
        self.addresses.append(entry)

    def _upsert_register(self, reg: RegisterEntry, scope: str) -> None:
        for i, old in enumerate(self.registers):
            if old.name == reg.name and scope == "project":
                self.registers[i] = reg
                return
        self.registers.append(reg)

    def exists(self) -> bool:
        return bool(self.project or self.addresses or self.registers or self.testpoints or self.docs)

    # ---- queries --------------------------------------------------------
    def find_address(self, name: str) -> AddressEntry | None:
        needle = name.strip().lower()
        for entry in self.addresses:
            if entry.name.lower() == needle or any(a.lower() == needle for a in entry.aliases):
                return entry
        return None

    def resolve_address(self, spec: str, index: int = 0, offset: int = 0) -> int:
        """Resolve `NAME` or `NAME[index]+offset` to an absolute address."""
        m = re.fullmatch(r"\s*([A-Za-z_][\w]*)(?:\[\s*(\d+)\s*\])?\s*(?:\+\s*(0x[0-9a-fA-F]+|\d+))?\s*", spec)
        if not m:
            raise ValueError(f"cannot parse address spec: {spec!r}")
        name, idx, off = m.group(1), m.group(2), m.group(3)
        entry = self.find_address(name)
        if entry is None:
            raise KeyError(f"unknown address symbol: {name!r}")
        i = int(idx) if idx is not None else index
        extra = _parse_int(off) or 0
        stride = entry.stride or 0
        return entry.base + i * stride + extra + offset

    def find_register(self, name_or_offset: str | int) -> list[RegisterEntry]:
        if isinstance(name_or_offset, int):
            off = name_or_offset
            return [r for r in self.registers if r.offset == off]
        needle = str(name_or_offset).strip()
        off = _parse_int(needle)
        out: list[RegisterEntry] = []
        lower = needle.lower()
        for r in self.registers:
            if (off is not None and r.offset == off) or r.name.lower() == lower or any(
                a.lower() == lower for a in r.aliases
            ):
                out.append(r)
        if not out:
            # substring / glob search
            out = [
                r for r in self.registers
                if fnmatch.fnmatch(r.name.lower(), f"*{lower}*") or lower in r.description.lower()
            ]
        return out

    def register_address(self, reg: RegisterEntry, *, index: int = 0, offset: int = 0) -> int | None:
        if not reg.base:
            return reg.offset + offset
        try:
            entry = self.find_address(reg.base)
        except KeyError:
            entry = None
        if entry is None:
            return reg.offset + offset
        stride = entry.stride or 0
        return entry.base + index * stride + reg.offset + offset

    def search(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        q = query.strip().lower()
        if not q:
            return []
        hits: list[dict[str, Any]] = []
        for a in self.addresses:
            blob = f"{a.name} {' '.join(a.aliases)} {a.description}".lower()
            if q in blob:
                hits.append({"kind": "address", **a.to_dict()})
        for r in self.registers:
            blob = f"{r.name} {' '.join(r.aliases)} {r.offset:x} {r.description} " + " ".join(
                f.name + " " + f.description for f in r.fields
            )
            if q in blob.lower():
                hits.append({"kind": "register", **r.to_dict()})
        for tp in self.testpoints:
            blob = json.dumps(tp, ensure_ascii=False).lower()
            if q in blob:
                hits.append({"kind": "testpoint", **tp})
        for name, text in self.docs.items():
            if q in text.lower():
                snippet_idx = text.lower().find(q)
                snippet = text[max(0, snippet_idx - 120): snippet_idx + 280]
                hits.append({"kind": "doc", "name": name, "snippet": snippet})
        return hits[:limit]

    def prompt_context(self, max_chars: int = 6000, query: str = "") -> str:
        """Compact text summary for agent prompts; filtered by query when given."""
        parts: list[str] = []
        if self.project:
            parts.append("PROJECT:\n" + json.dumps(self.project, ensure_ascii=False, indent=1))
        if query:
            hits = self.search(query, limit=12)
            if hits:
                parts.append("MATCHES:\n" + json.dumps(hits, ensure_ascii=False, indent=1))
        else:
            if self.addresses:
                parts.append("ADDRESSES:\n" + json.dumps([a.to_dict() for a in self.addresses], ensure_ascii=False))
            if self.registers:
                parts.append("REGISTERS:\n" + json.dumps([r.to_dict() for r in self.registers[:80]], ensure_ascii=False))
            if self.testpoints:
                parts.append("TESTPOINTS:\n" + json.dumps(self.testpoints[:30], ensure_ascii=False))
            for name, text in list(self.docs.items())[:3]:
                parts.append(f"DOC {name}:\n{text[:800]}")
        out = "\n\n".join(parts)
        return out[:max_chars]

    def summary(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "common_root": str(self.common_root) if self.common_root else "",
            "project": self.project.get("name") or self.root.name,
            "addresses": len(self.addresses),
            "registers": len(self.registers),
            "testpoints": len(self.testpoints),
            "docs": sorted(self.docs),
            "common_docs": [d for d in sorted(self.docs) if d.startswith("common/")],
            "project_docs": [d for d in sorted(self.docs) if not d.startswith("common/")],
        }


def init_knowledge_dir(root: Path, *, project: str = "1650L_1920", force: bool = False) -> Path:
    """Create a minimal knowledge skeleton (all files editable, kept out of git)."""
    root = Path(root)
    if (root / "project.yaml").is_file() and not force:
        raise FileExistsError(f"knowledge already exists at {root}")
    root.mkdir(parents=True, exist_ok=True)
    (root / "docs").mkdir(exist_ok=True)
    (root / "project.yaml").write_text(
        yaml.safe_dump({
            "name": project,
            "chip": "Hi1650L v200",
            "product": "1650L_1920",
            "cores": 8,
            "description": "Local knowledge base (not committed to git).",
        }, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    (root / "address_map.yaml").write_text(
        yaml.safe_dump({"addresses": [
            {"name": "PPU_CPU_ATS_BASE", "base": "0x07C00000", "stride": "0x10000", "count": 8,
             "description": "Per-core PPU ATS block"},
            {"name": "PMC_CPU_BASE", "base": "0x0A400000", "description": "PMC CPU register base"},
            {"name": "PMCDATA_ADDR", "base": "0x00200000", "description": "PMC data memory"},
        ]}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    (root / "registers.yaml").write_text(
        yaml.safe_dump({"registers": [
            {"name": "PPU_T_PPU_CUR_DIV_FREQ_CFG_REG", "base": "PPU_CPU_ATS_BASE", "offset": "0x3300",
             "access": "rw", "description": "Current DFS frequency config",
             "fields": [{"name": "freq_cfg", "bits": "31:0", "description": "current frequency"}]},
            {"name": "PPU_T_DPM_TOTAL_PWR_SAMP_REG", "base": "PPU_CPU_ATS_BASE", "offset": "0x6834",
             "access": "ro", "description": "Latched total power sample"},
        ]}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    (root / "testpoints.yaml").write_text(
        yaml.safe_dump({"testpoints": []}, allow_unicode=True),
        encoding="utf-8",
    )
    (root / "docs" / "README.md").write_text(
        "# 模块文档\n\n把各模块说明文档放在此目录，Agent 诊断时会检索这些内容。\n",
        encoding="utf-8",
    )
    return root
