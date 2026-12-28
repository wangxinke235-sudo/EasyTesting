# SwarmTest — 固件自动化测试平台

通用的固件自动化测试框架，覆盖：固件构建 → 烧写/回读 → 环境复位 → 用例执行 →
寄存器/日志回读 → 评测评分 → Agent 失败定位 → 报告与 Web 工作台。

框架不绑定具体芯片或项目，也不在仓库中维护用例与项目知识。所有项目相关内容放在
**未跟踪的 `workspace/`** 目录（已加入 `.gitignore`）：

```
workspace/
├── project.yaml                 # active: <project>
└── projects/<name>/
    ├── config.json              # 目标机、项目级固件与运行策略、LLM 端点配置
    ├── case_meta.yaml           # 用例详情元数据（描述/步骤/成功判定依据）
    ├── environments/            # 多测试环境（DUT/端口/模拟器/可选 AI）
    ├── cases/*.py               # 用例定义（TestCase 子类）
    ├── knowledge/               # 地址映射、寄存器、测试点、模块文档
    ├── forms/                   # 用例表单
    └── evals/                   # 评测套件
```

默认在本地**固件模拟器**上离线运行；同一套用例改配置即可指向真实串口。

## 文档索引

| 文档 | 内容 |
| :--- | :--- |
| [docs/architecture.md](docs/architecture.md) | 分层架构、执行流程、运行产物、配置模型、关键设计决策 |
| [docs/case-form.md](docs/case-form.md) | 用例表单 → 验证方案 / 可执行用例（字段、`commands` 语法、示例） |
| [docs/cases-and-engine.md](docs/cases-and-engine.md) | 用例编写、注册、执行引擎选项（retries/fail-fast）、报告字段 |
| [docs/cida.md](docs/cida.md) | CIDA/TEPManager 执行机、协议与结果语义、CIDA 格式 Python 导出、超时配置 |
| [docs/simulator.md](docs/simulator.md) | 本地固件模拟器接口、地址拓扑来源、已知行为处理 |
| [docs/firmware-and-hardware.md](docs/firmware-and-hardware.md) | 构建/烧写/复位工作流、真实硬件配置 |
| [docs/evaluation.md](docs/evaluation.md) | 评测层（参考 fe2/evals）：Task/Criterion/Suite/Iteration/SQLite 持久化 |
| [docs/knowledge-agent-web.md](docs/knowledge-agent-web.md) | 本地知识库（不进 git）、Agent 执行/失败定位、Web 工作台 |
| [docs/project-workspace.md](docs/project-workspace.md) | 未跟踪的项目工作区：用例、知识库、配置、表单、套件组织 |

## 目录结构

```
swarmtest/
├── docs/                         # 文档（见上表）
├── swarmtest/
│   ├── cli.py                    # 入口：run / form / eval / knowledge / agent / sim / build / list / web / cida
│   ├── framework/                # 执行层
│   │   ├── target_machine.py     # Telnet 目标机（提示符分帧、命令分块发送、日志）
│   │   ├── engine.py             # 用例执行引擎（超时、重试、fail-fast、teardown）
│   │   ├── checks.py             # 结构化检查点（expected / actual / detail）
│   │   ├── report.py             # report.json + report.md
│   │   ├── firmware.py           # 构建 / 校验 / 烧写（sim + 硬件）/ 复位
│   │   ├── form.py               # 用例表单 → 验证方案 + 可执行用例
│   │   ├── knowledge.py          # 本地知识库加载（地址映射/寄存器/测试点/文档）
│   │   ├── project.py           # 项目工作区加载（workspace/projects/<name>）
│   │   ├── runtime_env.py        # 模拟器启动与 target 重定向（run/agent/web 共用）
│   │   └── config.py             # 平台配置
│   ├── evaluation/               # 评测层（Task / Criterion / Suite / Iteration / SQLite）
│   ├── export.py                 # 用例导出：Excel 表单 xlsx + 独立 Python 脚本
│   ├── standalone_runtime.py     # 独立导出脚本内嵌的运行时（无 swarmtest 依赖）
│   ├── agent/                    # Agent 执行、失败诊断（规则 + LLM 工具循环）、SQLite 时间线
│   ├── cida/                     # CIDA/TEPManager 执行机：sendTC/stopTEP、结果上传、complete
│   ├── web/                      # Web 工作台（stdlib HTTP + SSE + 单页 UI）
│   ├── cases/                    # 用例基类 ShellCase + 动态注册表（从 workspace 加载）
│   └── sim/                      # 本地固件模拟器（telnetlib3 server + 寄存器/内存模型）
├── tests/                        # 框架回归测试（pytest）
├── pyproject.toml                     # 项目与依赖声明
└── uv.lock                            # uv 锁定依赖
```

## 快速开始（uv 管理）

项目使用 `uv` 管理依赖与虚拟环境（`pyproject.toml` + `uv.lock`）。

```bash
cd <repo>
uv sync
uv run swarmtest list                    # 列出用例
uv run swarmtest run --sim               # 模拟器上跑全部用例
uv run swarmtest run --sim --cases CASE_A CASE_B
uv run swarmtest run --sim --tag dfs     # 按标签筛选
uv run swarmtest sim --port 2323         # 单独启动模拟器
uv run swarmtest build                   # 构建固件（配置指定 defconfig）
uv run swarmtest eval run workspace/projects/<project>/evals/smoke_suite.py --sim  # 评测套件
uv run swarmtest knowledge show       # 查看当前项目知识库
uv run swarmtest agent run --sim      # Agent 执行+定位（默认读取当前项目知识库）
uv run swarmtest agent run --sim --allow-edits  # 定位时允许临时修改用例/固件（结束还原并备份 patch）
uv run swarmtest web --port 8080         # Web 工作台
uv run swarmtest export --format xlsx                       # 导出用例表单 Excel（21 列，与上传表单同构）
uv run swarmtest export --format xlsx --cases AMU_001 DPMP_004
uv run swarmtest export --format python --out cases_standalone  # 导出 CIDA TestScript 目录（每用例 script.py + testcase_config.py，含共享 runtime/utils）
uv run pytest -q                             # 框架回归
```

也可直接进入环境：`source .venv/bin/activate` 后使用 `swarmtest` 命令。

运行产物位于 `runs/<run_id>/`：`run.log`、`report.json`、`report.md`、
`<case>/result.json`、`<case>/targets/*.log`。

评测运行产物位于 `evals/`：`evals.db`、`runs/<run_id>/report.{json,md}`。
Agent/Web 数据位于 `var/`：`agent.db`（运行、用例结果、事件时间线、补丁元数据）与
`web/runs/<run_id>/patches/`（运行中代码修改的 `.patch` 备份）。

## CIDA 执行机（TEPManager）

完整的模块分层、协议/结果语义、导出链路和超时配置见 [docs/cida.md](docs/cida.md)。

SwarmTest 可直接作为 CIDA 执行机（TEP）运行，接收 TEPManager 下发的任务并在
`workspace/` 项目用例上执行；结果写入 `var/web/agent.db`，可在 Web 工作台查看。

### 启动

```bash
# 对接 TEPManager（manager 地址也可写在项目 config.json 的 cida.manager_url）
uv run swarmtest cida serve --project <project> --host 0.0.0.0 --port 1024 \
  --manager-url http://<tepmanager-host>:<port> --advertise-host <本机可达IP>

# 本地离线验证：强制模拟器、不注册/不上传/不 complete
uv run swarmtest cida serve --sim --no-register --port 1024

# 端口被占用时查看占用进程；或改用 --port <other>
lsof -iTCP:1024 -sTCP:LISTEN -P -n
```

常用参数：`--project`、`--config`、`--environment`、`--sim`、`--host`、`--port`
（`0` 为随机空闲端口，启动摘要打印实际端口与 TEP id）、`--manager-url`、
`--advertise-host`、`--script-max-runtime`（单用例脚本最大秒数，`0` 不限时）、
`--data-dir`（默认 `var/web`）、`--no-register`。
`--no-register` 时仅提供 HTTP 路由并执行任务，不注册、不发 keepalive、不上传结果、
不 complete。`Ctrl+C` 会取消当前/排队任务、注销 TEP 并关闭服务。

### 项目配置

CIDA 配置放在未跟踪的 `workspace/projects/<project>/config.json` 的 `cida` 段
（命令行显式参数优先；不要把密钥/密码写入被跟踪文件）：

```json
{
  "cida": {
    "host": "0.0.0.0",
    "port": 1024,
    "manager_url": "http://10.0.0.10:1024",
    "advertise_host": "10.0.0.20",
    "environment": "<env-id>",
    "sim": false,
    "registration": {"productId": "<CIDA productId>"},
    "case_aliases": {"pwr_241": "PMBUS_001"},
    "script_max_runtime": 0,
    "register": true,
    "keepalive_interval_s": 60,
    "request_timeout_s": 10,
    "request_retries": 3,
    "request_retry_delay_s": 1
  }
}
```

- `environment` 为环境 id（精确匹配）；不指定时按任务 `envID` → `envName` →
  `envData` 中 `dut_id` 匹配 SwarmTest 环境，最后回退到 active 环境。
- `sim: true`（或 `--sim`）强制使用本地模拟器；否则按项目/环境内 `sim` 配置启动。
- `case_aliases`：CIDA `number`/`name` 到 SwarmTest 用例 `name`（或唯一 `title`）的显式映射。
- `script_max_runtime`：单个 CIDA 用例/脚本的最大执行秒数（对应旧 `hutafagent.yml`
  的 `script_max_runtime`）。缺省或 `0` 表示不限时；正数超时后终止该用例并标记
  `timeout`。优先级：`--script-max-runtime` > 项目 `cida.script_max_runtime` >
  `run_policy.timeout_s`（>0 时）> 不限时。非 CIDA 运行仍按原
  `run_policy.timeout_s`/用例类 `timeout` 执行。
- `advertise_host` 缺省时从 `manager_url` 推导本机 IP（manager 为本机地址则用
  `127.0.0.1`）。
- `registration.productId` 必填且按项目绑定：注册 TEP 时使用该项目自己的 CIDA
  productId；未配置且启用注册（`manager_url` + `register: true`）时启动直接报错。
  `registration` 还可覆盖 TEP 注册 profile 的 `rgId`/`type`/`version`/`workspaceId`。
- 一个执行机后台单 worker 串行执行任务，避免共享板卡/串口/端点冲突；新任务排队。

### HTTP 路由与执行语义

服务监听 `/agent/hutaf-tc/v1/*`（立即返回 `param.status=ok, result=success` 并回显
`header.requestID`）：

- `sendTC`：校验 `taskID` 与 `testcase` 列表后入队，后台执行。
- `stopTEP`：取消当前用例与所有排队任务；已开始/未开始的用例均回传 Result=4，
  随后上传并 `complete`（`result=complete`，`exceptionReason="Receive stop"`）。
- `closeTEP`：记录日志并返回成功。

用例匹配顺序：显式 alias → `number`/`realNumber`/`name` 对用例 `name`（忽略大小写）
→ CIDA `name` 对用例唯一 `title`。未匹配或标题歧义的用例不中断整任务，单例标记
blocked（Result=4，数据库 status=`error`，`diagnosis.blocked=true`）。

结果码：`0` passed、`1` failed、`2` investigate、`3` error/timeout、
`4` blocked/cancelled/unknown。每个用例完成后立即调用 `/hutaf-tc/v1/upload`
上传（`param.result=executing`、`results[].tcid/number/Result/BeginTime/EndTime/
errorReason/failureCause/DetailInfo`、`round/tepID/testcaseBlockID`）；任务结束调用
`/hutaf-tc/v1/complete`（`taskID/schedulerID/tcBlockID/groupID/result/exceptionReason`）。
任务准备失败（工程/环境/配置/模拟器启动失败）时全部用例 blocked（Result=4），
最终 `complete` 为 `result=error`、`exceptionReason="Run task error. Error message: ..."`。
上传/complete 有限重试（4xx 不重试），失败仅记事件不阻塞后续流程。

### 失败回传（初步推测结论）

不做深度定位/LLM 诊断；失败、超时、取消、blocked 用例回传简短的启发式初步结论：

- `errorReason`：状态+主要错误（≤500 字符）；通过时为空。
- `failureCause`：`初步推测：<原因>`（≤500 字符）。
- `DetailInfo`：多行结论（用例/CIDA 编号与名称/状态耗时/错误/推测/建议/检查点/
  日志尾部，≤4000 字符）。
- 数据库 `diagnosis` 同步写入 `preliminary=true`（blocked/cancelled 标记 `blocked`），
  Web 工作台可直接查看；任务原始 payload 与环境 `envData` 不落盘、不写日志，敏感
  字段在日志/证据中会脱敏。
