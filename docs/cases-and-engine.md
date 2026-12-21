# 用例编写与执行引擎

## 内置用例（27 个）

| 模块 | 用例 |
| :--- | :--- |
| DFS/DVFS | `DVFS_DFS_001` 单核调频回读、`DVFS_DFS_002` 状态查询、`DVFS_DFS_003` 全核扫频、`DVFS_CPPC_001` CPPC 读写、`DVFS_CRG_001` CRG 分频 |
| 温度 | `TEMP_READ_001` tempall/dumpall、`TEMP_INJ_001` 固定值注入、`TEMP_INJ_002` 单通道、`TEMP_INJ_003` 随机范围、`TEMP_HIST_001` max_history、`TEMP_TSEN_EN_001` 通道三段使能 |
| AMU/PPU | `AMU_READ_001`、`PPU_DFX_001`、`PPU_PWRMODE_001`、`DIDT_CFG_001` |
| 告警 | `ALERT_CFG_001` 阈值/分频寄存器回读、`ALERT_INJ_001` 注入位回读 |
| 寄存器 | `REG_RW_001` md/mfill 往返 |
| 热/DPM/其他 | `THERMAL_READ_001`、`DPM_INIT_001`、`DPM_SCALE_001`、`UFS_FREQ_001`、`UFS_INVALID_001`、`PMC_STAT_001`、`PMC_SCAN_001`、`COCO_PRESS_001`、`X2STREAM_001` |

每个用例记录结构化检查点（expected/actual/detail），报告含环境信息、结果表和逐检查点明细。

## 编写新用例

继承 `fpga_autotest.cases.base.IpuCase`：

```python
from .base import IpuCase

class MyCase(IpuCase):
    name = "MY_CASE_001"
    title = "示例用例"
    tags = ("my",)
    timeout = 60

    async def run(self) -> None:
        lines = await self.cmd("temp dumpall core")
        self.check("line count == 192", len(lines) == 192, expected=192, actual=len(lines))
```

- `self.cmd(command, timeout=..., expect_err=...)`：发送命令并返回过滤掉回显/提示符后的响应行
- `self.check(name, passed, expected=..., actual=..., detail=...)`：记录检查点
- 用例通过条件：无失败检查点、无异常逃逸、未超时
- 在 `cli.py` 的 `ALL_CASES` 中注册

## 执行引擎选项

`configs/*.json` 的 `case_options` 支持：

```json
{
  "case_options": {
    "retries": 1,
    "fail_fast": false,
    "TEMP_INJ_001": {"retries": 2},
    "X2STREAM_001": {"skip_run": true}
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
