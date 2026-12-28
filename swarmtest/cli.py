"""Command-line runner for the low-power automated test platform.

Subcommands:
  run     run test cases (optionally auto-starting the local firmware simulator)
  sim     start the local firmware simulator and block
  build   build firmware (defconfig + make)
  list    list registered test cases
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Type

from .cases import registry as case_registry
from .cases.registry import ALL_CASES, CASE_BY_NAME
from .framework.config import PlatformConfig
from .framework.engine import TestEngine
from .framework.firmware import FirmwareWorkflow
from .framework.form import build_scripted_cases, load_form, render_plan
from .framework.report import write_reports
from .framework.knowledge import DEFAULT_KNOWLEDGE_DIR, KnowledgeBase, init_knowledge_dir
from .framework.runtime_env import prepare_sim
from .evaluation.cli import register_eval_subcommands
from .sim.server import SimServer


def _load_config(path: str | None) -> tuple[PlatformConfig, Path]:
    if path:
        cfg_path = Path(path)
    else:
        try:
            from .framework.project import load_project
            project = load_project()
            case_registry.reload_registry(project.name)
            cfg_path = project.config_path or (Path(__file__).resolve().parents[1] / "configs" / "local.json")
        except FileNotFoundError:
            cfg_path = Path(__file__).resolve().parents[1] / "configs" / "local.json"
    if not cfg_path.is_file() and not path:
        from .framework.project import default_config, load_project
        try:
            project = load_project()
            return default_config(project), Path.cwd()
        except FileNotFoundError:
            pass
    return PlatformConfig.load(cfg_path), cfg_path.parent


async def _run(args: argparse.Namespace) -> int:
    cfg, _ = _load_config(args.config)
    if getattr(args, "form", None):
        form_cases = build_scripted_cases(load_form(args.form))
        if not form_cases:
            print(f"No runnable cases (with commands) found in form: {args.form}")
            return 1
        cases = form_cases
    else:
        cases = [CASE_BY_NAME[n] for n in args.cases] if args.cases else ALL_CASES
    if args.tag:
        cases = [c for c in cases if args.tag in c.tags]
    run_root = Path(args.out) if args.out else Path("runs")

    sim = await prepare_sim(cfg, force_sim=args.sim)

    engine = TestEngine(cfg, run_root)
    try:
        results = await engine.run_cases(cases)
        env = {
            "dut_id": cfg.dut_id,
            "mode": "simulator" if sim else "hardware",
            "targets": {n: tc.conn for n, tc in cfg.targets.items()},
            "firmware_repo": cfg.firmware.repo_dir,
            "defconfig": cfg.firmware.defconfig,
        }
        json_path, md_path = write_reports(engine.run_dir, engine.run_id, results, env)
    finally:
        engine.close()
        if sim is not None:
            await sim.stop()

    passed = sum(1 for r in results if r.status == "passed")
    print(f"\nSummary: {passed}/{len(results)} passed")
    print(f"Report: {md_path}")
    print(f"JSON:   {json_path}")
    return 0 if passed == len(results) else 1


def _project_cases(args: argparse.Namespace) -> tuple[Any, list[Type[TestCase]]]:
    """Load the active workspace project + selected cases for export."""
    from .framework.project import load_project
    from .export import select_cases

    project = load_project()
    reg = project.load_cases()
    names = args.cases if getattr(args, "cases", None) else None
    cases = select_cases(reg.cases, names)
    if not cases:
        raise SystemExit("no cases to export (project has no cases)")
    return project, cases


def _export(args: argparse.Namespace) -> int:
    from .export import export_excel, export_python

    project, cases = _project_cases(args)
    fmt = args.format
    if fmt == "python":
        fmt = "py"
    if fmt == "xlsx":
        out = Path(args.out) if args.out else Path("exports") / "cases_export.xlsx"
        path = export_excel(cases, out, project=project, form_path=args.form)
        print(f"Exported {len(cases)} case(s) -> {path}")
        return 0
    # python: CIDA-style TestScript tree (default exports/cases_standalone)
    out_dir = Path(args.out) if args.out else Path("exports") / "cases_standalone"
    out_path = export_python(cases, out_dir, project=project)
    case_dirs = sorted(p.parent for p in out_path.rglob("script.py"))
    print(f"Exported {len(cases)} case(s) -> {out_path}/TestScript/")
    print("  shared: swarmtest_runtime.py, swarmtest_utils.py")
    print(f"  cases:  {', '.join(p.name for p in case_dirs)}")
    return 0


def _build(args: argparse.Namespace) -> int:
    cfg, _ = _load_config(args.config)
    wf = FirmwareWorkflow(cfg.firmware)
    img = wf.build(defconfig=args.defconfig)
    print(f"Built: {img.path} size={img.size} sha256={img.sha256}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swarmtest")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="run test cases")
    p_run.add_argument("--config", default=None)
    p_run.add_argument("--cases", nargs="*", default=None, help="case names")
    p_run.add_argument("--form", default=None, help="run cases generated from a case form")
    p_run.add_argument("--tag", default=None, help="run cases with this tag")
    p_run.add_argument("--sim", action="store_true", help="force local simulator")
    p_run.add_argument("--out", default=None, help="run output root (default: runs)")
    p_run.set_defaults(func=lambda a: asyncio.run(_run(a)))

    p_form = sub.add_parser("form", help="parse a case form into a verification plan and case skeletons")
    p_form.add_argument("form_path", help="case form file (.md/.csv/.yaml/.json)")
    p_form.add_argument("--doc", default=None, help="module documentation markdown to append as context")
    p_form.add_argument("--plan-out", default=None, help="write the generated verification plan here")
    p_form.add_argument("--list", action="store_true", help="list parsed case ids and skip plan output")
    p_form.set_defaults(func=_form)

    p_export = sub.add_parser("export", help="export cases to Excel form xlsx or standalone Python")
    p_export.add_argument("--format", dest="format", choices=("xlsx", "py", "python"), default="xlsx",
                          help="export format (default: xlsx)")
    p_export.add_argument("--cases", nargs="*", default=None, help="case names; default: all project cases")
    p_export.add_argument("--form", default=None, help="form source for 21-column rows (.xlsx or .json); default: forms/ in project")
    p_export.add_argument("--out", default=None, help="xlsx: output file; python: output directory (default: exports/cases_export.xlsx or exports/cases_standalone)")
    p_export.set_defaults(func=_export)

    p_build = sub.add_parser("build", help="build the 1650L_1920 firmware")
    p_build.add_argument("--config", default=None)
    p_build.add_argument("--defconfig", default=None)
    p_build.set_defaults(func=_build)

    p_sim = sub.add_parser("sim", help="start the local firmware simulator")
    p_sim.add_argument("--host", default="127.0.0.1")
    p_sim.add_argument("--port", type=int, default=2323)
    p_sim.set_defaults(func=_sim)

    p_list = sub.add_parser("list", help="list test cases")
    p_list.set_defaults(func=_list)
    register_eval_subcommands(sub)

    p_kb = sub.add_parser("knowledge", help="local project knowledge base (not committed to git)")
    kb_sub = p_kb.add_subparsers(dest="knowledge_command", required=True)
    p_kb_init = kb_sub.add_parser("init", help="create knowledge skeleton")
    p_kb_init.add_argument("dir", nargs="?", default=str(DEFAULT_KNOWLEDGE_DIR))
    p_kb_init.add_argument("--project", default="1650L_1920")
    p_kb_init.add_argument("--force", action="store_true")
    p_kb_init.set_defaults(func=_knowledge_init)
    p_kb_show = kb_sub.add_parser("show", help="show knowledge summary")
    p_kb_show.add_argument("--dir", default=None)
    p_kb_show.set_defaults(func=_knowledge_show)
    p_kb_search = kb_sub.add_parser("search", help="search knowledge base")
    p_kb_search.add_argument("query")
    p_kb_search.add_argument("--dir", default=None)
    p_kb_search.set_defaults(func=_knowledge_search)
    p_kb_resolve = kb_sub.add_parser("resolve", help="resolve symbolic address")
    p_kb_resolve.add_argument("spec")
    p_kb_resolve.add_argument("--dir", default=None)
    p_kb_resolve.set_defaults(func=_knowledge_resolve)

    p_agent = sub.add_parser("agent", help="agent-driven case execution with failure diagnosis")
    agent_sub = p_agent.add_subparsers(dest="agent_command", required=True)
    p_agent_run = agent_sub.add_parser("run", help="run cases, diagnose failures, print analysis")
    p_agent_run.add_argument("--config", default=None)
    p_agent_run.add_argument("--cases", nargs="*", default=None)
    p_agent_run.add_argument("--tag", default=None)
    p_agent_run.add_argument("--sim", action="store_true")
    p_agent_run.add_argument("--knowledge", default=None, help="knowledge directory")
    p_agent_run.add_argument("--out", default=None, help="agent data dir (default: var/agent)")
    p_agent_run.add_argument("--run-id", default=None)
    p_agent_run.add_argument("--run-prefix", default=None,
                             help="custom run id prefix for this run (default: agent)")
    p_agent_run.add_argument("--allow-edits", action="store_true",
                             help="allow diagnosis to temporarily edit case/firmware code (restored after run, patch saved)")
    p_agent_run.set_defaults(func=lambda a: asyncio.run(_agent_run(a)))
    p_agent_runs = agent_sub.add_parser("runs", help="list agent runs")
    p_agent_runs.add_argument("--out", default=None)
    p_agent_runs.set_defaults(func=_agent_runs)
    p_agent_show = agent_sub.add_parser("show", help="show an agent run with diagnosis timeline")
    p_agent_show.add_argument("run_id", nargs="?", default=None)
    p_agent_show.add_argument("--out", default=None)
    p_agent_show.set_defaults(func=_agent_show)

    p_proj = sub.add_parser("project", help="manage untracked project workspaces")
    proj_sub = p_proj.add_subparsers(dest="project_command", required=True)
    p_proj_init = proj_sub.add_parser("init", help="create a project skeleton under workspace/projects/<name>")
    p_proj_init.add_argument("name")
    p_proj_init.add_argument("--force", action="store_true")
    p_proj_init.add_argument("--no-activate", action="store_true")
    p_proj_init.set_defaults(func=_project_init)
    p_proj_list = proj_sub.add_parser("list", help="list projects in the workspace")
    p_proj_list.set_defaults(func=_project_list)
    p_proj_show = proj_sub.add_parser("show", help="show active project details")
    p_proj_show.add_argument("name", nargs="?", default=None)
    p_proj_show.set_defaults(func=_project_show)

    p_web = sub.add_parser("web", help="start the web workbench")
    p_web.add_argument("--config", default=None)
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, default=8080)
    p_web.add_argument("--data-dir", default=None)
    p_web.add_argument("--knowledge", default=None)
    p_web.set_defaults(func=_web)

    p_cida = sub.add_parser("cida", help="CIDA/TEPManager executor agent")
    cida_sub = p_cida.add_subparsers(dest="cida_command", required=True)
    p_cida_serve = cida_sub.add_parser(
        "serve", help="listen for CIDA sendTC/stopTEP/closeTEP and run SwarmTest cases",
    )
    p_cida_serve.add_argument("--config", default=None)
    p_cida_serve.add_argument("--project", default=None)
    p_cida_serve.add_argument("--environment", default=None)
    p_cida_serve.add_argument("--sim", action="store_true")
    p_cida_serve.add_argument("--host", default=None, help="listen host (default: config or 0.0.0.0)")
    p_cida_serve.add_argument("--port", type=int, default=None,
                              help="listen port (default: config or 1024)")
    p_cida_serve.add_argument("--manager-url", default=None)
    p_cida_serve.add_argument("--advertise-host", default=None)
    p_cida_serve.add_argument(
        "--script-max-runtime", type=float, default=None,
        help="per-case script runtime limit seconds (0 = unlimited; default: config or unlimited)",
    )
    p_cida_serve.add_argument("--data-dir", default="var/web")
    p_cida_serve.add_argument("--no-register", action="store_true",
                              help="do not register/keepalive/upload/complete with TEPManager")
    p_cida_serve.set_defaults(func=_cida_serve)

    args = parser.parse_args(argv)
    return args.func(args)


def _list(args: argparse.Namespace) -> int:
    case_registry.reload_registry()
    for c in ALL_CASES:
        print(f"{c.name:22s} [{','.join(c.tags)}] {c.title}")
    return 0


def _form(args: argparse.Namespace) -> int:
    cases = load_form(args.form_path)
    if args.list:
        for c in cases:
            cmds = len(c.commands)
            print(f"{c.id:24s} [{c.module or '-'}] {c.title}  ({cmds} cmd)")
        return 0
    doc = ""
    if args.doc:
        doc = Path(args.doc).read_text(encoding="utf-8")
    plan = render_plan(cases, module_doc=doc, source=args.form_path)
    if args.plan_out:
        out = Path(args.plan_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(plan, encoding="utf-8")
        print(f"Plan written: {out}")
    else:
        print(plan)
    return 0


def _sim(args: argparse.Namespace) -> int:
    asyncio.run(_serve_sim(args.host, args.port))
    return 0


async def _serve_sim(host: str, port: int) -> None:
    srv = SimServer(host, port)
    await srv.start()
    print(f"firmware simulator listening on {host}:{srv.port}")
    try:
        await asyncio.Event().wait()
    finally:
        await srv.stop()


def _knowledge_init(args: argparse.Namespace) -> int:
    root = init_knowledge_dir(Path(args.dir), project=args.project, force=args.force)
    print(f"Knowledge base created: {root}")
    return 0


def _knowledge_show(args: argparse.Namespace) -> int:
    try:
        kb = KnowledgeBase.load(args.dir or DEFAULT_KNOWLEDGE_DIR)
    except FileNotFoundError as exc:
        print(exc)
        return 1
    import json
    print(json.dumps(kb.summary(), ensure_ascii=False, indent=2))
    return 0


def _knowledge_search(args: argparse.Namespace) -> int:
    try:
        kb = KnowledgeBase.load(args.dir or DEFAULT_KNOWLEDGE_DIR)
    except FileNotFoundError as exc:
        print(exc)
        return 1
    import json
    hits = kb.search(args.query, limit=20)
    print(json.dumps(hits, ensure_ascii=False, indent=2))
    return 0


def _knowledge_resolve(args: argparse.Namespace) -> int:
    try:
        kb = KnowledgeBase.load(args.dir or DEFAULT_KNOWLEDGE_DIR)
    except FileNotFoundError as exc:
        print(exc)
        return 1
    try:
        addr = kb.resolve_address(args.spec)
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}")
        return 1
    print(f"{args.spec} = 0x{addr:08x}")
    return 0


async def _agent_run(args: argparse.Namespace) -> int:
    from .agent.permissions import OPERATOR_PROFILE, resolve_run_profile
    from .agent.runner import make_agent_runner
    from .agent.store import AgentStore, new_agent_run_id
    from .cases.registry import CASE_BY_NAME

    cfg, _ = _load_config(args.config)
    if getattr(args, "allow_edits", False):
        cfg.run_policy = {**(cfg.run_policy or {}), "allow_diagnose_edits": True}
    if args.cases:
        unknown = [n for n in args.cases if n not in CASE_BY_NAME]
        if unknown:
            print(f"unknown cases: {unknown}")
            return 2
        cases = [CASE_BY_NAME[n] for n in args.cases]
    else:
        cases = list(ALL_CASES)
    if args.tag:
        cases = [c for c in cases if args.tag in c.tags]
    out_dir = Path(args.out) if args.out else Path("var") / "agent"
    store = AgentStore(out_dir / "agent.db")
    run_id = args.run_id or new_agent_run_id(getattr(args, "run_prefix", None))
    knowledge_dir = args.knowledge
    if not knowledge_dir:
        try:
            from .framework.project import load_project
            kd = load_project().knowledge_dir
            knowledge_dir = kd if kd.is_dir() else None
        except FileNotFoundError:
            knowledge_dir = None
    policy = cfg.run_policy or {}
    resolved_project = ""
    try:
        from .framework.project import active_project_name
        resolved_project = active_project_name()
    except FileNotFoundError:
        pass
    profile = resolve_run_profile(
        OPERATOR_PROFILE,
        allow_diagnose_edits=bool(policy.get("allow_diagnose_edits", False)),
        project_id=resolved_project,
        firmware_allow=tuple(policy.get("firmware_edit_allow") or ()),
        firmware_deny=tuple(policy.get("firmware_edit_deny") or ()),
        high_risk_edits=bool(policy.get("high_risk_edits", False)),
    )
    runner = make_agent_runner(cfg, store=store, run_id=run_id,
                               knowledge_dir=knowledge_dir,
                               patch_dir=out_dir / "runs" / run_id / "patches",
                               profile=profile)
    sim = await prepare_sim(cfg, force_sim=args.sim)
    try:
        result = await runner.run(cases)
    finally:
        store.close()
        if sim is not None:
            await sim.stop()
    print("\n" + "=" * 60)
    print(result["final_analysis"])
    print("=" * 60)
    print(f"agent run: {result['run_id']}  verdict={result['verdict']}  status={result['status']}")
    return 0 if result["verdict"] == "pass" else 1


def _agent_runs(args: argparse.Namespace) -> int:
    from .agent.store import AgentStore
    out_dir = Path(args.out) if args.out else Path("var") / "agent"
    store = AgentStore(out_dir / "agent.db")
    try:
        for r in store.list_runs():
            print(f"{r['run_id']:40s} {r['status']:10s} verdict={r.get('verdict') or '-':7s} {r['started_at']}")
    finally:
        store.close()
    return 0


def _agent_show(args: argparse.Namespace) -> int:
    from .agent.store import AgentStore
    out_dir = Path(args.out) if args.out else Path("var") / "agent"
    store = AgentStore(out_dir / "agent.db")
    try:
        run_id = args.run_id
        if run_id is None:
            runs = store.list_runs()
            if not runs:
                print("no agent runs")
                return 1
            run_id = runs[0]["run_id"]
        run = store.get_run(run_id)
        if run is None:
            print(f"agent run {run_id!r} not found")
            return 1
        print(f"Run {run['run_id']}  status={run['status']}  verdict={run.get('verdict')}")
        print(f"Started {run['started_at']}  finished {run.get('finished_at')}")
        print("-" * 60)
        for c in store.get_cases(run_id):
            ck = c.get("checks") or {}
            print(f"CASE {c['case_name']:22s} {c['status']:8s} {c['duration_s']:.2f}s checks={ck.get('passed',0)}/{ck.get('total',0)}")
            if c.get("error"):
                print(f"  error: {c['error']}")
            diag = c.get("diagnosis")
            if diag:
                print(f"  root_cause: {diag.get('root_cause')}")
                for h in (diag.get("hypotheses") or [])[:3]:
                    print(f"    - [{h.get('confidence')}] {h.get('cause')} :: {h.get('suggestion')}")
        print("-" * 60)
        print(run.get("final_analysis") or "")
        events = store.get_events(run_id)
        if events:
            print("-" * 60)
            print("Timeline:")
            for ev in events:
                print(f"  #{ev['seq']:02d} [{ev['kind']}] {ev['title']}")
    finally:
        store.close()
    return 0


def _project_init(args: argparse.Namespace) -> int:
    from .framework.project import init_project, workspace_root
    try:
        pdir = init_project(args.name, set_active=not args.no_activate, force=args.force)
    except FileExistsError as exc:
        print(exc)
        return 1
    print(f"Project created: {pdir}")
    print(f"Workspace root: {workspace_root()} (gitignored)")
    return 0


def _project_list(args: argparse.Namespace) -> int:
    from .framework.project import active_project_name, workspace_root
    ws = workspace_root()
    projects = ws / "projects"
    if not projects.is_dir():
        print(f"No projects under {ws}")
        return 0
    try:
        active = active_project_name(ws)
    except FileNotFoundError:
        active = ""
    for pdir in sorted(p for p in projects.iterdir() if p.is_dir()):
        mark = "*" if pdir.name == active else " "
        cases_dir = pdir / "cases"
        n = len(list(cases_dir.glob("*.py"))) if cases_dir.is_dir() else 0
        has_kb = (pdir / "knowledge").is_dir()
        print(f"{mark} {pdir.name:24s} cases_modules={n} knowledge={'yes' if has_kb else 'no'}")
    return 0


def _project_show(args: argparse.Namespace) -> int:
    from .framework.project import load_project
    project = load_project(args.name)
    reg = project.load_cases()
    kb = project.knowledge()
    print(f"name:       {project.name}")
    print(f"root:       {project.root}")
    print(f"config:     {project.config_path or '(default)'}")
    print(f"cases:      {len(reg.cases)}")
    for c in reg.cases:
        print(f"  - {c.name:22s} [{','.join(c.tags)}] {c.title}")
    print(f"knowledge:  {kb.summary() if kb else 'none'}")
    return 0


def _web(args: argparse.Namespace) -> int:
    from .web.server import serve_web
    cfg, _ = _load_config(args.config)
    serve_web(cfg, host=args.host, port=args.port,
              data_dir=Path(args.data_dir) if args.data_dir else None,
              knowledge_dir=Path(args.knowledge) if args.knowledge else None)
    return 0


def _cida_serve(args: argparse.Namespace) -> int:
    import errno
    from .cida.agent import CidaAgent

    try:
        agent = CidaAgent(
            data_dir=Path(args.data_dir),
            project=args.project,
            config_path=args.config,
            environment_id=args.environment,
            force_sim=args.sim,
            host=args.host,
            port=args.port,
            manager_url=args.manager_url,
            advertise_host=args.advertise_host,
            script_max_runtime=args.script_max_runtime,
            register=False if args.no_register else None,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"启动失败：初始化 CIDA 执行机失败：{exc}", file=sys.stderr)
        return 1
    try:
        port = agent.start()
    except OSError as exc:
        port_hint = getattr(agent, "port", None)
        if exc.errno == errno.EADDRINUSE:
            print(
                f"启动失败：端口 {port_hint} 已被占用（{agent.host}:{port_hint}）。\n"
                f"  1) 查看占用进程：lsof -iTCP:{port_hint} -sTCP:LISTEN -P -n\n"
                f"  2) 停止占用进程后重试，或改用其他端口：swarmtest cida serve --port {int(port_hint) + 1}",
                file=sys.stderr,
            )
        else:
            print(f"启动失败：无法监听 {agent.host}:{port_hint}：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"启动失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(f"SwarmTest CIDA 执行机监听: http://{agent.host}:{port}")
    print(f"  TEP id:      {agent.tep_id}")
    print(f"  project:     {agent.project_name or '(未找到工程)'}")
    print(f"  environment: {agent.environment_id or '(自动: task env -> active)'}")
    print(f"  script_max:  {'unlimited' if agent.script_max_runtime <= 0 else f'{agent.script_max_runtime:g}s'}")
    print(f"  sim:         {'forced (--sim)' if agent.force_sim else 'project/env config'}")
    print(f"  manager:     {agent.manager_url or '(未配置，仅监听；不上传/complete)'}")
    print(f"  register:    {'yes' if agent.manager_url and agent.register else 'no'}")
    print("按 Ctrl+C 停止")
    try:
        agent.wait()
    except KeyboardInterrupt:
        print("\n正在停止 CIDA 执行机...")
    finally:
        agent.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
