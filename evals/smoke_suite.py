"""Smoke evaluation suite: wraps a few registered cases as scored tasks.

Run:
  .venv/bin/python -m fpga_autotest eval run evals/smoke_suite.py --sim
"""
from __future__ import annotations

from fpga_autotest.cases.dfs import DfsPerCoreTest, DfsStateTest
from fpga_autotest.cases.ppu import AmuReadPpuTest
from fpga_autotest.evaluation import CaseTask, Suite

suite = Suite(
    name="smoke",
    tasks=[
        CaseTask(DfsPerCoreTest, iterations=1),
        CaseTask(DfsStateTest, iterations=1),
        CaseTask(AmuReadPpuTest, iterations=2),
    ],
)
