# 架构说明

## 分层

```
CLI (cli.py)
  ├── form.py            用例表单 → 验证方案 / 可执行用例
  ├── engine.py          执行引擎：调度、超时、重试、fail-fast、teardown、结果落盘
  │     ├── case.py      TestCase / TestContext / StepLogger / CaseResult
  │     ├── checks.py    结构化检查点 CheckRecorder（expected / actual / detail）
  │     └── target_machine.py  Telnet 目标机（提示符分帧、分块发送、串口日志）
  ├── firmware.py        构建 / 校验 / 烧写（sim + FPGA）/ 复位
  ├── report.py          report.json + report.md
  ├── config.py          PlatformConfig / TargetConfig / FirmwareConfig
  ├── cases/             具体用例（DFS/TEMP/AMU/PPU/DIDT/ALERT/DPM/PMC/...）
  └── sim/               本地固件模拟器（telnetlib3 server + 寄存器/内存模型）
```

## 执行流程

1. `cli.py` 读取配置（默认 `configs/local.json`），筛选用例（`--cases` / `--tag` / `--form`）。
2. 若启用模拟器（`--sim` 或 `sim.autostart`）：启动 `SimServer`，并把所有 target 连接重定向到模拟器端口。
3. `TestEngine.run_cases` 逐个执行用例；每个用例：
   - 建 `TestContext`（配置、日志、检查点、target 连接缓存）
   - `setup()` → `run()`（超时 `case.timeout`）→ `teardown()`（独立 180s 超时）
   - 失败时按 `case_options.retries` 重试
   - 结束关闭 target 连接，写 `<run_dir>/<case>/result.json`
4. `write_reports` 生成 `report.json`（机器可读）和 `report.md`（含结果表、检查点明细、步骤日志）。
5. 退出码：全部通过 0，否则 1。

## 运行产物

```
runs/<run_id>/
├── run.log                    # 全局步骤日志（JSONL）
├── report.json                # 汇总报告
├── report.md                  # 可读报告
└── <case>/
    ├── result.json            # 单用例结果（attempts、steps、checks）
    └── targets/
        └── <target>_<time>.log  # 串口原始日志
```

## 配置模型

`configs/*.json` 顶层字段：

| 字段 | 说明 |
| :--- | :--- |
| `dut_id` | 被测设备标识，写入报告环境信息 |
| `reset_url` | 环境复位 HTTP 钩子（可选） |
| `sim` | `{autostart, port}` 模拟器设置 |
| `ftp` | `{host, user, passwd, port}` 真实 FPGA 镜像上传 |
| `targets` | `<name>: TargetConfig`，含 `conn`、`idle_resp`、串口分块/超时参数 |
| `firmware` | `FirmwareConfig`，构建与烧写参数 |
| `case_options` | 引擎选项：`retries`、`fail_fast`、`skip_run`（全局或按用例名） |

## 关键设计决策

- **提示符分帧**：`TargetMachine._log_until_idle` 按提示符定界而非按 chunk 行，避免 CRLF 跨块丢行和重复提示符。
- **模拟器默认目标**：同一套用例在 `sim` 下离线回归，真实串口只改配置。
- **固件构建串行**：共享 `out/`，禁止并行构建。
- **检查点显式化**：所有断言通过 `CheckRecorder.record` 记录 expected/actual，报告可审计。
