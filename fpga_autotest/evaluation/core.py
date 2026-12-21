"""Evaluation core types, modeled after fe2/evals.

A Task wraps a runnable CaseTask (or custom logic) and a set of weighted
criteria. A criterion is any method decorated with `@criterion(name, weight)`
that receives the iteration's `TaskArtifacts` and returns a `CriterionResult`
with a 0..1 score. Built-in criteria cover run completion, timeout avoidance
and check pass ratio; custom criteria add domain-specific scoring.

A Suite groups tasks; tasks can run multiple iterations and results are
aggregated per criterion (mean score / pass rate).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from ..framework.case import CaseResult

TaskStatus = Literal["ok", "failed", "timeout", "error"]

_STATUS_FROM_CASE = {
    "passed": "ok",
    "failed": "failed",
    "timeout": "timeout",
    "error": "error",
}


@dataclass(frozen=True, slots=True)
class TaskArtifacts:
    status: TaskStatus
    result: CaseResult | None = None
    error: str | None = None
    duration_s: float = 0.0

    @property
    def check_total(self) -> int:
        if self.result is None:
            return 0
        return int(self.result.checks.get("total", 0))

    @property
    def check_passed(self) -> int:
        if self.result is None:
            return 0
        return int(self.result.checks.get("passed", 0))

    @property
    def check_failed(self) -> int:
        if self.result is None:
            return 0
        return int(self.result.checks.get("failed", 0))


@dataclass(frozen=True, slots=True)
class CriterionResult:
    name: str
    score: float
    passed: bool
    details: str = ""
    failure_labels: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class IterationSummary:
    iteration: int
    status: TaskStatus
    score: float
    criterion_results: tuple[CriterionResult, ...]
    artifacts: TaskArtifacts
    failure_labels: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True)
class TaskResult:
    task_name: str
    run_id: str
    status: TaskStatus
    weighted_score: float
    criterion_results: tuple[CriterionResult, ...]
    per_iteration: tuple[IterationSummary, ...] = ()
    num_iterations: int = 1
    failure_labels: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True)
class CriterionAggregate:
    name: str
    mean_score: float
    pass_rate: float
    passed_cases: int
    total_cases: int


@dataclass(frozen=True, slots=True)
class SummaryReport:
    run_id: str | None = None
    total_cases: int = 0
    passed_cases: int = 0
    failed_cases: int = 0
    pass_rate: float = 0.0
    mean_weighted_score: float = 0.0
    status_counts: dict[str, int] = field(default_factory=dict)
    failure_counts: dict[str, int] = field(default_factory=dict)
    criteria: tuple[CriterionAggregate, ...] = ()
    total_iterations: int = 0


@dataclass(frozen=True, slots=True)
class ResourcePolicy:
    wall_time_seconds: float | None = None
    retries: int = 0


CriterionFn = Callable[[Any, TaskArtifacts], CriterionResult | Any]


def criterion(name: str, weight: float) -> Callable[[CriterionFn], CriterionFn]:
    def decorator(fn: CriterionFn) -> CriterionFn:
        setattr(fn, "__criterion_name__", name)
        setattr(fn, "__criterion_weight__", weight)
        return fn

    return decorator


@dataclass(frozen=True, slots=True)
class _CriterionSpec:
    name: str
    weight: float
    fn: CriterionFn


def _collect_criterion_specs(cls: type[object]) -> list[_CriterionSpec]:
    seen: set[str] = set()
    specs: list[_CriterionSpec] = []
    for base in cls.__mro__[:-1]:
        for attr_value in base.__dict__.values():
            name = getattr(attr_value, "__criterion_name__", None)
            if name is None or name in seen:
                continue
            weight = float(getattr(attr_value, "__criterion_weight__", 0.0))
            seen.add(name)
            specs.append(_CriterionSpec(name=name, weight=weight, fn=attr_value))
    return specs


class BaseTask:
    """A scored task. Subclasses override `_setup`/`_run`/`_cleanup` or wrap a
    case class via `CaseTask` and add `@criterion` methods."""

    iterations: int = 1
    tags: tuple[str, ...] = ()
    timeout: int | None = None
    problem_description: str = ""
    resource_policy: ResourcePolicy = ResourcePolicy()

    def __init__(
        self,
        *,
        iterations: int | None = None,
        tags: tuple[str, ...] | None = None,
        timeout: int | None = None,
        description: str = "",
        resource_policy: ResourcePolicy | None = None,
    ) -> None:
        if iterations is not None:
            self.iterations = iterations
        if tags is not None:
            self.tags = tuple(tags)
        if timeout is not None:
            self.timeout = timeout
        if description:
            self.problem_description = description
        if resource_policy is not None:
            self.resource_policy = resource_policy

    @property
    def task_name(self) -> str:
        return self.__class__.__name__

    def criteria(self) -> list[_CriterionSpec]:
        return _collect_criterion_specs(self.__class__)

    @criterion("run_completed", 0.10)
    def _score_run_completed(self, artifacts: TaskArtifacts) -> CriterionResult:
        passed = artifacts.status == "ok"
        return CriterionResult(
            name="run_completed",
            score=1.0 if passed else 0.0,
            passed=passed,
            details=f"status={artifacts.status}",
            failure_labels=() if passed else (f"status:{artifacts.status}",),
        )

    @criterion("checks_passed", 0.10)
    def _score_checks_passed(self, artifacts: TaskArtifacts) -> CriterionResult:
        total = artifacts.check_total
        failed = artifacts.check_failed
        passed = total > 0 and failed == 0
        return CriterionResult(
            name="checks_passed",
            score=1.0 if passed else 0.0,
            passed=passed,
            details=f"checks={artifacts.check_passed}/{total}",
            failure_labels=() if passed else ("checks_failed",),
        )

    @criterion("no_unexpected_error", 0.10)
    def _score_no_unexpected_error(self, artifacts: TaskArtifacts) -> CriterionResult:
        passed = artifacts.status not in ("error", "timeout")
        return CriterionResult(
            name="no_unexpected_error",
            score=1.0 if passed else 0.0,
            passed=passed,
            details=f"status={artifacts.status}",
            failure_labels=() if passed else (f"status:{artifacts.status}",),
        )


class CaseTask(BaseTask):
    """Task wrapper around an existing `TestCase` subclass."""

    def __init__(
        self,
        case_cls: type,
        *,
        iterations: int | None = None,
        tags: tuple[str, ...] | None = None,
        timeout: int | None = None,
        description: str = "",
        resource_policy: ResourcePolicy | None = None,
    ) -> None:
        super().__init__(
            iterations=iterations,
            tags=tags if tags is not None else tuple(getattr(case_cls, "tags", ())),
            timeout=timeout,
            description=description or getattr(case_cls, "description", ""),
            resource_policy=resource_policy,
        )
        self.case_cls = case_cls

    @property
    def task_name(self) -> str:
        return str(getattr(self.case_cls, "name", self.case_cls.__name__))

    @property
    def title(self) -> str:
        return str(getattr(self.case_cls, "title", self.task_name))


def status_from_case_result(result: CaseResult | None, error: str | None = None) -> TaskStatus:
    if result is None:
        return "error" if error else "failed"
    return _STATUS_FROM_CASE.get(result.status, "error")  # type: ignore[return-value]
