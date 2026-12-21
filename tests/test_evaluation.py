"""Tests for the evaluation layer modeled after fe2/evals:
criteria weighting, iterations, persistence round-trip and suite loading."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fpga_autotest.evaluation import (  # noqa: E402
    BaseTask,
    CaseTask,
    CriterionResult,
    EvalStore,
    Suite,
    TaskArtifacts,
    criterion,
    load_suite,
    new_run_id,
    run_task,
    summarize_results,
)
from fpga_autotest.evaluation.core import CaseTask as _CaseTask  # noqa: E402
from fpga_autotest.framework.case import TestCase  # noqa: E402
from fpga_autotest.framework.config import PlatformConfig  # noqa: E402


def _cfg() -> PlatformConfig:
    return PlatformConfig()


class _PassCase(TestCase):
    name = "EVAL_PASS"
    title = "passes"
    timeout = 10

    async def run(self) -> None:
        self.ctx.checks.record("ok", True)


class _FailCase(TestCase):
    name = "EVAL_FAIL"
    title = "fails"
    timeout = 10

    async def run(self) -> None:
        self.ctx.checks.record("bad", False)


class _ScoreTask(CaseTask):
    """Adds a custom criterion on top of built-ins."""

    @criterion("custom_bonus", 0.70)
    def _bonus(self, artifacts: TaskArtifacts) -> CriterionResult:
        ok = artifacts.check_total > 0
        return CriterionResult(
            name="custom_bonus", score=1.0 if ok else 0.0, passed=ok, details=f"checks={artifacts.check_total}"
        )


@pytest.mark.asyncio
async def test_run_task_aggregates_iterations_and_custom_criterion(tmp_path: Path) -> None:
    task = _ScoreTask(_PassCase, iterations=2)
    result = await run_task(task, _cfg(), tmp_path, run_id="r1", task_index=0)
    assert result.status == "ok"
    assert result.num_iterations == 2
    assert result.weighted_score == pytest.approx(1.0)
    names = {c.name for c in result.criterion_results}
    assert {"run_completed", "checks_passed", "no_unexpected_error", "custom_bonus"} <= names
    summary = summarize_results([result])
    assert summary.passed_cases == 1 and summary.pass_rate == 1.0
    assert summary.total_iterations == 2
    custom = next(c for c in summary.criteria if c.name == "custom_bonus")
    assert custom.passed_cases == 1 and custom.total_cases == 1


@pytest.mark.asyncio
async def test_run_task_failed_case_scores_below_one(tmp_path: Path) -> None:
    task = CaseTask(_FailCase, iterations=1)
    result = await run_task(task, _cfg(), tmp_path, run_id="r1", task_index=0)
    assert result.status == "failed"
    assert result.weighted_score < 1.0
    assert "checks_failed" in result.failure_labels
    assert result.per_iteration[0].artifacts.check_failed == 1


@pytest.mark.asyncio
async def test_persistence_roundtrip(tmp_path: Path) -> None:
    task = _ScoreTask(_PassCase, iterations=2)
    result = await run_task(task, _cfg(), tmp_path / "ws", run_id="r1", task_index=0)
    run_id = new_run_id("unit")
    store = EvalStore(tmp_path / "evals.db")
    store.create_run(run_id, "unit", "suite.py", [("EVAL_PASS", 2)])
    store.start_case(run_id, 0)
    for it in result.per_iteration:
        store.record_iteration(run_id, 0, it)
    store.complete_case(run_id, 0, result)
    store.finish_run(run_id, "completed")
    loaded = store.get_task_results(run_id)
    store.close()
    assert len(loaded) == 1
    assert loaded[0].task_name == "EVAL_PASS"
    assert loaded[0].num_iterations == 2
    assert loaded[0].weighted_score == pytest.approx(result.weighted_score)
    assert loaded[0].criterion_results[0].name == result.criterion_results[0].name


def test_load_suite_and_validate(tmp_path: Path) -> None:
    suite_file = tmp_path / "suite.py"
    suite_file.write_text(
        "from fpga_autotest.framework.case import TestCase\n"
        "from fpga_autotest.evaluation import CaseTask, Suite\n"
        "class LocalCase(TestCase):\n"
        "    name = 'LOCAL_CASE'\n"
        "    title = 'fixture'\n"
        "    async def run(self):\n"
        "        self.ctx.checks.record('ok', True)\n"
        "suite = Suite(name='demo', tasks=[CaseTask(LocalCase, iterations=1)])\n",
        encoding="utf-8",
    )
    suite = load_suite(suite_file)
    assert suite.name == "demo"
    assert suite.tasks[0].task_name == "LOCAL_CASE"

    with pytest.raises(ValueError):
        Suite(name="empty", tasks=[])


def test_base_task_default_criteria_weights() -> None:
    task = BaseTask()
    specs = task.criteria()
    names = {s.name: s.weight for s in specs}
    assert names == {"run_completed": 0.10, "checks_passed": 0.10, "no_unexpected_error": 0.10}
