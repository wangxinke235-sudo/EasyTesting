"""Dynamic case registry backed by the untracked project workspace.

Framework code imports `ALL_CASES` / `CASE_BY_NAME` from here; the actual case
definitions live in `workspace/projects/<active>/cases/*.py` (not tracked).
"""
from __future__ import annotations

from typing import Type

from ..framework.case import TestCase
from ..framework.project import load_project

ALL_CASES: list[Type[TestCase]] = []
CASE_BY_NAME: dict[str, Type[TestCase]] = {}


def reload_registry(project_name: str | None = None) -> tuple[list[Type[TestCase]], dict[str, Type[TestCase]]]:
    try:
        project = load_project(project_name)
        reg = project.load_cases()
    except FileNotFoundError:
        reg = None
    ALL_CASES[:] = list(reg.cases) if reg else []
    CASE_BY_NAME.clear()
    if reg:
        CASE_BY_NAME.update(reg.by_name)
    return ALL_CASES, CASE_BY_NAME


def case_metadata(project):
    """List literal case declarations without importing workspace code into Web."""
    import ast
    from types import SimpleNamespace
    from ..framework.project import CaseRegistry
    reg = CaseRegistry()
    if not project or project.cases_dir.is_symlink():
        return reg
    for path in sorted(project.cases_dir.glob("*.py")):
        if path.name.startswith("_") or path.is_symlink() or not path.is_file():
            continue
        try:
            tree = ast.parse(path.read_bytes())
        except (SyntaxError, ValueError):
            continue
        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or not node.bases:
                continue
            values = dict(title="", tags=(), description="", category="")
            for stmt in node.body:
                if not isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    continue
                key = stmt.targets[0] if isinstance(stmt, ast.Assign) else stmt.target
                if isinstance(key, ast.Name) and key.id in (*values, "name"):
                    try:
                        values[key.id] = ast.literal_eval(stmt.value)
                    except (ValueError, TypeError):
                        pass
            if isinstance(values.get("name"), str) and values["name"]:
                reg.add(SimpleNamespace(**values, source_file=path, __name__=node.name))
    return reg
