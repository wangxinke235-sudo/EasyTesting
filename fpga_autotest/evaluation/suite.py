"""Evaluation suites: a named collection of tasks loaded from a Python file."""
from __future__ import annotations

from dataclasses import dataclass
from importlib import util
from pathlib import Path


@dataclass
class Suite:
    tasks: list[object]
    name: str

    def __post_init__(self) -> None:
        if not self.tasks:
            raise ValueError("Suite must contain at least one task")
        if not self.name.strip():
            raise ValueError("Suite name must be non-empty")


def load_suite(path: str | Path) -> Suite:
    p = Path(path)
    if p.suffix != ".py":
        raise ValueError(f"eval suite must be a .py file, got {p.suffix!r}")
    module = _import_suite_module(p)
    suite_obj = getattr(module, "suite", None)
    if suite_obj is None:
        raise ValueError(f"suite module {p} must define a top-level 'suite' object or function")
    if callable(suite_obj):
        suite_obj = suite_obj()
    if not isinstance(suite_obj, Suite):
        raise TypeError(f"suite object must be a Suite, got {type(suite_obj).__name__}")
    return suite_obj


def _import_suite_module(path: Path) -> object:
    spec = util.spec_from_file_location("fpga_eval_suite", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"Could not load spec for {path}")
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
