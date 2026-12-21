"""Run report writers: report.json + report.md alongside run logs."""
from __future__ import annotations

import datetime
import json
import platform
from pathlib import Path
from typing import Any

from .case import CaseResult


def write_reports(
    run_dir: Path,
    run_id: str,
    results: list[CaseResult],
    environment: dict[str, Any],
) -> tuple[Path, Path]:
    all_passed = all(r.status == "passed" for r in results)
    summary = {
        "run_id": run_id,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "host": platform.node(),
        "overall": "PASS" if all_passed else "FAIL",
        "totals": {
            "cases": len(results),
            "passed": sum(1 for r in results if r.status == "passed"),
            "failed": sum(1 for r in results if r.status == "failed"),
            "error": sum(1 for r in results if r.status in ("error", "timeout")),
            "checks_total": sum(r.checks.get("total", 0) for r in results),
            "checks_passed": sum(r.checks.get("passed", 0) for r in results),
            "checks_failed": sum(r.checks.get("failed", 0) for r in results),
        },
        "environment": environment,
        "cases": [
            {**r.to_dict(), "log_dir": str(run_dir / r.name / "targets")}
            for r in results
        ],
    }
    json_path = run_dir / "report.json"
    json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    md = _render_markdown(summary)
    md_path = run_dir / "report.md"
    md_path.write_text(md, encoding="utf-8")
    return json_path, md_path


def _render_markdown(summary: dict[str, Any]) -> str:
    t = summary["totals"]
    lines = [
        f"# FPGA 自动化测试报告 — {summary['run_id']}",
        "",
        f"- 生成时间：{summary['generated_at']}",
        f"- 主机：{summary['host']}",
        f"- 总结论：**{summary['overall']}**",
        f"- 用例：{t['passed']}/{t['cases']} 通过（failed={t['failed']}, error={t['error']}）",
        f"- 检查点：{t['checks_passed']}/{t['checks_total']} 通过（failed={t['checks_failed']}）",
        "",
        "## 环境信息",
        "",
        "| 项 | 值 |",
        "| :--- | :--- |",
    ]
    for k, v in summary["environment"].items():
        if isinstance(v, (dict, list)):
            v = f"`{json.dumps(v, ensure_ascii=False)}`"
        lines.append(f"| {k} | {v} |")

    lines += [
        "",
        "## 用例结果",
        "",
        "| Case | Name | Status | Attempts | Duration | Checks | Started |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | :--- |",
    ]
    for c in summary["cases"]:
        ck = c["checks"]
        lines.append(
            f"| `{c['case_id']}` | {c['name']} — {c['title']} | **{c['status'].upper()}** | "
            f"{c.get('attempts', 1)} | {c['duration_s']}s | "
            f"{ck.get('passed', 0)}/{ck.get('total', 0)} | {c['started_at']} |"
        )

    for c in summary["cases"]:
        lines += [
            "",
            f"### {c['name']} — {c['title']}",
            "",
            f"- 状态：**{c['status'].upper()}**；尝试次数：{c.get('attempts', 1)}；"
            f"耗时：{c['duration_s']}s；日志目录：`{c['log_dir']}`",
        ]
        if c.get("error"):
            lines.append(f"- 错误：`{c['error']}`")
        ck = c["checks"]
        if ck.get("checks"):
            lines += [
                "",
                "| Step | Check | Expected | Actual | Result | Detail |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
            for chk in ck["checks"]:
                mark = "PASS" if chk["passed"] else "**FAIL**"
                lines.append(
                    f"| {chk.get('step', '')} | {chk['name']} | `{chk.get('expected')}` | "
                    f"`{chk.get('actual')}` | {mark} | {chk.get('detail', '')} |"
                )
        steps = c.get("steps") or []
        lines += ["", "#### 步骤日志", "", "```text"]
        if steps:
            lines += steps
        else:
            run_log = Path(c["log_dir"]).parent.parent / "run.log"
            lines.append(f"见 {run_log} 与 {c['log_dir']} 下各串口日志")
        lines.append("```")
    return "\n".join(lines) + "\n"
