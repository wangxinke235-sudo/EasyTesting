# 评测层（参考 fe2/evals 设计）

`fpga_autotest/evaluation/` 按 `fe2/evals` 的模型实现**加权评分 + 多次迭代 + SQLite 持久化 + 套件入口**，
与原有 `framework/` 执行层并存：`framework` 管“怎么跑用例”，`evaluation` 管“怎么给用例打分/聚合/留档”。

## 概念对照（fe2 → 本平台）

| fe2/evals | 本平台 | 说明 |
| :--- | :--- | :--- |
| `BaseTask` + `@criterion(name, weight)` | `evaluation.core.BaseTask` / `CaseTask` | 一个任务 + 一组加权评分项 |
| `SessionArtifacts` | `TaskArtifacts` | 迭代产物：状态、`CaseResult`、检查点通过数、耗时 |
| `CriterionResult` | 同名 | 单项 0..1 分、是否通过、详情、失败标签 |
| `IterationSummary` / `TaskResult` | 同名 | 单次迭代 / 任务聚合结果 |
| `Suite` + `load_suite` | 同名 | `.py` 文件导出 `suite = Suite(...)` |
| `evals/reporting.py::summarize_results` | 同名 + `write_eval_report` | 聚合 `SummaryReport` 并输出 `report.json/md` |
| `EvalStore`（SQLite，WAL） | 同名 | `eval_runs` / `eval_cases` / `eval_iterations` 三表 |
| `evals/cli.py`（list/run/summarize） | `eval list|run|summarize` 子命令 | 入口 `uv run fpga-autotest eval ...` |

## 内置评分项（每个任务自动获得，合计权重 0.30）

| Criterion | 权重 | 判定 |
| :--- | ---: | :--- |
| `run_completed` | 0.10 | 用例状态为 ok（`passed`） |
| `checks_passed` | 0.10 | 有检查点且全部通过 |
| `no_unexpected_error` | 0.10 | 非 `error`/`timeout` |

自定义评分项：继承 `CaseTask`，用 `@criterion("name", weight)` 装饰接收 `TaskArtifacts` 的方法。
总分为 `Σ(weight × score) / Σ(weight)`。

## 运行套件

```bash
# 列出套件内任务
uv run fpga-autotest eval list --suite workspace/projects/<project>/evals/smoke_suite.py
# 在模拟器上运行（默认写入 evals/ 目录）
uv run fpga-autotest eval run workspace/projects/<project>/evals/smoke_suite.py --sim
# 覆盖迭代次数、指定输出目录、允许失败
uv run fpga-autotest eval run workspace/projects/<project>/evals/smoke_suite.py --sim --iterations 3 --dir /tmp/evals
# 回看历史运行
uv run fpga-autotest eval summarize --dir /tmp/evals [RUN_ID] [--report]
```

## 编写套件

```python
# workspace/projects/<project>/evals/my_suite.py
from fpga_autotest.framework.project import load_project
from fpga_autotest.evaluation import CaseTask, Suite

_reg = load_project().load_cases()
suite = Suite(
    name="my_suite",
    tasks=[CaseTask(_reg.by_name["MY_CASE_001"], iterations=3)],
)
```

自定义评分任务：

```python
from fpga_autotest.evaluation import CaseTask, CriterionResult, TaskArtifacts, criterion

class MyScoreTask(CaseTask):
    @criterion("readback_ok", 0.70)
    def _readback_ok(self, artifacts: TaskArtifacts) -> CriterionResult:
        ok = artifacts.check_failed == 0 and artifacts.check_total > 0
        return CriterionResult("readback_ok", 1.0 if ok else 0.0, ok,
                               details=f"checks={artifacts.check_passed}/{artifacts.check_total}")
```

## 持久化结构

`<eval_dir>/evals.db`（WAL）：

- `eval_runs(run_id PK, suite_name, suite_path, status, started_at, finished_at, error)`
- `eval_cases(run_id, case_index, task_name, status, weighted_score, payload, ...)`
- `eval_iterations(run_id, case_index, iteration, status, score, payload, ...)`

`payload` 保存完整 `TaskResult` / `IterationSummary` JSON，可离线重建报告。
每次 `eval run` 结束写出 `<eval_dir>/runs/<run_id>/report.json` 与 `report.md`
（含评分项汇总表、任务结果表、逐评分项明细、多迭代明细）。
`eval summarize` 可从数据库回看历史运行并重生成报告。

## 与 fe2 的差异

- 评测层只做确定性评分（检查点驱动）；LLM 诊断属于 `agent/` 层，二者独立。
- 不依赖 pydantic/aiosqlite/rich：保持当前 venv 依赖最小，SQLite 用标准库 `sqlite3`。
- 迭代而非 retries 的语义：`iterations=N` 全部执行并取均值；`case_options.retries` 仍是引擎级重试。
