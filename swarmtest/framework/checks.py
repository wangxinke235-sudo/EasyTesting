"""Structured checks with read-back values.

Every check records: name, expected, actual, passed, detail. Results are
serialised into the JSON run report and rendered in the Markdown summary.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable


@dataclass
class CheckResult:
    name: str
    passed: bool
    expected: Any = None
    actual: Any = None
    detail: str = ""
    step: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "step": self.step,
            "passed": self.passed,
            "expected": self.expected,
            "actual": self.actual,
            "detail": self.detail,
        }


@dataclass
class CheckRecorder:
    """Collects checks for one test case."""

    results: list[CheckResult] = field(default_factory=list)
    step: str = ""

    def set_step(self, step: str) -> None:
        self.step = step

    def record(
        self,
        name: str,
        passed: bool,
        expected: Any = None,
        actual: Any = None,
        detail: str = "",
    ) -> CheckResult:
        res = CheckResult(name=name, passed=bool(passed), expected=expected,
                          actual=actual, detail=detail, step=self.step)
        self.results.append(res)
        return res

    def add(self, name: str, condition: Callable[[], bool], expected: Any = None,
            actual: Any = None, detail: str = "") -> CheckResult:
        try:
            ok = bool(condition())
        except Exception as exc:  # noqa: BLE001 - recording beats crashing
            return self.record(name, False, expected, actual, f"{detail}; exception: {exc}")
        return self.record(name, ok, expected, actual, detail)

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.results)

    @property
    def failed(self) -> list[CheckResult]:
        return [r for r in self.results if not r.passed]

    def summary(self) -> dict[str, Any]:
        return {
            "total": len(self.results),
            "passed": sum(1 for r in self.results if r.passed),
            "failed": sum(1 for r in self.results if not r.passed),
            "checks": [r.to_dict() for r in self.results],
        }


def parse_hex(value: str | int) -> int:
    if isinstance(value, int):
        return value
    return int(value.strip(), 0)


def parse_reg_dump(lines: Iterable[str]) -> dict[int, int]:
    """Parse `md .4 <addr> ...` output into {address: u32}.

    Firmware format per line: `0x<offset>: 0x........ 0x........ ... |text|`
    """
    from .regex import MD_LINE_RE

    regs: dict[int, int] = {}
    for line in lines:
        m = MD_LINE_RE.search(line)
        if not m:
            continue
        base = int(m.group("addr"), 16)
        values = [int(v, 16) for v in m.group("values").split()]
        for i, v in enumerate(values):
            regs[base + i * 4] = v
    return regs


def parse_kv_uints(lines: Iterable[str], pattern: re.Pattern[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in lines:
        m = pattern.search(line)
        if m:
            out.update({k: int(v, 16) if v.lower().startswith("0x") else int(v)
                        for k, v in m.groupdict().items() if v is not None})
    return out


def all_contain(lines: Iterable[str], *needles: str) -> bool:
    text = "\n".join(lines)
    return all(n in text for n in needles)


def none_contain(lines: Iterable[str], *needles: str) -> bool:
    text = "\n".join(lines)
    return not any(n in text for n in needles)
