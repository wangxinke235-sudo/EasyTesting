"""Evaluation layer modeled after fe2/evals: Task / Suite / Criterion / Iteration / persistence."""
from .core import (
    BaseTask,
    CaseTask,
    CriterionAggregate,
    CriterionResult,
    IterationSummary,
    ResourcePolicy,
    SummaryReport,
    TaskArtifacts,
    TaskResult,
    criterion,
)
from .persistence import EvalStore, new_run_id
from .reporting import summarize_results
from .runner import run_task
from .suite import Suite, load_suite

__all__ = [
    "BaseTask",
    "CaseTask",
    "CriterionAggregate",
    "CriterionResult",
    "EvalStore",
    "IterationSummary",
    "ResourcePolicy",
    "Suite",
    "SummaryReport",
    "TaskArtifacts",
    "TaskResult",
    "criterion",
    "load_suite",
    "new_run_id",
    "run_task",
    "summarize_results",
]
