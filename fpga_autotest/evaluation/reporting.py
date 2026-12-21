"""Aggregate task results into a SummaryReport (modeled after fe2/evals/reporting.py)."""
from __future__ import annotations

import datetime
import json
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .core import CriterionAggregate, SummaryReport, TaskResult


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _rate(count: int, total: int) -> float:
    return count / total if total else 0.0


def summarize_results(results: Sequence[TaskResult]) -> SummaryReport:
    weighted_scores = [r.weighted_score for r in results]
    status_counts: Counter[str] = Counter()
    failure_counts: Counter[str] = Counter()
    criterion_scores: dict[str, list[float]] = {}
    criterion_passed: Counter[str] = Counter()
    criterion_seen: Counter[str] = Counter()
    passed_cases = 0
    total_iterations = 0

    for result in results:
        status_counts[result.status] += 1
        if result.status == "ok" and all(c.passed for c in result.criterion_results):
            passed_cases += 1
        failure_counts.update(result.failure_labels)
        total_iterations += result.num_iterations
        for criterion in result.criterion_results:
            criterion_seen[criterion.name] += 1
            criterion_scores.setdefault(criterion.name, []).append(criterion.score)
            if criterion.passed:
                criterion_passed[criterion.name] += 1

    criteria = tuple(
        CriterionAggregate(
            name=name,
            mean_score=_mean(criterion_scores[name]),
            pass_rate=_rate(criterion_passed[name], criterion_seen[name]),
            passed_cases=criterion_passed[name],
            total_cases=criterion_seen[name],
        )
        for name in sorted(criterion_seen)
    )
    run_ids = {r.run_id for r in results}
    return SummaryReport(
        run_id=next(iter(run_ids)) if len(run_ids) == 1 else None,
        total_cases=len(results),
        passed_cases=passed_cases,
        failed_cases=len(results) - passed_cases,
        pass_rate=_rate(passed_cases, len(results)),
        mean_weighted_score=_mean(weighted_scores),
        status_counts=dict(sorted(status_counts.items())),
        failure_counts=dict(sorted(failure_counts.items())),
        criteria=criteria,
        total_iterations=total_iterations,
    )


def write_eval_report(
    out_dir: Path,
    summary: SummaryReport,
    results: Sequence[TaskResult],
    environment: dict[str, Any] | None = None,
) -> tuple[Path, Path]:
    """Write report.json + report.md for an evaluation run."""
    out_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "summary": {
            "run_id": summary.run_id,
            "total_cases": summary.total_cases,
            "passed_cases": summary.passed_cases,
            "failed_cases": summary.failed_cases,
            "pass_rate": summary.pass_rate,
            "mean_weighted_score": summary.mean_weighted_score,
            "status_counts": summary.status_counts,
            "failure_counts": summary.failure_counts,
            "total_iterations": summary.total_iterations,
            "criteria": [
                {
                    "name": c.name,
                    "mean_score": c.mean_score,
                    "pass_rate": c.pass_rate,
                    "passed_cases": c.passed_cases,
                    "total_cases": c.total_cases,
                }
                for c in summary.criteria
            ],
        },
        "environment": environment or {},
        "tasks": [
            {
                "task_name": r.task_name,
                "status": r.status,
                "weighted_score": r.weighted_score,
                "num_iterations": r.num_iterations,
                "error": r.error,
                "failure_labels": list(r.failure_labels),
                "criteria": [
                    {
                        "name": c.name, "score": c.score, "passed": c.passed,
                        "details": c.details, "failure_labels": list(c.failure_labels),
                    }
                    for c in r.criterion_results
                ],
                "iterations": [
                    {
                        "iteration": it.iteration,
                        "status": it.status,
                        "score": it.score,
                        "duration_s": it.artifacts.duration_s,
                        "checks": {
                            "passed": it.artifacts.check_passed,
                            "total": it.artifacts.check_total,
                        },
                        "error": it.error,
                        "criteria": [
                            {"name": c.name, "score": c.score, "passed": c.passed,
                             "details": c.details}
                            for c in it.criterion_results
                        ],
                    }
                    for it in r.per_iteration
                ],
            }
            for r in results
        ],
    }
    json_path = out_dir / "report.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        f"# FPGA 评测报告 — {summary.run_id or ''}",
        "",
        f"- 生成时间：{payload['generated_at']}",
        f"- 用例：{summary.passed_cases}/{summary.total_cases} 通过 "
        f"（pass_rate={summary.pass_rate:.1%}）",
        f"- 加权平均分：{summary.mean_weighted_score:.3f}",
        f"- 状态分布：{summary.status_counts}",
        f"- 失败标签：{summary.failure_counts or '无'}",
        "",
        "## 评分项汇总",
        "",
        "| Criterion | Mean Score | Pass Rate | Passed/Total |",
        "| :--- | ---: | ---: | ---: |",
    ]
    for c in summary.criteria:
        lines.append(f"| {c.name} | {c.mean_score:.3f} | {c.pass_rate:.1%} | {c.passed_cases}/{c.total_cases} |")
    lines += [
        "",
        "## 任务结果",
        "",
        "| Task | Status | Score | Iterations | Checks | Error |",
        "| :--- | :--- | ---: | ---: | ---: | :--- |",
    ]
    for r in results:
        ok_checks = sum(it.artifacts.check_passed for it in r.per_iteration)
        all_checks = sum(it.artifacts.check_total for it in r.per_iteration)
        lines.append(
            f"| {r.task_name} | **{r.status.upper()}** | {r.weighted_score:.3f} | "
            f"{r.num_iterations} | {ok_checks}/{all_checks} | {r.error or ''} |"
        )
    for r in results:
        lines += ["", f"### {r.task_name}", ""]
        lines += [
            "| Criterion | Score | Passed | Details |",
            "| :--- | ---: | :--- | :--- |",
        ]
        for c in r.criterion_results:
            lines.append(f"| {c.name} | {c.score:.3f} | {'PASS' if c.passed else 'FAIL'} | {c.details} |")
        if len(r.per_iteration) > 1:
            lines += ["", "| Iteration | Status | Score | Duration | Checks |",
                      "| ---: | :--- | ---: | ---: | ---: |"]
            for it in r.per_iteration:
                lines.append(
                    f"| {it.iteration} | {it.status} | {it.score:.3f} | "
                    f"{it.artifacts.duration_s:.2f}s | {it.artifacts.check_passed}/{it.artifacts.check_total} |"
                )
    md_path = out_dir / "report.md"
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path
