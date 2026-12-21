# 架构说明

## 分层

```
CLI (cli.py): run / form / eval / knowledge / agent / sim / build / list / web
  ├── framework/          执行层
  │   ├── form.py         用例表单 → 验证方案 / 可执行用例
  │   ├── engine.py       执行引擎：调度、超时、重试、fail-fast、teardown、结果落盘
  │   │     ├── case.py      TestCase / TestContext / StepLogger / CaseResult
  │   │     ├── checks.py    结构化检查点 CheckRecorder（expected / actual / detail）
  │   │     └── target_machine.py  Telnet 目标机（提示符分帧、分块发送、串口日志）
  │   ├── firmware.py     构建 / 校验 / 烧写（sim + FPGA）/ 复位
  │   ├── report.py       report.json + report.md
  │   ├── knowledge.py    本地知识库（地址映射 / 寄存器 / 测试点 / 文档）
  │   ├── project.py      未跟踪项目工作区的加载、默认配置与初始化
  │   ├── runtime_env.py  模拟器启动与 target 重定向（run/agent/web 共用）
  │   └── config.py       PlatformConfig / TargetConfig / FirmwareConfig
  ├── cases/              用例基类 ShellCase + 动态注册表（从 workspace 加载）
  ├── evaluation/         评测层：Task / Criterion / Suite / Iteration / SQLite
  ├── agent/              Agent 执行 + 失败诊断（规则/探针 + LLM 工具循环）+ SQLite 时间线
  ├── web/                Web 工作台（stdlib HTTP + SSE + 单页 UI）
  └── sim/                本地固件模拟器（telnetlib3 server + 寄存器/内存模型）
```

## 执行流程

1. `cli.py` 解析当前项目（`workspace/project.yaml` 的 `active`），读取项目 `config.json`、动态加载 `cases/*.py`，再筛选用例（`--cases` / `--tag` / `--form`）。
2. 若启用模拟器（`--sim` 或 `sim.autostart`）：`runtime_env.prepare_sim` 启动 `SimServer`，
   并把所有 target 连接重定向到模拟器端口。
3. `TestEngine.run_cases` 逐个执行用例；每个用例：
   - 建 `TestContext`（配置、日志、检查点、target 连接缓存）
   - `setup()` → `run()`（超时 `case.timeout`）→ `teardown()`（独立 180s 超时）
   - 失败时按 `case_options.retries` 重试
   - 结束关闭 target 连接，写 `<run_dir>/<case>/result.json`
4. `write_reports` 生成 `report.json`（机器可读）和 `report.md`（含结果表、检查点明细、步骤日志）。
5. 退出码：全部通过 0，否则 1。

其他入口复用同一执行层：

- `eval run`：套件内任务按 `iterations` 多次执行并按 `@criterion` 加权评分，结果写 `evals.db` + 报告。
- `agent run`：逐用例执行并把执行/诊断过程写成事件时间线；失败用例触发诊断（规则+探针，
  配置 `llm` 时走 LLM 工具循环），运行结束输出最终分析。
- `web`：后台线程调用 `AgentRunner`，浏览器通过 REST + SSE 实时查看进度、问题与定位思路。

## 运行产物

```
runs/<run_id>/                 # run 命令
├── run.log                    # 全局步骤日志（JSONL）
├── report.json                # 汇总报告
├── report.md                  # 可读报告
└── <case>/
    ├── result.json            # 单用例结果（attempts、steps、checks）
    └── targets/
        └── <target>_<time>.log  # 串口原始日志

evals/                         # eval run
├── evals.db                   # eval_runs / eval_cases / eval_iterations
├── workspaces/<run_id>/...    # 用例执行日志
└── runs/<run_id>/report.{json,md}

var/agent/agent.db             # agent run（runs / cases / events 三表；cases 含逐用例 logs）
var/web/agent.db               # web 工作台使用的同一结构

workspace/                     # 未跟踪的项目工作区（gitignored）
├── project.yaml               # active: <project>
└── projects/<name>/
    ├── config.json            # 目标机、固件、LLM 配置
    ├── cases/*.py             # 用例类（TestCase 子类）
    ├── knowledge/             # 项目知识库
    ├── forms/                 # 用例表单
    └── evals/                 # 评测套件
```

## 配置模型

`configs/*.json` 顶层字段：

| 字段 | 说明 |
| :--- | :--- |
| `dut_id` | 被测设备标识，写入报告环境信息 |
| `reset_url` | 环境复位 HTTP 钩子（可选） |
| `sim` | `{autostart, port}` 模拟器设置 |
| `ftp` | `{host, user, passwd, port}` 真实硬件镜像上传 |
| `targets` | `<name>: TargetConfig`，含 `conn`、`idle_resp`、串口分块/超时参数 |
| `firmware` | `FirmwareConfig`：仓库目录、defconfig、镜像名、烧写/回读命令 |
| `case_options` | 引擎选项：`retries`、`fail_fast`、`skip_run`（全局或按用例名） |
| `llm` | Agent 诊断用 OpenAI 兼容端点：`base_url/model/api_key/temperature/timeout/enabled` |

## 关键设计决策

- **提示符分帧**：`TargetMachine._log_until_idle` 按提示符定界而非按 chunk 行，避免 CRLF 跨块丢行和重复提示符。
- **模拟器默认目标**：同一套用例在 `sim` 下离线回归，真实串口只改配置。
- **项目知识外置**：芯片架构/地址/寄存器/测试点/文档放本地知识库，不进入代码仓库。
- **固件构建串行**：共享输出目录，禁止并行构建。
- **检查点显式化**：所有断言通过 `CheckRecorder.record` 记录 expected/actual，报告可审计。
