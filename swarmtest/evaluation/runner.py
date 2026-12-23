"""Run one task over N iterations and evaluate weighted criteria."""
from __future__ import annotations

import inspect
from pathlib import Path
from typing import Callable

from ..framework.case import CaseResult
from ..framework.config import PlatformConfig
from ..framework.engine import TestEngine
from .core import (
    BaseTask,
    CaseTask,
    CriterionResult,
    IterationSummary,
    TaskArtifacts,
    TaskResult,
    TaskStatus,
    _CriterionSpec,
    status_from_case_result,
)

IterationCallback = Callable[[IterationSummary], None]


def _weighted_score(specs: list[_CriterionSpec], results: list[CriterionResult]) -> float:
    total_weight = sum(s.weight for s in specs if s.weight > 0)
    if total_weight <= 0:
        return 0.0
    by_name = {r.name: r.score for r in results}
    return sum(s.weight * by_name.get(s.name, 0.0) for s in specs) / total_weight


async def _evaluate_criteria(task: BaseTask, artifacts: TaskArtifacts) -> list[CriterionResult]:
    out: list[CriterionResult] = []
    for spec in task.criteria():
        fn = getattr(task, spec.fn.__name__) if hasattr(task, spec.fn.__name__) else spec.fn
        raw = fn(artifacts)
        if inspect.isawaitable(raw):
            raw = await raw
        out.append(raw)
    return out


def _aggregate_criteria(
    specs: list[_CriterionSpec], all_results: list[CriterionResult]
) -> tuple[CriterionResult, ...]:
    by_name: dict[str, list[CriterionResult]] = {}
    for r in all_results:
        by_name.setdefault(r.name, []).append(r)
    aggregated: list[CriterionResult] = []
    for spec in specs:
        items = by_name.get(spec.name, [])
        if not items:
            continue
        mean_score = sum(i.score for i in items) / len(items)
        passed = all(i.passed for i in items)
        labels: list[str] = []
        for i in items:
            for label in i.failure_labels:
                if label not in labels:
                    labels.append(label)
        details = items[-1].details if len(items) == 1 else f"mean_score={mean_score:.3f} over {len(items)} iterations"
        aggregated.append(CriterionResult(
            name=spec.name,
            score=mean_score,
            passed=passed,
            details=details,
            failure_labels=tuple(labels),
        ))
    return tuple(aggregated)


async def run_task(
    task: BaseTask,
    config: PlatformConfig,
    run_root: Path,
    *,
    run_id: str,
    task_index: int,
    on_iteration: IterationCallback | None = None,
) -> TaskResult:
    if task.iterations < 1:
        raise ValueError(f"task.iterations must be >= 1, got {task.iterations}")
    if not isinstance(task, CaseTask):
        raise TypeError("only CaseTask subclasses are supported in this runner")
    specs = task.criteria()
    all_results: list[CriterionResult] = []
    per_iteration: list[IterationSummary] = []

    for iteration in range(task.iterations):
        iter_root = run_root / run_id / f"{task.task_name}__i{iteration}"
        engine = TestEngine(config, iter_root)
        result: CaseResult | None = None
        error: str | None = None
        try:
            result = await engine.run_case(task.case_cls)
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        finally:
            engine.close()

        status: TaskStatus = status_from_case_result(result, error)
        artifacts = TaskArtifacts(
            status=status,
            result=result,
            error=error or (result.error if result else None),
            duration_s=result.duration_s if result else 0.0,
        )
        criteria = await _evaluate_criteria(task, artifacts)
        all_results.extend(criteria)
        labels = tuple(dict.fromkeys(label for c in criteria for label in c.failure_labels))
        summary = IterationSummary(
            iteration=iteration,
            status=status,
            score=_weighted_score(specs, criteria),
            criterion_results=tuple(criteria),
            artifacts=artifacts,
            failure_labels=labels,
            error=artifacts.error,
        )
        per_iteration.append(summary)
        if on_iteration is not None:
            on_iteration(summary)

    first_failure = next((i for i in per_iteration if i.status != "ok"), None)
    status = first_failure.status if first_failure is not None else "ok"
    error = first_failure.error if first_failure is not None else None
    aggregated = _aggregate_criteria(specs, all_results)
    failures = tuple(dict.fromkeys(
        label for criterion in all_results for label in criterion.failure_labels
    ))
    return TaskResult(
        task_name=task.task_name,
        run_id=run_id,
        status=status,
        weighted_score=_weighted_score(specs, all_results),
        criterion_results=aggregated,
        per_iteration=tuple(per_iteration),
        num_iterations=len(per_iteration),
        failure_labels=failures,
        error=error,
    )
