"""Case exporters: Excel (21-column test-case form) and standalone Python bundle.

Excel export writes a minimal OOXML workbook with stdlib only (no openpyxl);
rows come from the project case form (xlsx/json) merged with case class
attributes and case_meta.yaml so every exported row maps 1:1 to the form.

Python export writes a CIDA-style TestScript tree (per-case ``script.py`` +
``testcase_config.py``) with each case's phases expanded inline into the
``IAutosCase`` methods; ``iautos_compat`` and a shared runtime are embedded,
so it runs on any machine with Python 3.10+ (telnetlib3 for telnet targets,
asyncssh for SSH) without the swarmtest package installed.
"""
from __future__ import annotations

import ast
import asyncio
import base64
import json
import re
import sys
import textwrap
import zipfile
import zlib
from pathlib import Path
from typing import Any, Iterable, Type
from xml.etree import ElementTree as ET

from .framework.case import TestCase
from .framework.project import Project, load_project

FORM_HEADERS: tuple[str, ...] = (
    "Depth",
    "特性_名称",
    "特性_编号",
    "特性_特性测试责任人",
    "用例_名称",
    "用例_编号",
    "用例_执行平台",
    "用例_设计描述",
    "用例_预置条件",
    "用例_测试步骤",
    "用例_备注",
    "用例_预期结果",
    "用例_测试环境组网",
    "用例_测试环境类型",
    "用例_级别",
    "用例_自动化类型(原型)",
    "用例_测试点",
    "用例_所属版本",
    "用例_最后一次执行结果",
    "用例_自动化脚本/路径",
    "用例_逻辑用例责任人",
)

_SHORT_JSON_TO_HEADER: dict[str, str] = {
    "id": "用例_编号",
    "name": "用例_名称",
    "feature": "特性_名称",
    "feature_code": "特性_编号",
    "feature_owner": "特性_特性测试责任人",
    "env": "用例_测试环境组网",
    "desc": "用例_设计描述",
    "pre": "用例_预置条件",
    "steps": "用例_测试步骤",
    "note": "用例_备注",
    "expect": "用例_预期结果",
    "env_type": "用例_测试环境类型",
    "level": "用例_级别",
    "auto_type": "用例_自动化类型(原型)",
    "auto": "用例_自动化类型(原型)",
    "tp": "用例_测试点",
    "ver": "用例_所属版本",
    "result": "用例_最后一次执行结果",
    "script": "用例_自动化脚本/路径",
    "owner": "用例_逻辑用例责任人",
}

_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


# ---------------------------------------------------------------------------
# minimal xlsx reader
# ---------------------------------------------------------------------------
def _sheet_xml(zf: zipfile.ZipFile) -> str:
    names = zf.namelist()
    if "xl/worksheets/sheet1.xml" in names:
        return "xl/worksheets/sheet1.xml"
    for name in sorted(n for n in names if n.startswith("xl/worksheets/sheet")):
        return name
    raise ValueError("workbook has no worksheets")


def read_xlsx_rows(path: str | Path) -> list[dict[str, str]]:
    """Read the first worksheet of a simple xlsx into list[header -> text]."""
    with zipfile.ZipFile(path) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root:
                shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))
        sheet = ET.fromstring(zf.read(_sheet_xml(zf)))
        rows_raw: list[dict[int, str]] = []
        for row in sheet.iter():
            if not row.tag.endswith("}row"):
                continue
            cells: dict[int, str] = {}
            for c in row:
                if not c.tag.endswith("}c"):
                    continue
                ref = c.get("r", "")
                letters = "".join(ch for ch in ref if ch.isalpha())
                col = 0
                for ch in letters:
                    col = col * 26 + (ord(ch.upper()) - 64)
                col -= 1
                if col < 0:
                    col = len(cells)
                text = ""
                ctype = c.get("t", "n")
                if ctype == "inlineStr":
                    text = "".join(t.text or "" for t in c.iter() if t.tag.endswith("}t"))
                elif ctype == "s":
                    v = c.find("{*}v")
                    if v is not None and v.text is not None:
                        text = shared[int(v.text)]
                else:
                    v = c.find("{*}v")
                    if v is not None and v.text is not None:
                        text = v.text
                cells[col] = text
            rows_raw.append(cells)
    if not rows_raw:
        return []
    headers: dict[int, str] = {}
    for col, text in rows_raw[0].items():
        headers[col] = text.strip()
    out: list[dict[str, str]] = []
    for cells in rows_raw[1:]:
        if not any(text.strip() for text in cells.values()):
            continue
        row = {}
        for col, header in headers.items():
            if header:
                row[header] = cells.get(col, "")
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# form rows
# ---------------------------------------------------------------------------
def _blank_form_row() -> dict[str, str]:
    return {h: "" for h in FORM_HEADERS}


def _canonicalize_row(raw: dict[str, Any]) -> dict[str, str]:
    row = _blank_form_row()
    for key, value in raw.items():
        text = "" if value is None else str(value)
        if key in row:
            row[key] = text
        elif key in _SHORT_JSON_TO_HEADER:
            row[_SHORT_JSON_TO_HEADER[key]] = text
        elif key == "path" and value:
            # project JSON stores the hierarchy as a list
            row["Depth"] = text
            row["特性_名称"] = text.split("/")[-1].strip()
    return row


def form_index(path: str | Path) -> dict[str, dict[str, str]]:
    """Map 用例_编号 -> canonical form row from a .xlsx or .json form file."""
    p = Path(path)
    if p.suffix.lower() == ".xlsx":
        raw_rows: list[dict[str, Any]] = read_xlsx_rows(p)
    elif p.suffix.lower() == ".json":
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = data.get("cases") or data.get("rows") or []
        if not isinstance(data, list):
            raise ValueError(f"unsupported form json structure in {p}")
        raw_rows = data
    else:
        raise ValueError(f"unsupported form file type: {p.suffix}")
    out: dict[str, dict[str, str]] = {}
    for raw in raw_rows:
        row = _canonicalize_row(raw)
        cid = row["用例_编号"].strip()
        if cid:
            out.setdefault(cid, row)
    return out


def load_project_form_rows(project: Project, form_path: str | Path | None = None) -> dict[str, dict[str, str]]:
    """Prefer a native form xlsx in forms/, fall back to forms/*.json."""
    if form_path is not None:
        return form_index(form_path)
    xlsx_files = sorted(project.forms_dir.glob("*.xlsx"),
                        key=lambda p: p.stat().st_mtime, reverse=True)
    if xlsx_files:
        return form_index(xlsx_files[0])
    merged: dict[str, dict[str, str]] = {}
    for jf in sorted(project.forms_dir.glob("*.json")):
        try:
            merged.update(form_index(jf))
        except ValueError:
            continue
    return merged


# ---------------------------------------------------------------------------
# row assembly
# ---------------------------------------------------------------------------
def _meta_value(meta: dict[str, Any], header: str) -> str:
    if header in meta:
        value = meta[header]
        if isinstance(value, (list, tuple)):
            return "\n".join(str(x) for x in value)
        return "" if value is None else str(value)
    for short, h in _SHORT_JSON_TO_HEADER.items():
        if h == header and short in meta:
            value = meta[short]
            return "" if value is None else str(value)
    if header == "用例_测试步骤" and "test_steps" in meta:
        return str(meta["test_steps"])
    return ""


def case_row(case_cls: Type[TestCase], form_row: dict[str, str] | None,
             meta: dict[str, Any] | None, source_rel: str = "") -> dict[str, str]:
    row = dict(form_row) if form_row else _blank_form_row()
    meta = meta or {}
    row["用例_编号"] = case_cls.name
    if not row.get("用例_名称"):
        row["用例_名称"] = case_cls.title or case_cls.name
    fallback: dict[str, str] = {
        "用例_名称": case_cls.title or case_cls.name,
        "用例_设计描述": getattr(case_cls, "description", "") or "",
        "用例_预置条件": getattr(case_cls, "preconditions", "") or "",
        "用例_测试步骤": "\n".join(getattr(case_cls, "steps", ()) or ()) or "",
        "用例_预期结果": "\n".join(getattr(case_cls, "success_criteria", ()) or ()) or "",
    }
    for header, value in fallback.items():
        if not row.get(header):
            row[header] = value
    for header in FORM_HEADERS:
        if not row.get(header):
            row[header] = _meta_value(meta, header)
    if not row.get("用例_测试环境组网") and row.get("用例_执行平台"):
        row["用例_测试环境组网"] = row["用例_执行平台"]
    if not row.get("用例_测试环境类型") and row.get("用例_测试环境组网"):
        row["用例_测试环境类型"] = row["用例_测试环境组网"]
    if source_rel:
        row["用例_自动化脚本/路径"] = source_rel
    return {h: _XML_CTRL_RE.sub("", row.get(h, "")) for h in FORM_HEADERS}


def select_cases(cases: Iterable[Type[TestCase]],
                 names: Iterable[str] | None = None) -> list[Type[TestCase]]:
    available = {c.name: c for c in cases}
    if names is None:
        return [available[name] for name in sorted(available)]
    wanted: list[Type[TestCase]] = []
    for name in names:
        if name not in available:
            raise KeyError(f"case not found in registry: {name}")
        wanted.append(available[name])
    return wanted


def source_rel_path(case_cls: Type[TestCase], project: Project) -> str:
    module = sys.modules.get(case_cls.__module__)
    file = getattr(module, "__file__", None) or getattr(case_cls, "__module__", None)
    if not file or not isinstance(file, str) or not Path(file).is_file():
        return f"{case_cls.__module__}.py"
    try:
        return Path(file).resolve().relative_to(project.root.parent.parent).as_posix()
    except ValueError:
        return Path(file).name


# ---------------------------------------------------------------------------
# xlsx writer
# ---------------------------------------------------------------------------
def _cell_xml(col: int, row_num: int, value: str) -> str:
    ref = f"{chr(ord('A') + col)}{row_num}"
    text = (value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>'


def write_xlsx(path: str | Path, headers: Iterable[str], rows: Iterable[Iterable[str]]) -> Path:
    """Write a minimal, Excel-openable xlsx with inline strings."""
    header_list = list(headers)
    row_list = [list(r) for r in rows]
    last_col = chr(ord("A") + len(header_list) - 1)
    dim = f"A1:{last_col}{len(row_list) + 1}"
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        f'<dimension ref="{dim}"/>',
        '<sheetViews><sheetView workbookViewId="0" tabSelected="true"/></sheetViews>',
        '<sheetFormatPr defaultRowHeight="15.0"/>',
        "<sheetData>",
        "<row r=\"1\">" + "".join(_cell_xml(i, 1, h) for i, h in enumerate(header_list)) + "</row>",
    ]
    for r_idx, row in enumerate(row_list, start=2):
        cells = "".join(_cell_xml(i, r_idx, row[i] if i < len(row) else "")
                        for i in range(len(header_list)))
        lines.append(f'<row r="{r_idx}">{cells}</row>')
    lines.extend(["</sheetData>", '<autoFilter ref="A1:%s%d"/>' % (last_col, len(row_list) + 1), "</worksheet>"])
    sheet_xml = "\n".join(lines)

    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="用例" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return out


def export_excel(cases: Iterable[Type[TestCase]], out_path: str | Path, *,
                 project: Project | None = None,
                 form_path: str | Path | None = None) -> Path:
    project = project or load_project()
    forms = load_project_form_rows(project, form_path)
    meta_all = project.case_meta()
    rows: list[list[str]] = []
    for case_cls in cases:
        row = case_row(case_cls, forms.get(case_cls.name), meta_all.get(case_cls.name),
                       source_rel_path(case_cls, project))
        rows.append([row[h] for h in FORM_HEADERS])
    return write_xlsx(out_path, FORM_HEADERS, rows)


# ---------------------------------------------------------------------------
# standalone python bundle
# ---------------------------------------------------------------------------
def _repo_file(*parts: str) -> Path:
    return Path(__file__).resolve().parent.joinpath(*parts)


def _referenced_data_files(project: Project, sources: Iterable[str]) -> list[Path]:
    data_dir = project.root / "iautos_data" / "reg_info"
    if not data_dir.is_dir():
        return []
    referenced: set[str] = set()
    for text in sources:
        referenced.update(re.findall(r"[\w.\-]+\.json", text))
    files: list[Path] = []
    for p in sorted(data_dir.glob("*.json")):
        if p.name in referenced or len(referenced) == 0:
            files.append(p)
    return files


def _case_ftp_files(case_sources: dict[str, str],
                    ftp_root: Path | None = None) -> dict[str, list[str]]:
    """Map case id -> embedded FTP file list (only files that exist on disk).

    Case code fetches payloads at runtime via `get_file(name)`; available files
    are embedded into the shared runtime and served by a local ftpd shim.
    """
    out: dict[str, list[str]] = {}
    for name, src in case_sources.items():
        found: list[str] = []
        for match in re.findall(r"get_file\(\s*['\"]([^'\"]+)['\"]\s*\)", src):
            fname = match.strip()
            if fname.endswith(" &"):
                fname = fname[:-2].strip()
            if fname and fname not in found:
                found.append(fname)
        out[name] = found
    if ftp_root is not None and ftp_root.is_dir():
        available = {p.name for p in ftp_root.iterdir() if p.is_file()}
        out = {case: [f for f in files if f in available]
               for case, files in out.items()}
    return out


FTP_FILES_SOURCE_DIR = Path("/mnt/d/FTP_File")
# Payloads larger than this are referenced (not embedded) so exported bundles stay
# small enough to download; cases needing them must ship the file next to utils/.
FTP_EMBED_MAX_BYTES = 8 * 1024 * 1024

_INVALID_PATH_CHARS = re.compile(r'[<>:"\\|?*\x00-\x1f]')


def _safe_path_part(value: Any) -> str:
    cleaned = _INVALID_PATH_CHARS.sub("_", str(value).strip()).strip(". ")
    return cleaned or "case"


def _case_category_parts(case_cls: Type[TestCase]) -> list[str]:
    raw = str(getattr(case_cls, "category", "") or "").replace("\\", "/")
    parts = [_safe_path_part(part) for part in raw.split("/") if part.strip()]
    return parts or ["unclassified"]


def _case_feature(case_cls: Type[TestCase]) -> str:
    for attr in ("testcase_feature", "feature"):
        value = getattr(case_cls, attr, "")
        if value:
            return str(value)
    parts = _case_category_parts(case_cls)
    if parts:
        return parts[-1]
    tags = [str(tag) for tag in (getattr(case_cls, "tags", ()) or ()) if tag]
    if tags:
        return tags[-1]
    return str(case_cls.name).split("_", 1)[0]


def _case_topology(case_cls: Type[TestCase]) -> Any:
    value = getattr(case_cls, "testcase_topology",
                    getattr(case_cls, "cid_topology", 0))
    try:
        return int(value)
    except (TypeError, ValueError):
        return str(value)


def _node_source(lines: list[str], node: ast.AST) -> str:
    """Return an AST node's original source dedented to column 0."""
    start = getattr(node, "lineno", 1) - 1
    end = getattr(node, "end_lineno", start + 1)
    return textwrap.dedent("".join(lines[start:end])).rstrip("\n")


def _is_swarmtest_import(node: ast.AST) -> bool:
    if isinstance(node, ast.ImportFrom):
        return (node.module or "").startswith("swarmtest")
    if isinstance(node, ast.Import):
        return any(alias.name.startswith("swarmtest") for alias in node.names)
    return False


def _render_case_script(case_source: str, name: str, title: str, ftp_note: str,
                        class_name: str) -> str:
    """Expand a SwarmTest case file into a CIDA script with inline phase bodies."""
    tree = ast.parse(case_source)
    lines = case_source.splitlines(keepends=True)
    case_cls_node: ast.ClassDef | None = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            case_cls_node = node
            break
    if case_cls_node is None:
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                case_cls_node = node
                break
    if case_cls_node is None:
        raise ValueError(f"case {name}: no class definition found")

    imports: list[str] = []
    module_body: list[str] = []
    for index, node in enumerate(tree.body):
        if index == 0 and isinstance(node, ast.Expr) and isinstance(
            node.value, ast.Constant
        ) and isinstance(node.value.value, str):
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                continue
            if _is_swarmtest_import(node):
                continue
            imports.append(_node_source(lines, node))
        elif node is case_cls_node:
            continue
        else:
            module_body.append(_node_source(lines, node))

    attrs: list[str] = []
    helpers: list[str] = []
    phases: dict[str, str] = {}
    for node in case_cls_node.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in ("precondition", "procedure", "postcondition"):
                if node.body:
                    body_lines = lines[node.body[0].lineno - 1:node.end_lineno]
                    body = textwrap.dedent("".join(body_lines)).rstrip("\n")
                else:
                    body = "    pass"
                phases[node.name] = f"async def {node.name}_async(self):\n" + "\n".join(
                    ("    " + line if line.strip() else line) for line in body.splitlines()
                )
            else:
                helpers.append(_node_source(lines, node))
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.Expr)):
            attrs.append(_node_source(lines, node))

    def _indent(block: str) -> str:
        return "\n".join(("    " + line if line.strip() else line) for line in block.splitlines())

    parts: list[str] = [
        f'# -*- coding: utf-8 -*-\n'
        f'"""{title or name} (case {name}) — CIDA-format export from SwarmTest.\n\n'
        f'CIDA run:       python script.py <project_root>\n'
        f'Standalone run: python script.py --ipu-host <host> [--config config.json]\n'
        f'Deps:  telnetlib3 (telnet) / asyncssh (SSH); shared runtime is\n'
        f'       TestScript/swarmtest_runtime.py; no swarmtest package required.\n'
        f'{ftp_note}'
        f'"""\n'
        f'from __future__ import annotations\n'
        f'\n'
    ]
    if imports:
        parts.append("\n".join(imports) + "\n")
    parts.append(
        'import os\n'
        'import sys\n'
        '\n'
        '_HERE = os.path.dirname(os.path.realpath(__file__))\n'
        '_TESTSCRIPT_ROOT = _HERE\n'
        'while os.path.basename(_TESTSCRIPT_ROOT).lower() != "testscript":\n'
        '    _parent = os.path.dirname(_TESTSCRIPT_ROOT)\n'
        '    if _parent == _TESTSCRIPT_ROOT:\n'
        '        _TESTSCRIPT_ROOT = _HERE\n'
        '        break\n'
        '    _TESTSCRIPT_ROOT = _parent\n'
        'if _TESTSCRIPT_ROOT not in sys.path:\n'
        '    sys.path.insert(0, _TESTSCRIPT_ROOT)\n'
        '\n'
        'from testcase_config import *  # noqa: F401,F403\n'
        'import swarmtest_runtime as _runtime\n'
        '_runtime._install_runtime_modules()\n'
        'from swarmtest.cases.iautos_compat import *  # noqa: F401,F403\n'
        'from swarmtest_runtime import IautosTestCaseFrame, print_stepname\n'
        '\n'
        '_runtime._EXPORTED_SCRIPT_PATH = os.path.realpath(__file__)\n'
    )
    if module_body:
        parts.append("\n\n" + "\n\n".join(module_body) + "\n")
    parts.append("\n\nclass IAutosCase(IautosTestCaseFrame):\n")
    class_parts: list[str] = []
    if attrs:
        class_parts.append(_indent("\n".join(attrs)))
    if helpers:
        class_parts.append(_indent("\n".join(helpers)))
    for phase in ("precondition", "procedure", "postcondition"):
        if phase in phases:
            class_parts.append(_indent(phases[phase]))
        else:
            class_parts.append(f"    async def {phase}_async(self):\n        return")
    class_parts.append('    def failure(self):\n        print_stepname("4 失败")')
    parts.append("\n\n".join(class_parts) + "\n")
    parts.append(
        "\n\nif __name__ == '__main__':\n"
        "    IAutosCase(testname=testcase_number[0]).startcase()\n"
    )
    return "".join(parts)


def _testcase_config_source(case_cls: Type[TestCase]) -> str:
    name = case_cls.name
    title = getattr(case_cls, "title", "") or name
    return (
        "# -*- coding: utf-8 -*-\n"
        "# Generated by SwarmTest export; CIDA testcase metadata.\n"
        f"testcase_feature = {_case_feature(case_cls)!r}\n"
        f"testcase_name = {title!r}\n"
        f"testcase_topology = {_case_topology(case_cls)!r}\n"
        f"testcase_number = [{name!r}]\n"
        "testcase_parameter = [\n"
        f'    {{"sub_testcase": {name!r}}},\n'
        "]\n"
    )


def export_python(cases: Iterable[Type[TestCase]], out_path: str | Path, *,
                  project: Project | None = None) -> Path:
    """Export cases as a CIDA-compatible TestScript tree.

    Layout:
        <out>/TestScript/swarmtest_runtime.py   shared runtime + compat/base/data
        <out>/TestScript/swarmtest_utils.py     shared standalone helpers
        <out>/TestScript/<category...>/<CASE_ID>/script.py
        <out>/TestScript/<category...>/<CASE_ID>/testcase_config.py
    """
    project = project or load_project()
    out = Path(out_path)
    out.mkdir(parents=True, exist_ok=True)
    testscript_root = out / "TestScript"
    testscript_root.mkdir(parents=True, exist_ok=True)

    # 1. shared runtime: compat + base + data, no cases embedded
    runtime_src = _repo_file("standalone_runtime.py").read_text(encoding="utf-8")
    compat_src = _repo_file("cases", "iautos_compat.py").read_text(encoding="utf-8")
    base_src = _repo_file("cases", "base.py").read_text(encoding="utf-8")
    case_sources: dict[str, str] = {}
    case_titles: dict[str, str] = {}
    case_classes: dict[str, Type[TestCase]] = {}
    for case_cls in cases:
        module = sys.modules.get(case_cls.__module__)
        src_file = Path(getattr(module, "__file__", ""))
        if not src_file.is_file():
            raise ValueError(f"cannot locate source file for case {case_cls.name}")
        case_sources[case_cls.name] = src_file.resolve().read_text(encoding="utf-8")
        case_titles[case_cls.name] = getattr(case_cls, "title", "") or ""
        case_classes[case_cls.name] = case_cls
    data_files = _referenced_data_files(project, [compat_src, base_src, *case_sources.values()])
    # FTP payload files (fetched by cases via get_file at runtime) are embedded
    # into the shared runtime when available locally; the runtime's ftpd shim
    # serves them so `ftpget` inside case code works with no external server.
    ftp_avail = _case_ftp_files(case_sources, FTP_FILES_SOURCE_DIR)
    embedded_ftp: set[str] = set()
    too_big_ftp: set[str] = set()
    for files in ftp_avail.values():
        for f in files:
            if (FTP_FILES_SOURCE_DIR / f).stat().st_size <= FTP_EMBED_MAX_BYTES:
                embedded_ftp.add(f)
            else:
                too_big_ftp.add(f)
    embedded_data = "\n".join(
        [f"    {json.dumps(p.name)}: {json.dumps(base64.b64encode(zlib.compress(p.read_bytes())).decode('ascii'))},"
         for p in data_files]
        + [f"    {json.dumps(f'ftp/{f}')}: {json.dumps(base64.b64encode(zlib.compress((FTP_FILES_SOURCE_DIR / f).read_bytes())).decode('ascii'))},"
           for f in sorted(embedded_ftp)]
    )
    # shared runtime is case-agnostic: each case script injects its own source
    runtime_parts = [
        '#!/usr/bin/env python3',
        '"""Shared runtime for exported CIDA-format SwarmTest cases.',
        '',
        'Lives at TestScript/swarmtest_runtime.py; imported by per-case',
        'TestScript/<category>/<CASE_ID>/script.py.',
        'No swarmtest package required; telnetlib3 for telnet targets, asyncssh for SSH.',
        '"""',
        '',
        runtime_src.rstrip(),
        '',
        '# --- embedded shared payload (generated; do not edit) -------------------',
        f'_EXPORTED_COMPAT_SOURCE = {compat_src!r}',
        '',
        f'_EXPORTED_BASE_SOURCE = {base_src!r}',
        '',
        '_EXPORTED_DATA = {',
        embedded_data,
        '}',
        '',

        '',
    ]
    (testscript_root / "swarmtest_runtime.py").write_text("\n".join(runtime_parts), encoding="utf-8")

    # 2. utils helper module (shared, case-agnostic)
    utils_src = '''"""Helpers for running exported standalone SwarmTest cases.

Lives at TestScript/swarmtest_utils.py; per-case scripts add the TestScript
root to sys.path before importing it:

    from swarmtest_utils import run_cases, default_config, quick_config
    import swarmtest_runtime

    cases = swarmtest_runtime.load_exported_cases()
    run_cases(cases, ["AMU_001"], config=quick_config("10.0.0.1", 2323))
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
from pathlib import Path
from typing import Any

from swarmtest_runtime import (  # noqa: F401  (runtime side effects install swarmtest.*)
    CheckRecorder,
    PlatformConfig,
    StepLogger,
    TargetConfig,
    TestCase,
    TestContext,
    _materialize_data,
    _run_one,
    load_exported_cases,
)


def quick_config(ipu_host: str, ipu_port: int = 2323,
                 prompt: str = "Huawei LiteOS #") -> PlatformConfig:
    """Minimal config for a single telnet IPU target."""
    return PlatformConfig(targets={"ipu": TargetConfig(
        name="ipu", conn={"host": ipu_host, "port": ipu_port}, idle_resp=prompt,
        send_chunk_size=64, send_chunk_delay=0.001, post_send_delay=0.05,
        read_timeout=2.0, hang_timeout=100,
    )})


def load_config(path: str | os.PathLike[str]) -> PlatformConfig:
    """Load a swarmtest project config.json (targets/firmware/reset hook)."""
    return PlatformConfig.load(path)


def resolve_config(args: argparse.Namespace | None = None) -> PlatformConfig:
    """--config file > $SWARMTEST_CONFIG > --ipu-host shortcut (None = parse argv)."""
    if args is None:
        args = parse_args()
    config_path = args.config or os.environ.get("SWARMTEST_CONFIG")
    if config_path:
        return PlatformConfig.load(config_path)
    if getattr(args, "ipu_host", None):
        return quick_config(args.ipu_host, args.ipu_port, args.ipu_prompt)
    raise SystemExit("ERROR: provide --config <config.json> or --ipu-host <host> (telnet target)")


def resolve_config_or_exit(argv: list[str] | None = None) -> PlatformConfig:
    """Resolve config from CLI/env; exits with usage when neither is given."""
    return resolve_config(parse_args(argv))


async def run_cases(cases: dict[str, type], names: list[str], config: PlatformConfig,
                    log_dir: str | Path = "export_runs", timeout: float = 0.0,
                    report: str | Path | None = None) -> int:
    """Run the given case ids sequentially; returns process exit code."""
    unknown = [n for n in names if n not in cases]
    if unknown:
        raise SystemExit(f"ERROR: unknown case(s): {', '.join(unknown)}; "
                         f"available: {', '.join(sorted(cases))}")
    run_root = Path(log_dir).resolve() / datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    run_root.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    for name in names:
        print(f"\\n===== {name} : {cases[name].title or ''} =====", flush=True)
        results.append(await _run_one(cases[name], config, run_root, timeout))
    print("\\n===== SUMMARY =====")
    for r in results:
        ck = r["checks"]
        msg = f"[{r['status'].upper()}] {r['name']} ({r['duration_s']}s, checks {ck['passed']}/{ck['total']})"
        if r.get("error"):
            msg += f" — {r['error']}"
        print(msg)
    if report:
        report_path = Path(report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps({
            "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "results": results,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"report: {report_path}")
    return 0 if results and all(r["status"] == "passed" for r in results) else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Exported standalone SwarmTest case.")
    parser.add_argument("--list", action="store_true", help="list embedded cases and exit")
    parser.add_argument("--config", default=None, help="project config.json with targets")
    parser.add_argument("--ipu-host", default=None, help="quick shortcut: ipu telnet host")
    parser.add_argument("--ipu-port", type=int, default=2323, help="quick shortcut: ipu telnet port")
    parser.add_argument("--ipu-prompt", default="Huawei LiteOS #", help="quick shortcut: ipu prompt")
    parser.add_argument("--read-timeout", type=float, default=2.0, help="target read timeout (seconds)")
    parser.add_argument("--timeout", type=float, default=0.0, help="override per-case timeout (seconds)")
    parser.add_argument("--log-dir", default="export_runs", help="directory for per-case logs")
    parser.add_argument("--report", default=None, help="write JSON report to this path")
    return parser.parse_args(argv)
'''
    utils_path = testscript_root / "swarmtest_utils.py"
    utils_path.write_text(utils_src, encoding="utf-8")

    # 3. one CIDA-style case directory per case:
    #    TestScript/<category...>/<CASE_ID>/{script.py,testcase_config.py}
    for name, title in case_titles.items():
        case_cls = case_classes[name]
        ftp_note = ""
        files = ftp_avail.get(name) or []
        referenced = sorted(set(files) & too_big_ftp)
        missing = sorted(set(_case_ftp_files({name: case_sources[name]}).get(name, []))
                         - set(files))
        if files or missing:
            parts = [f"FTP files this case fetches via get_file():"]
            small = [f for f in files if f not in too_big_ftp]
            if small:
                parts.append("  embedded + served by local ftpd shim: " + ", ".join(small))
            if referenced:
                parts.append("  too large to embed (<8MB limit) — ship next to utils/FTP: "
                             + ", ".join(referenced))
            if missing:
                parts.append("  NOT embedded (source file unavailable): " + ", ".join(missing))
            ftp_note = "\n".join(parts) + "\n"
        script = _render_case_script(
            case_sources[name], name, title, ftp_note, case_cls.__name__
        )
        case_dir = testscript_root.joinpath(*_case_category_parts(case_cls)) / _safe_path_part(name)
        case_dir.mkdir(parents=True, exist_ok=True)
        (case_dir / "testcase_config.py").write_text(
            _testcase_config_source(case_cls), encoding="utf-8")
        (case_dir / "script.py").write_text(script, encoding="utf-8")

    return out
