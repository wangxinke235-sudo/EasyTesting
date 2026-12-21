"""Case-form ingestion: turn a case form (CSV / Markdown table / YAML / JSON)
into a verification plan and runnable scripted test cases.

A case form row describes one test case using common columns:

    id, title, module, preconditions, steps, expected, commands, tags, timeout

`commands` is a newline/`;`-separated list of shell commands (each optionally
followed by `=> <expectation>`). An expectation is:
- plain text: must appear in the command's reply
- `re:<pattern>`: regex must match the reply
- `not:<text>`: text must NOT appear in the reply

The form is intentionally loose: missing columns are tolerated, and any
priority/module documentation column is carried into the plan verbatim.
"""
from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Type

from ..cases.base import ShellCase as IpuCase


@dataclass
class FormStep:
    command: str
    expect: str = ""


@dataclass
class FormCase:
    id: str
    title: str = ""
    module: str = ""
    preconditions: str = ""
    steps: str = ""
    expected: str = ""
    commands: list[FormStep] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    timeout: int = 120
    notes: str = ""

    def to_plan_row(self) -> str:
        return f"| {self.id} | {self.module} | {self.title} | {self.expected} |"


def _parse_commands(text: str) -> list[FormStep]:
    out: list[FormStep] = []
    for chunk in re.split(r"\r?\n|[;；]", text or ""):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "=>" in chunk:
            cmd, expect = chunk.split("=>", 1)
        elif "->" in chunk:
            cmd, expect = chunk.split("->", 1)
        else:
            cmd, expect = chunk, ""
        cmd = cmd.strip().strip("`").strip()
        if cmd:
            out.append(FormStep(command=cmd, expect=expect.strip().strip("`")))
    return out


def _from_rows(rows: list[dict[str, str]]) -> list[FormCase]:
    cases: list[FormCase] = []
    for idx, r in enumerate(rows, 1):
        norm = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
        cid = norm.get("id") or norm.get("case") or norm.get("case_id") or f"FORM_{idx:03d}"
        tags = [t.strip() for t in re.split(r"[,;/\s]+", norm.get("tags", "")) if t.strip()]
        timeout = norm.get("timeout", "")
        try:
            timeout_s = int(timeout) if timeout else 120
        except ValueError:
            timeout_s = 120
        cases.append(FormCase(
            id=cid,
            title=norm.get("title") or norm.get("name") or cid,
            module=norm.get("module") or norm.get("domain") or "",
            preconditions=norm.get("preconditions") or norm.get("precondition") or "",
            steps=norm.get("steps") or norm.get("procedure") or "",
            expected=norm.get("expected") or norm.get("expect") or norm.get("pass_criteria") or "",
            commands=_parse_commands(norm.get("commands") or norm.get("command") or ""),
            tags=tags,
            timeout=timeout_s,
            notes=norm.get("notes") or norm.get("description") or "",
        ))
    return cases


def _parse_markdown(text: str) -> list[dict[str, str]]:
    """Parse the first Markdown table that has an `id`/`case` header column."""
    lines = [l.strip() for l in text.splitlines()]
    table: list[str] = []
    in_table = False
    for line in lines:
        if re.match(r"^\|.*\|$", line):
            if not in_table:
                table = [line]
                in_table = True
            else:
                table.append(line)
        elif in_table:
            break
    if len(table) < 2:
        return []
    def cells(row: str) -> list[str]:
        return [c.strip() for c in row.strip().strip("|").split("|")]
    header = cells(table[0])
    sep_idx = 1 if len(table) > 1 and re.match(r"^\|[\s:|-]+\|$", table[1]) else None
    body = table[sep_idx + 1:] if sep_idx is not None else table[1:]
    rows: list[dict[str, str]] = []
    for row in body:
        vals = cells(row)
        if len(vals) < len(header):
            vals += [""] * (len(header) - len(vals))
        rows.append(dict(zip(header, vals)))
    return rows


def load_form(path: str | Path) -> list[FormCase]:
    p = Path(path)
    suffix = p.suffix.lower()
    text = p.read_text(encoding="utf-8-sig")
    if suffix == ".csv":
        return _from_rows(list(csv.DictReader(io.StringIO(text))))
    if suffix == ".json":
        data = json.loads(text)
        rows = data.get("cases", data) if isinstance(data, dict) else data
        return _from_rows([{k: str(v) for k, v in r.items()} for r in rows])
    if suffix in (".yaml", ".yml"):
        import yaml  # local import so core framework has no hard yaml dependency
        data = yaml.safe_load(text)
        rows = data.get("cases", data) if isinstance(data, dict) else data
        return _from_rows([{k: str(v) for k, v in r.items()} for r in rows])
    if suffix in (".md", ".markdown"):
        rows = _parse_markdown(text)
        if rows:
            return _from_rows(rows)
        raise ValueError(f"no table with header columns found in {p}")
    # fall back: try CSV then Markdown
    rows = _parse_markdown(text)
    if rows:
        return _from_rows(rows)
    return _from_rows(list(csv.DictReader(io.StringIO(text))))


def render_plan(cases: list[FormCase], module_doc: str = "", *, source: str = "") -> str:
    """Render a verification plan (Markdown) from parsed case-form rows."""
    lines = [
        "# FPGA 低功耗固件验证方案",
        "",
        f"- 来源：{source or '用例表单'}",
        f"- 用例数：{len(cases)}",
        "",
        "## 用例总览",
        "",
        "| ID | 模块 | 标题 | 预期结论 |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for c in cases:
        lines.append(c.to_plan_row())
    lines += ["", "## 逐用例验证步骤", ""]
    for c in cases:
        lines += [
            f"### {c.id} — {c.title}",
            "",
            f"- 模块：{c.module or '未指定'}",
            f"- 标签：{', '.join(c.tags) if c.tags else '无'}",
            f"- 超时：{c.timeout}s",
        ]
        if c.notes:
            lines.append(f"- 说明：{c.notes}")
        if c.preconditions:
            lines += ["", "**前置条件**", "", c.preconditions]
        if c.steps:
            lines += ["", "**测试步骤**", "", c.steps]
        if c.commands:
            lines += ["", "**自动执行命令**", "", "```text"]
            for st in c.commands:
                lines.append(st.command + (f"   => {st.expect}" if st.expect else ""))
            lines.append("```")
        if c.expected:
            lines += ["", "**预期结果**", "", c.expected]
        lines.append("")
    if module_doc:
        lines += ["## 模块说明摘要", "", module_doc.strip(), ""]
    return "\n".join(lines) + "\n"


def _match_expect(reply: list[str], expect: str) -> tuple[bool, str]:
    if not expect:
        return True, "no expectation"
    text = "\n".join(reply)
    if expect.startswith("re:"):
        pat = expect[3:]
        return bool(re.search(pat, text)), f"regex {pat!r}"
    if expect.startswith("not:"):
        needle = expect[4:]
        return needle not in text, f"absent {needle!r}"
    return expect in text, f"contains {expect!r}"


def build_scripted_cases(cases: list[FormCase]) -> list[Type[IpuCase]]:
    """Create runnable case classes from form rows that have `commands`."""
    out: list[Type[IpuCase]] = []

    for fc in cases:
        if not fc.commands:
            continue

        class ScriptedCase(IpuCase):
            name = fc.id
            title = fc.title
            description = fc.notes or fc.expected
            tags = tuple(fc.tags)
            timeout = fc.timeout

            async def run(self) -> None:
                for i, st in enumerate(fc.commands, 1):
                    body = await self.cmd(st.command, timeout=min(fc.timeout, 60))
                    ok, meaning = _match_expect(body, st.expect)
                    self.check(
                        f"step{i} {st.command} ({meaning})",
                        ok,
                        expected=st.expect or "(reply ok)",
                        actual=" | ".join(body[:3]) if body else "(empty)",
                    )

        ScriptedCase.__name__ = f"FormCase_{re.sub(r'[^0-9A-Za-z_]', '_', fc.id)}"
        ScriptedCase.__qualname__ = ScriptedCase.__name__
        out.append(ScriptedCase)
    return out
