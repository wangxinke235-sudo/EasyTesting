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


reload_registry()
