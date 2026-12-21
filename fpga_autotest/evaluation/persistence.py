"""SQLite persistence for evaluation runs (modeled after fe2/evals/persistence.py).

Tables:
  eval_runs(run_id PK, suite_name, suite_path, status, started_at, finished_at, error)
  eval_cases(run_id, case_index, task_name, status, weighted_score, payload,
             started_at, finished_at, error, PK(run_id, case_index))
  eval_iterations(run_id, case_index, iteration, status, score, payload,
                  started_at, finished_at, error, PK(run_id, case_index, iteration))

`payload` holds the JSON-serialized TaskResult / IterationSummary for reporting.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .core import IterationSummary, SummaryReport, TaskResult


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_run_id(suite_name: str) -> str:
    clean = "".join(c if c.isalnum() or c in "._-" else "_" for c in suite_name).strip("._-")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{clean or 'suite'}__{stamp}__{uuid.uuid4().hex[:6]}"


@dataclass(frozen=True)
class EvalRunRecord:
    run_id: str
    suite_name: str
    suite_path: str
    status: str
    started_at: str
    finished_at: str | None
    error: str | None


class EvalStore:
    def __init__(self, database: Path) -> None:
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.database)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def close(self) -> None:
        self._conn.close()

    def _migrate(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS eval_runs (
                run_id TEXT PRIMARY KEY,
                suite_name TEXT NOT NULL,
                suite_path TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                error TEXT
            );
            CREATE TABLE IF NOT EXISTS eval_cases (
                run_id TEXT NOT NULL,
                case_index INTEGER NOT NULL,
                task_name TEXT NOT NULL,
                status TEXT NOT NULL,
                weighted_score REAL,
                payload TEXT,
                started_at TEXT,
                finished_at TEXT,
                error TEXT,
                PRIMARY KEY (run_id, case_index),
                FOREIGN KEY (run_id) REFERENCES eval_runs(run_id)
            );
            CREATE TABLE IF NOT EXISTS eval_iterations (
                run_id TEXT NOT NULL,
                case_index INTEGER NOT NULL,
                iteration INTEGER NOT NULL,
                status TEXT NOT NULL,
                score REAL,
                payload TEXT,
                started_at TEXT,
                finished_at TEXT,
                error TEXT,
                PRIMARY KEY (run_id, case_index, iteration),
                FOREIGN KEY (run_id, case_index) REFERENCES eval_cases(run_id, case_index)
            );
            """
        )
        self._conn.commit()

    # ---- runs -----------------------------------------------------------
    def create_run(self, run_id: str, suite_name: str, suite_path: str,
                   tasks: list[tuple[str, int]]) -> None:
        now = _now()
        with self._conn:
            self._conn.execute(
                "INSERT INTO eval_runs(run_id, suite_name, suite_path, status, started_at) "
                "VALUES (?, ?, ?, 'running', ?)",
                (run_id, suite_name, suite_path, now),
            )
            self._conn.executemany(
                "INSERT INTO eval_cases(run_id, case_index, task_name, status) VALUES (?, ?, ?, 'pending')",
                [(run_id, idx, name) for idx, (name, _) in enumerate(tasks)],
            )
            self._conn.executemany(
                "INSERT INTO eval_iterations(run_id, case_index, iteration, status) VALUES (?, ?, ?, 'pending')",
                [(run_id, idx, it) for idx, (_, iterations) in enumerate(tasks) for it in range(iterations)],
            )

    def start_case(self, run_id: str, case_index: int) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE eval_cases SET status='running', started_at=? WHERE run_id=? AND case_index=?",
                (_now(), run_id, case_index),
            )

    def complete_case(self, run_id: str, case_index: int, result: TaskResult) -> None:
        payload = json.dumps(_task_result_to_dict(result), ensure_ascii=False)
        with self._conn:
            self._conn.execute(
                "UPDATE eval_cases SET status=?, weighted_score=?, payload=?, finished_at=?, error=? "
                "WHERE run_id=? AND case_index=?",
                (result.status, result.weighted_score, payload, _now(), result.error, run_id, case_index),
            )

    def record_iteration(self, run_id: str, case_index: int, summary: IterationSummary) -> None:
        payload = json.dumps(_iteration_to_dict(summary), ensure_ascii=False)
        now = _now()
        with self._conn:
            self._conn.execute(
                "UPDATE eval_iterations SET status=?, score=?, payload=?, started_at=?, finished_at=?, error=? "
                "WHERE run_id=? AND case_index=? AND iteration=?",
                (summary.status, summary.score, payload, now, now, summary.error,
                 run_id, case_index, summary.iteration),
            )

    def finish_run(self, run_id: str, status: str, error: str | None = None) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE eval_runs SET status=?, finished_at=?, error=? WHERE run_id=?",
                (status, _now(), error, run_id),
            )

    def interrupt_unfinished_runs(self, reason: str = "Previous eval runner did not finish") -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE eval_runs SET status='interrupted', finished_at=?, error=? WHERE status='running'",
                (_now(), reason),
            )

    def get_run(self, run_id: str) -> EvalRunRecord | None:
        row = self._conn.execute("SELECT * FROM eval_runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return None
        return EvalRunRecord(**dict(row))

    def list_runs(self) -> list[EvalRunRecord]:
        rows = self._conn.execute("SELECT * FROM eval_runs ORDER BY started_at DESC").fetchall()
        return [EvalRunRecord(**dict(r)) for r in rows]

    def get_task_results(self, run_id: str) -> list[TaskResult]:
        rows = self._conn.execute(
            "SELECT payload FROM eval_cases WHERE run_id=? ORDER BY case_index", (run_id,)
        ).fetchall()
        out: list[TaskResult] = []
        for row in rows:
            if row["payload"]:
                out.append(_task_result_from_dict(json.loads(row["payload"])))
        return out

    def list_cases(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT run_id, case_index, task_name, status, weighted_score, started_at, finished_at, error "
            "FROM eval_cases WHERE run_id=? ORDER BY case_index=?",
            (run_id,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---- serialization ---------------------------------------------------------

def _criterion_to_dict(c: Any) -> dict[str, Any]:
    return {
        "name": c.name,
        "score": c.score,
        "passed": c.passed,
        "details": c.details,
        "failure_labels": list(c.failure_labels),
    }


def _criterion_from_dict(d: dict[str, Any]) -> Any:
    from .core import CriterionResult
    return CriterionResult(
        name=d["name"],
        score=float(d["score"]),
        passed=bool(d["passed"]),
        details=d.get("details", ""),
        failure_labels=tuple(d.get("failure_labels", ())),
    )


def _artifacts_to_dict(a: Any) -> dict[str, Any]:
    return {
        "status": a.status,
        "error": a.error,
        "duration_s": a.duration_s,
        "check_total": a.check_total,
        "check_passed": a.check_passed,
        "check_failed": a.check_failed,
        "result": a.result.to_dict() if a.result is not None else None,
    }


def _artifacts_from_dict(d: dict[str, Any]) -> Any:
    from ..framework.case import CaseResult
    from .core import TaskArtifacts
    raw = d.get("result")
    result = None
    if raw:
        result = CaseResult(
            case_id=raw.get("case_id", ""),
            name=raw.get("name", ""),
            title=raw.get("title", ""),
            status=raw.get("status", "error"),
            duration_s=float(raw.get("duration_s", 0.0)),
            checks=raw.get("checks", {}),
            error=raw.get("error"),
            steps=list(raw.get("steps", [])),
            started_at=raw.get("started_at", ""),
            attempts=int(raw.get("attempts", 1)),
        )
    return TaskArtifacts(
        status=d.get("status", "error"),
        result=result,
        error=d.get("error"),
        duration_s=float(d.get("duration_s", 0.0)),
    )


def _iteration_to_dict(s: IterationSummary) -> dict[str, Any]:
    return {
        "iteration": s.iteration,
        "status": s.status,
        "score": s.score,
        "criterion_results": [_criterion_to_dict(c) for c in s.criterion_results],
        "artifacts": _artifacts_to_dict(s.artifacts),
        "failure_labels": list(s.failure_labels),
        "error": s.error,
    }


def _iteration_from_dict(d: dict[str, Any]) -> IterationSummary:
    return IterationSummary(
        iteration=int(d["iteration"]),
        status=d["status"],
        score=float(d["score"]),
        criterion_results=tuple(_criterion_from_dict(c) for c in d.get("criterion_results", [])),
        artifacts=_artifacts_from_dict(d.get("artifacts", {})),
        failure_labels=tuple(d.get("failure_labels", ())),
        error=d.get("error"),
    )


def _task_result_to_dict(r: TaskResult) -> dict[str, Any]:
    return {
        "task_name": r.task_name,
        "run_id": r.run_id,
        "status": r.status,
        "weighted_score": r.weighted_score,
        "criterion_results": [_criterion_to_dict(c) for c in r.criterion_results],
        "per_iteration": [_iteration_to_dict(i) for i in r.per_iteration],
        "num_iterations": r.num_iterations,
        "failure_labels": list(r.failure_labels),
        "error": r.error,
    }


def _task_result_from_dict(d: dict[str, Any]) -> TaskResult:
    return TaskResult(
        task_name=d["task_name"],
        run_id=d["run_id"],
        status=d["status"],
        weighted_score=float(d.get("weighted_score", 0.0)),
        criterion_results=tuple(_criterion_from_dict(c) for c in d.get("criterion_results", [])),
        per_iteration=tuple(_iteration_from_dict(i) for i in d.get("per_iteration", [])),
        num_iterations=int(d.get("num_iterations", 1)),
        failure_labels=tuple(d.get("failure_labels", ())),
        error=d.get("error"),
    )


def summary_to_dict(summary: SummaryReport) -> dict[str, Any]:
    data = asdict(summary)
    data["criteria"] = [asdict(c) for c in summary.criteria]
    return data
