"""Evaluation CLI: list / run / summarize (modeled after fe2/evals/cli.py)."""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from typing import Any

from ..framework.config import PlatformConfig
from .core import BaseTask, CaseTask, TaskResult
from .persistence import EvalStore, new_run_id
from .reporting import summarize_results, write_eval_report
from .runner import run_task
from .suite import Suite, load_suite


def _default_evals_dir() -> Path:
    return Path("evals")


def _load_config(path: str | None) -> PlatformConfig:
    if path:
        return PlatformConfig.load(Path(path))
    from ..framework.project import default_config, load_project
    try:
        project = load_project()
    except FileNotFoundError:
        return PlatformConfig()
    return PlatformConfig.load(project.config_path) if project.config_path else default_config(project)


async def _prepare_targets(cfg: PlatformConfig, *, force_sim: bool) -> Any:
    """Start the simulator if configured and point targets at it. Returns server or None."""
    if not (force_sim or cfg.sim.get("autostart")):
        return None
    from ..sim.server import SimServer
    port = int(cfg.sim.get("port", 2323))
    sim = SimServer(host="127.0.0.1", port=port,
                    faults=cfg.sim.get("faults") or None)
    await sim.start()
    for tc in cfg.targets.values():
        tc.conn["host"] = "127.0.0.1"
        tc.conn["port"] = sim.port
        tc.conn.setdefault("connect_minwait", 0.1)
        tc.read_timeout = min(tc.read_timeout, 0.4)
        tc.post_send_delay = min(tc.post_send_delay, 0.01)
        tc.send_chunk_size = max(tc.send_chunk_size, 64)
    return sim


async def _run(args: argparse.Namespace) -> int:
    cfg = _load_config(args.config)
    suite = load_suite(args.suite)
    if args.iterations is not None:
        for task in suite.tasks:
            task.iterations = args.iterations
    evals_dir = Path(args.dir) if args.dir else _default_evals_dir()
    evals_dir.mkdir(parents=True, exist_ok=True)
    store = EvalStore(evals_dir / "evals.db")
    store.interrupt_unfinished_runs()
    run_id = args.run_id or new_run_id(suite.name)
    if store.get_run(run_id) is not None:
        print(f"Eval run {run_id!r} already exists")
        store.close()
        return 2

    tasks: list[BaseTask] = list(suite.tasks)
    store.create_run(run_id, suite.name, str(Path(args.suite)), [
        (t.task_name, t.iterations) for t in tasks
    ])

    sim = await _prepare_targets(cfg, force_sim=args.sim)
    results: list[TaskResult] = []
    try:
        for idx, task in enumerate(tasks):
            store.start_case(run_id, idx)

            def on_iteration(summary: Any, *, case_index: int = idx) -> None:
                store.record_iteration(run_id, case_index, summary)
                print(
                    f"  [{task.task_name}] iter {summary.iteration + 1}/{task.iterations} "
                    f"status={summary.status} score={summary.score:.3f}"
                )

            print(f"==> {task.task_name} (iterations={task.iterations})")
            result = await run_task(
                task, cfg, evals_dir / "workspaces",
                run_id=run_id, task_index=idx, on_iteration=on_iteration,
            )
            store.complete_case(run_id, idx, result)
            results.append(result)
            print(
                f"    -> {result.status} score={result.weighted_score:.3f} "
                f"criteria=" + ", ".join(
                    f"{c.name}={c.score:.2f}{'' if c.passed else '(FAIL)'}"
                    for c in result.criterion_results
                )
            )
    except Exception as exc:  # noqa: BLE001
        store.finish_run(run_id, "failed", f"{type(exc).__name__}: {exc}")
        raise
    finally:
        store.close()
        if sim is not None:
            await sim.stop()

    failed = sum(1 for r in results if r.status != "ok")
    store = EvalStore(evals_dir / "evals.db")
    store.finish_run(run_id, "completed" if failed == 0 else "failed")
    store.close()

    summary = summarize_results(results)
    report_dir = evals_dir / "runs" / run_id
    json_path, md_path = write_eval_report(
        report_dir, summary, results,
        environment={"dut_id": cfg.dut_id, "suite": suite.name, "mode": "simulator" if sim else "hardware"},
    )
    print(
        f"\nSummary: {summary.passed_cases}/{summary.total_cases} passed, "
        f"mean_score={summary.mean_weighted_score:.3f}, pass_rate={summary.pass_rate:.1%}"
    )
    print(f"Report: {md_path}")
    print(f"JSON:   {json_path}")
    if failed and not args.allow_failures:
        return 1
    return 0


def _summarize(args: argparse.Namespace) -> int:
    evals_dir = Path(args.dir) if args.dir else _default_evals_dir()
    store = EvalStore(evals_dir / "evals.db")
    try:
        run_id = args.run_id
        if run_id is None:
            runs = store.list_runs()
            if not runs:
                print("No eval runs recorded")
                return 1
            run_id = runs[0].run_id
        run = store.get_run(run_id)
        if run is None:
            print(f"Eval run {run_id!r} not found")
            return 1
        results = store.get_task_results(run_id)
        print(f"Run: {run.run_id}  suite={run.suite_name}  status={run.status}")
        for r in results:
            checks_ok = sum(it.artifacts.check_passed for it in r.per_iteration)
            checks_total = sum(it.artifacts.check_total for it in r.per_iteration)
            print(
                f"  {r.task_name:22s} {r.status:8s} score={r.weighted_score:.3f} "
                f"iters={r.num_iterations} checks={checks_ok}/{checks_total}"
            )
            for c in r.criterion_results:
                print(f"      - {c.name:22s} {c.score:.2f} {'PASS' if c.passed else 'FAIL'} {c.details}")
        summary = summarize_results(results) if results else None
        if summary is not None:
            print(
                f"Passed {summary.passed_cases}/{summary.total_cases}, "
                f"mean_score={summary.mean_weighted_score:.3f}"
            )
        if args.report and summary is not None:
            report_dir = evals_dir / "runs" / run_id
            jp, mp = write_eval_report(report_dir, summary, results)
            print(f"Report: {mp}\nJSON:   {jp}")
    finally:
        store.close()
    return 0


def _list(args: argparse.Namespace) -> int:
    if args.suite:
        suite = load_suite(args.suite)
        print(f"Suite: {suite.name} ({len(suite.tasks)} tasks)")
        for t in suite.tasks:
            print(f"  {t.task_name:22s} iters={t.iterations} tags={','.join(t.tags)}")
        return 0
    from ..cases import registry as case_registry
    case_registry.reload_registry()
    ALL_CASES = case_registry.ALL_CASES
    print(f"{len(ALL_CASES)} registered cases (wrapped as CaseTask)")
    for c in ALL_CASES:
        print(f"  {c.name:22s} [{','.join(c.tags)}] {c.title}")
    return 0


def register_eval_subcommands(sub: Any) -> None:
    p_eval = sub.add_parser("eval", help="evaluation layer: suites, criteria, iterations, persistence")
    eval_sub = p_eval.add_subparsers(dest="eval_command", required=True)

    p_list = eval_sub.add_parser("list", help="list tasks in a suite or registered cases")
    p_list.add_argument("--suite", default=None, help="suite .py file")
    p_list.set_defaults(func=_list)

    p_run = eval_sub.add_parser("run", help="run an evaluation suite")
    p_run.add_argument("suite", help="suite .py file")
    p_run.add_argument("--config", default=None)
    p_run.add_argument("--sim", action="store_true", help="force local simulator")
    p_run.add_argument("--dir", default=None, help="eval directory (default: evals)")
    p_run.add_argument("--run-id", default=None)
    p_run.add_argument("--iterations", type=int, default=None, help="override iterations for all tasks")
    p_run.add_argument("--allow-failures", action="store_true")
    p_run.set_defaults(func=lambda a: asyncio.run(_run(a)))

    p_sum = eval_sub.add_parser("summarize", help="show a stored eval run")
    p_sum.add_argument("run_id", nargs="?", default=None)
    p_sum.add_argument("--dir", default=None)
    p_sum.add_argument("--report", action="store_true", help="write report.json/md for the run")
    p_sum.set_defaults(func=_summarize)
