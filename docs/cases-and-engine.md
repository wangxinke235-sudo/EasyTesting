# 用例编写与执行引擎

## 用例组织

用例不在框架仓库中维护，而是放在未跟踪的项目工作区 `workspace/projects/<name>/cases/*.py`。
`cases/registry.py` 在启动时扫描该目录自动发现并注册 `TestCase` 子类（`name` 非空、且非基类）。
新增用例只需在项目 `cases/` 下加一个 `.py` 文件，无需修改框架代码。

每个用例记录结构化检查点（expected/actual/detail），报告含环境信息、结果表和逐检查点明细。

## 编写新用例

继承 `fpga_autotest.cases.base.ShellCase`（旧别名 `IpuCase` 仍可用）：

```python
from fpga_autotest.cases.base import ShellCase

class MyCase(ShellCase):
    name = "MY_CASE_001"
    title = "示例用例"
    category = "能效/原型验证/DPM"  # 可选：Web 侧边栏用例目录分级路径
    tags = ("my",)
    timeout = 60

    async def run(self) -> None:
        lines = await self.cmd("some status command")
        self.check("line count == 8", len(lines) == 8, expected=8, actual=len(lines))
```

- `self.cmd(command, timeout=..., expect_err=...)`：发送命令并返回过滤掉回显/提示符后的响应行
- `self.check(name, passed, expected=..., actual=..., detail=...)`：记录检查点
- 用例通过条件：无失败检查点、无异常逃逸、未超时
- 放进当前项目 `workspace/projects/<name>/cases/my_case.py` 即自动注册

## 执行引擎选项

`configs/*.json` 的 `case_options` 支持：

```json
{
  "case_options": {
    "retries": 1,
    "fail_fast": false,
    "CASE_A": {"retries": 2},
    "CASE_B": {"skip_run": true}
  }
}
```

| 选项 | 作用 |
| :--- | :--- |
| `retries`（全局或按用例） | 失败/错误/超时后额外重跑的尝试次数 |
| `fail_fast` | 首个非通过用例后停止 `run_cases` |
| `skip_run` | 只执行 `setup()`/`teardown()`，跳过 `run()` |

## 结果与报告

- 每个用例写 `<run_dir>/<case>/result.json`，字段：`case_id`、`name`、`title`、`status`、`duration_s`、`checks`、`error`、`started_at`、`attempts`、`steps`
- `steps` 为该用例执行期间记录的全部日志消息
- `report.json` 汇总全部用例；`report.md` 含结果表（含尝试次数）、检查点明细和步骤日志段

## 超时与 teardown

- 用例体（setup + run）超时由 `case.timeout` 控制
- teardown 独立 180s 超时，总是执行
- 用例结束后自动关闭 target 连接
