# CIDA 集成说明

SwarmTest 里与 CIDA 相关的能力分成两条链路：

1. **SwarmTest 作为 CIDA 执行机（TEP）**：接收 TEPManager 下发的 `sendTC`，在 `workspace/` 项目用例上执行，并回传用例结果和任务完成状态。
2. **CIDA 格式 Python 导出**：把 SwarmTest 用例导出成旧 CIDA/iAutos 可执行的 `TestScript` 目录，同时保留离线 standalone 运行能力。

两条链路共用 SwarmTest 的用例基类、执行语义、配置模型和结果语义。

## 总体架构

```text
┌──────────────────────────────┐
│          TEPManager          │
└───────┬──────────────▲───────┘
        │ sendTC       │ register / keepalive
        │ stopTEP      │ upload / complete
        │ closeTEP     │
┌───────▼──────────────┴───────┐
│ swarmtest/cida/server.py     │
│ HTTP /agent/hutaf-tc/v1/*    │
└───────┬──────────────────────┘
        │
┌───────▼──────────────────────┐       ┌─────────────────────┐
│ swarmtest/cida/agent.py      │──────▶│ swarmtest/cida/     │
│ CidaAgent                    │       │ client.py CidaApi   │
│ 队列 / worker / lifecycle    │       └─────────────────────┘
└───────┬──────────────────────┘
        │
┌───────▼──────────────────────┐       ┌─────────────────────┐
│ swarmtest/cida/runner.py     │──────▶│ agent/store.py      │
│ CidaTaskRunner               │       │ AgentStore(SQLite)  │
└───────┬──────────────────────┘       │  └─ var/web/agent.db│
        │                             └──────────┬──────────┘
        │                                        │
        ▼                                        ▼
┌──────────────────────┐              ┌─────────────────────┐
│ framework/engine.py  │              │ Web 工作台          │
│ TestEngine           │              │ 运行记录/用例/事件  │
└───────┬──────────────┘              └─────────────────────┘
        │
        ▼
┌──────────────────────┐
│ workspace 用例       │
│ PlatformConfig       │
│ Environment 配置     │
│ runtime_env/sim      │
└──────────────────────┘
```

导出链路：

```text
workspace 用例
   │
   ▼ swarmtest export --format python
TestScript/
  ├─ swarmtest_runtime.py   共享运行时 + 兼容层 + 基类 + 内嵌数据
  ├─ swarmtest_utils.py     共享 standalone 工具
  └─ <category...>/<CASE_ID>/
       ├─ script.py         CIDA async IAutosCase 入口
       └─ testcase_config.py
   │
   ├─ 无参数 ──▶ CIDA 模式：读取 TestConfig/lcm_config/lcm_config.py
   │                         写 TestLog/result.txt
   └─ 带 --* ──▶ standalone 模式：--config / --ipu-host / --report ...
```

## 模块清单

| 文件 | 职责 |
| :--- | :--- |
| `swarmtest/cida/agent.py` | `CidaAgent`：HTTP 服务、任务队列、单 worker 串行执行、TEP 注册/保活/注销 |
| `swarmtest/cida/server.py` | `sendTC` / `stopTEP` / `closeTEP` HTTP 监听，`MAX_BODY_BYTES = 4 MiB` |
| `swarmtest/cida/protocol.py` | CIDA 任务/用例数据模型、payload 解析、Result 码映射、结果项构造、敏感字段脱敏 |
| `swarmtest/cida/client.py` | `CidaApi`：TEPManager 注册、保活、结果上传、任务 `complete` |
| `swarmtest/cida/runner.py` | `CidaTaskRunner`：工程/环境/用例加载与匹配、模拟器、逐用例执行、结果落库与汇总 |
| `swarmtest/cida/speculate.py` | 纯规则的轻量失败初步推测，不探测硬件、不调用 LLM |
| `swarmtest/cli.py` | `swarmtest cida serve` 和 `swarmtest export --format python` 入口 |
| `swarmtest/framework/engine.py` | 通用 `TestEngine`：setup/run/teardown、超时、重试、取消、检查点与日志 |
| `swarmtest/agent/store.py` | `AgentStore`：CIDA/Agent/Web 共用的 SQLite 运行记录存储 |
| `swarmtest/export.py` | CIDA 格式 `TestScript` 树生成 |
| `swarmtest/standalone_runtime.py` | 导出脚本使用的共享运行时，包含 CIDA/standalone 两种 `startcase()` 分支 |

---

## 一、SwarmTest 作为 CIDA 执行机

### 1. 启动

对接 TEPManager：

```bash
uv run swarmtest cida serve --project <project> \
  --host 0.0.0.0 --port 1024 \
  --manager-url http://<tepmanager-host>:<port> \
  --advertise-host <本机可达IP>
```

本地离线验证（不注册、不上传、不 `complete`）：

```bash
uv run swarmtest cida serve --sim --no-register --port 1024
```

支持的参数：

| 参数 | 作用 |
| :--- | :--- |
| `--project` | 指定 SwarmTest 工程，缺省用当前 active 工程 |
| `--config` | 覆盖项目 `config.json` 路径 |
| `--environment` | 指定环境 id，优先于任务环境字段 |
| `--sim` | 强制使用本地模拟器 |
| `--host` / `--port` | 监听地址和端口；端口 `0` 为随机空闲端口 |
| `--manager-url` | TEPManager 地址 |
| `--advertise-host` | 注册到 TEPManager 的本机可达地址 |
| `--script-max-runtime` | 单用例最大运行秒数；`0` 表示不限时 |
| `--data-dir` | `AgentStore` 数据目录，默认 `var/web` |
| `--no-register` | 禁用注册、keepalive、上传和 `complete` |

启动摘要会打印实际监听端口、TEP id、工程、环境、`script_max`、模拟器模式和 manager/注册状态。
`Ctrl+C` 会设置当前和排队任务的取消标记、注销已注册的 TEP、关闭 HTTP 服务与存储。

### 2. 配置与优先级

主要配置位于未跟踪的项目 `config.json` 的 `cida` 段：

```json
{
  "cida": {
    "host": "0.0.0.0",
    "port": 1024,
    "manager_url": "http://10.0.0.10:1024",
    "advertise_host": "10.0.0.20",
    "environment": "<env-id>",
    "sim": false,
    "registration": {
      "productId": "<CIDA productId>"
    },
    "case_aliases": {
      "pwr_241": "PMBUS_001"
    },
    "script_max_runtime": 0,
    "register": true,
    "keepalive_interval_s": 60,
    "request_timeout_s": 10,
    "request_retries": 3,
    "request_retry_delay_s": 1
  }
}
```

字段说明：

| 字段 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `host` / `port` | `0.0.0.0` / `1024` | HTTP 监听地址 |
| `manager_url` | 空 | TEPManager 地址；为空时只监听，不上报 |
| `advertise_host` | 自动推导 | 缺省从 `manager_url` 推导本机 IP；manager 为本机地址时用 `127.0.0.1` |
| `register` | `true` | 是否注册和保活；同时存在 `manager_url` 时才启用 |
| `registration` | 见下 | TEP 注册 profile；`productId` 必须由项目配置提供 |
| `environment` | 空 | 优先使用的环境 id |
| `sim` / `force_sim` | `false` | 强制启用本地模拟器 |
| `case_aliases` | 空 | CIDA 编号/名称到 SwarmTest 用例 `name` 或唯一 `title` 的显式映射 |
| `script_max_runtime` | `0` | 单用例最大执行秒数；`0`/缺省表示不限时 |
| `keepalive_interval_s` | `60` | keepalive 周期 |
| `request_timeout_s` | `10` | TEPManager 请求超时 |
| `request_retries` | `3` | TEPManager 请求重试次数（最少 1 次） |
| `request_retry_delay_s` | `1` | 重试间隔 |

优先级：

- CLI 显式参数优先于项目 `config.json` 的 `cida` 段。
- `case_aliases` 合并项目配置和 `CidaAgent` 显式传入项，显式项覆盖同名键。
- `script_max_runtime` 优先级见后文“超时配置”。

TEP 注册 profile 默认值来自旧 iAutos Agent v6 协议：

```json
{
  "rgId": "TICC",
  "type": "TEP_xCloud",
  "version": "v17.07.30-debug",
  "workspaceId": "3748f8af-80b9-4c77-9f8b-cb99770b9d1b"
}
```

`productId` 没有全局默认值：只要启用 `manager_url` + `register: true`，项目 `config.json` 必须提供
`cida.registration.productId`，否则启动直接报错。`registration` 还可以覆盖其他 profile 字段。

### 3. HTTP 协议与任务模型

监听路由：

| 路由 | 行为 |
| :--- | :--- |
| `POST /agent/hutaf-tc/v1/sendTC` | 解析并校验任务，入队后立即返回 `param.status=ok, result=success` |
| `POST /agent/hutaf-tc/v1/stopTEP` | 标记当前和所有排队任务取消，立即返回成功 |
| `POST /agent/hutaf-tc/v1/closeTEP` | 只记录日志并返回成功，不主动停服务 |

通用行为：

- 请求体必须是 JSON 对象，最大 4 MiB。
- 响应带 `header.request_id`，优先回显请求里的 `requestID` / `request_id` / `requestId`。
- `sendTC` 缺少 `taskID` 或 `testcase` 列表时返回 HTTP 400；agent 正在关闭时返回 HTTP 503。
- 兼容普通 `sendTC` body 和保存下来的、被额外包裹一层的 `task.json` 结构。

`CidaTask.from_payload()` 解析的主要字段：

- 任务：`taskID`、`taskName`、`schedulerBlockID`、`testcaseBlockID`、`round`/`runRound`、`groupId`、`tepId`、`tepUrl`、`taskProjectID`、`taskProjectName`、`author`、`verName`
- 环境：`environment.envID` / `envId`、`envName`、`envType`、`envData`、`dut_id` / `testbedid`，以及 `envData` 中的 `HostIP`
- 用例列表：`testcase[]`，每项保留 `tcid`（来自 `uri` / `testCaseUri`）、`number`、`realNumber`、`name`、`id`

每个 `testcase` 的 `number` 取值顺序为 `number` → `realNumber` → `name` → `id`。

### 4. 队列、线程与生命周期

`CidaAgent` 启动后有三个后台线程：

1. **HTTP 线程**：`serve_forever`，处理 `sendTC` / `stopTEP` / `closeTEP`。
2. **worker 线程**：单 worker 从 `_pending` 队列取任务，同一时间只执行一个任务。
3. **lifecycle 线程**：只在 `manager_url` 存在且 `register` 为真时启动，负责注册、keepalive、重新注册。

队列模型：

```python
self._pending: deque[_PendingTask]  # 待执行任务
self._current: _PendingTask | None  # 当前任务
```

每个 `_PendingTask` 带一个 `threading.Event` 作为 `stop_event`。单 worker 串行执行是为了避免共享板卡、串口、telnet/SSH 端点和本地模拟器端口冲突。

lifecycle 行为：

- 启动后向 `POST /hutaf-tep/v1/teps` 注册，注册失败每 30 秒重试。
- 每隔 `keepalive_interval_s` 调用 `POST /hutaf-tep/v1/teps/actions/alivetime`。
- 连续 keepalive 失败超过 2 次后清除注册 id，走重新注册。
- shutdown 时向 `DELETE /hutaf-tep/v1/teps/{id}` 注销，404 容忍，仅尝试一次。

### 5. TEPManager 客户端：`CidaApi`

| 操作 | 请求 |
| :--- | :--- |
| 注册 | `POST /hutaf-tep/v1/teps`，body 为带 `rgId/productId/groupId/name/status/type/url/version/workspaceId` 的列表 |
| 注销 | `DELETE /hutaf-tep/v1/teps/{id}` |
| 保活 | `POST /hutaf-tep/v1/teps/actions/alivetime`，body 为 `[step_id]` |
| 上传结果 | `POST /hutaf-tc/v1/upload` |
| 完成任务 | `POST /hutaf-tc/v1/complete` |

上传结果 body：

```json
{
  "param": {
    "result": "executing",
    "results": [
      {
        "tcid": "...",
        "number": "...",
        "Result": "0",
        "BeginTime": 0,
        "EndTime": 0,
        "errorReason": "",
        "failureCause": "",
        "DetailInfo": "",
        "caseLogUri": ""
      }
    ],
    "round": 1,
    "tepID": "<tep_id>",
    "testcaseBlockID": "..."
  }
}
```

完成任务 body：

```json
{
  "taskID": "...",
  "schedulerID": "...",
  "tcBlockID": "...",
  "groupID": "<tep_id>",
  "result": "complete",
  "exceptionReason": ""
}
```

`CidaApi` 使用 `requests.Session`：

- `trust_env = False`，并显式禁用 HTTP/HTTPS 代理，避免读取宿主环境代理/netrc。
- 有界超时和有限重试；4xx 不重试。
- 常规请求的响应状态不是 `ok` 时视为失败；注销请求容忍 404 且不检查 `ok`。
- 上传/`complete` 失败只记事件，不阻塞后续任务执行。

### 6. 单任务执行流程

`CidaTaskRunner.execute()` 的核心顺序：

1. **创建运行目录和 run id**
   - `run_id = new_agent_run_id("cida")`
   - 运行目录默认为 `runs/cida/<run_id>/`

2. **加载工程、配置、环境、用例**
   - `load_project()` 加载项目
   - 配置优先级：`--config` > 项目 config > `default_config(project)`
   - `EnvironmentStore` 选择环境，顺序：
     1. `CidaAgent` / `--environment` / 项目 `cida.environment`
     2. 任务 `envID`
     3. 任务 `envName`（也匹配环境 id）
     4. 任务 `envData.dut_id`
     5. active 环境
   - `overlay_config()` 把环境配置叠加到项目配置
   - `project.load_cases()` 动态加载用例注册表
   - 读取 `case_aliases` 和 `script_max_runtime`

3. **匹配 CIDA 用例到 SwarmTest 用例**

   顺序：

   1. 显式 `case_aliases`：先精确匹配，再忽略大小写匹配；目标可以是用例 `name` 或唯一 `title`
   2. `number` / `realNumber` / `name` 对 SwarmTest 用例 `name`（忽略大小写）
   3. CIDA `name` 对 SwarmTest 用例唯一 `title`

   匹配失败或标题有歧义时，不中断整个任务：该用例标记 `unknown`（DB status 记为 `error`，Result=4，诊断 `blocked=true`）。

4. **启动模拟器**
   - 调用 `prepare_sim(config, force_sim=...)`
   - 不论用例执行成功与否，任务结束都在 `finally` 中停止模拟器

5. **建立运行记录**
   - `AgentStore.create_run()` 写入 run meta：`source="cida"`、项目、`dut_id`、环境摘要、模拟器状态、任务安全摘要、用例匹配信息、`script_max_runtime_s`
   - 写 `run_start` 事件

6. **逐用例执行**
   - 每个用例创建独立 `TestEngine(runtime.config, task_run_dir, cancel_event=stop_event)`
   - 调用 `engine.run_case(cls, timeout_s=case_timeout)`
   - `TestEngine` 负责 setup → run → teardown、超时、重试、取消、检查点、teardown 超时和 `result.json` 落盘
   - 单个用例异常被转换为 `status="error"`，不终止后续用例

7. **生成初步推测并落库/上传**
   - 用 `speculate.py` 生成 `Speculation`
   - `AgentStore.upsert_case()` 保存状态、耗时、错误、检查点、诊断、日志
   - 写 `case_start`、`case_pass`、`case_fail`、`diagnosis_result` 等事件
   - 通过 `on_result` 回调逐条调用 `CidaApi.upload_results()`；上传失败的结果保留待批量补传

8. **任务收尾**
   - 计算 `verdict`、`status`、`final_analysis`
   - 写 `run_finish` 事件
   - 批量上传仍未上传的用例结果（如果有）
   - 调用 `CidaApi.complete_task()`；未配置/禁用 manager 时写 `cida_skip` 事件并跳过上传与 complete

### 7. 结果语义

#### CIDA Result 码

| SwarmTest 状态 | CIDA Result | 说明 |
| :--- | :--- | :--- |
| `passed` / `pass` | `"0"` | 用例通过 |
| `failed` / `fail` | `"1"` | 用例失败 |
| `investigate` | `"2"` | 待调查 |
| `error` / `timeout` | `"3"` | 执行异常或超时 |
| `blocked` / `cancelled` / `skipped` / `unknown` | `"4"` | 未执行、被取消或未找到 |

数据库层保留 CIDA 侧状态：

- 正常执行状态直接写入 `cases.status`：`passed` / `failed` / `error` / `timeout` / `cancelled`
- 未匹配/准备失败导致的 `blocked`、`unknown` 在 DB 中归为 `error`
- 上传结果项文本字段会裁剪：`errorReason` ≤ 500、`failureCause` ≤ 500、`DetailInfo` ≤ 4000

#### 任务状态与完成语义

| 场景 | 未执行用例 | `run.status` | `verdict` | `complete` result | `exceptionReason` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 全部通过 | - | `completed` | `pass` | `complete` | 空 |
| 部分通过 | - | `completed` | `partial` | `complete` | 空 |
| 全部失败/超时 | - | `completed` | `fail` | `complete` | 空 |
| `stopTEP` 取消 | 当前及后续标 `cancelled`，Result=4 | `cancelled` | `partial` 或 `fail` | `complete` | `"Receive stop"` |
| 工程/配置/环境/模拟器准备失败 | 全部标 `blocked`，Result=4 | `failed` | `fail` | `error` | `"Run task error. Error message: ..."` |
| 执行中途未处理异常 | 剩余用例标 `blocked`，Result=4 | `failed` | 按已执行结果计算 | `error` | `"Run task error. Error message: ..."` |
| runner 外层异常，无 outcome | - | 无 run 记录 | - | `error` | 异常摘要 |
| 未配置 manager / `--no-register` | 正常执行落库 | 正常 | 正常 | 不上报 | 写 `cida_skip` 事件 |

说明：

- 只要没有 `setup_error`，即使用例失败/超时，任务 `complete` 仍为 `complete`；单个用例结果通过 Result 码体现。
- `stopTEP` 只是设置取消标记并立即返回 HTTP 成功；worker 发现标记后把当前和排队用例按 `cancelled` 处理，并上报 `Receive stop`。
- `closeTEP` 不改变任务状态。

#### 初步推测：`speculate.py`

这是面向 CIDA 回传的轻量诊断层：

- 输入：用例状态、错误文本、检查点、日志尾部
- 不探测硬件、不运行额外命令、不调用 LLM
- 输出 `Speculation`：`error_reason`、`failure_cause`、`detail_info`、`root_cause`、`evidence`、`suggestion`、`confidence`、`blocked`
- 写入 CIDA 的 `errorReason` / `failureCause` / `DetailInfo`
- 同时写入 DB 的 `diagnosis` JSON，标记 `preliminary=true`、`llm_used=false`

通过用例的推测为空，不上报错误原因。

### 8. 存储、Web 与安全

- `CidaTaskRunner` 把结果写入 `AgentStore`，默认库文件为 `var/web/agent.db`。
- Web 工作台读取同一个 `AgentStore` 的 runs / cases / events，因此 CIDA 后台任务与 Web/Agent 运行共享同一套运行历史和日志展示。
- CIDA 运行在 run meta 中标记 `source: "cida"`。
- 原始任务 payload 和环境 `envData` 不落盘、不写日志；run meta 只保存安全摘要。
- `protocol.py::redact_payload()` 会递归脱敏密码、token、private key、authorization、topoKey 等敏感字段，并处理字符串中内嵌的 JSON。
- 导出/运行日志中的敏感信息同样不在跟踪文件里配置；`workspace/` 项目配置本身不进 git。

---

## 二、CIDA 格式 Python 导出

### 1. 导出入口

```bash
swarmtest export --format python --out exports/cases_standalone
swarmtest export --format python --cases AMU_001 DPMP_004
```

`--format` 接受 `py` / `python`，`--cases` 不传时导出当前项目全部用例，`--out` 默认 `exports/cases_standalone`。

Web 工作台也提供导出下载：

```text
GET /api/export/python?cases=A,B
```

返回上述 `TestScript/` 目录树的 zip。

### 2. 产物结构

```text
<out>/
  TestScript/
    swarmtest_runtime.py          # 共享运行时（兼容层/基类/内嵌数据/CIDA 桥接）
    swarmtest_utils.py            # 共享 standalone 工具（配置/批量执行/报告）
    能效/原型验证/AMU/AMU_001/     # 由用例 category 生成的目录
      script.py                   # CIDA async IAutosCase 风格入口
      testcase_config.py          # 用例元数据
    ...
```

`swarmtest_runtime.py` 与具体用例无关，主要包含：

- `standalone_runtime.py` 的运行时代码
- `cases/iautos_compat.py` 兼容层
- `cases/base.py` 基类
- 用例引用的注册信息等数据文件（zlib + base64 内嵌，运行时解包到临时目录）
- 大小不超过 8 MiB 的、被用例 `get_file()` 引用的 FTP 文件（运行时由本地 FTP shim 提供）
- 通过 `sys.modules` 注入最小 `swarmtest.*` 兼容模块，使导出包不依赖已安装的 `swarmtest` 包

导出脚本运行依赖：

- Python 3.10+
- telnet 目标：`telnetlib3`
- SSH 目标：`asyncssh`

### 3. 单用例脚本

`script.py` 保持 CIDA/iAutos 风格：

```python
from testcase_config import *

class IAutosCase(IautosTestCaseFrame):
    async def precondition_async(self):
        ...

    async def procedure_async(self):
        ...

    async def postcondition_async(self):
        ...

    def failure(self):
        print_stepname("4 失败")


if __name__ == '__main__':
    IAutosCase(testname=testcase_number[0]).startcase()
```

导出时会把原 SwarmTest 用例的 `precondition` / `procedure` / `postcondition` 方法体展开到三个
`*_async` 方法中，保留嵌套函数、类属性和辅助方法；用例代码直接运行在 `IAutosCase` 内，而不是
通过代理回调执行。

`testcase_config.py` 保存用例元数据：

```python
testcase_feature = ...
testcase_name = ...
testcase_topology = ...
testcase_number = ["AMU_001"]
testcase_parameter = [{"sub_testcase": "AMU_001"}]
```

### 4. `swarmtest_utils.py`

共享 standalone 工具，提供：

- `quick_config(ipu_host, ipu_port=2323, prompt=...)`：快速创建一个 telnet `ipu` 目标配置
- `load_config(path)`：加载 `config.json`
- `resolve_config(args)`：`--config` > `$SWARMTEST_CONFIG` > `--ipu-host` 快捷方式
- `parse_args(argv)`：解析 standalone 选项
- `run_cases(cases, names, config, ...)`：逐用例顺序执行，打印汇总，可选写 JSON 报告

支持的 standalone 选项：

- `--list`
- `--config`
- `--ipu-host` / `--ipu-port` / `--ipu-prompt`
- `--read-timeout`
- `--timeout`
- `--log-dir`（默认 `export_runs`）
- `--report`

`run_cases` 返回退出码：全部通过为 0，否则为 1。

### 5. `startcase()` 双模式

#### CIDA 模式（无 `--` 参数）

典型调用：

```bash
python "./TestScript/能效/原型验证/AMU/AMU_001/script.py" <project_root>
```

定位 CIDA 工程：

1. 从参数中取工程目录候选
2. 从脚本路径向上找名为 `TestScript` 的父目录，取 `TestScript` 的上级
3. 再扫描脚本的各级父目录
4. 取第一个包含 `TestConfig/lcm_config/lcm_config.py` 的目录

读取 `lcm_config.py`：

- 通过 AST 只读取顶层的简单字面量赋值，不执行项目代码
- `env_info`：构建目标机 `TargetConfig`（每个目标需要 `host` + `port`）
- `ftp_info`：覆盖 FTP `host` / `user` / `passwd`
- `env_dut_id`：写入 `PlatformConfig.dut_id`，缺省为 `"CIDA"`
- `ap_eth_info`：存在完整 `ip/netmask/gateway` 时写入 `case_options`
- `script_max_runtime`：单用例最大运行秒数

运行行为：

- 执行目录：`<project_root>/TestLog/runs/<testcase_number>_<YYYYMMDD-HHMMSS>/`
- 单用例执行：setup → precondition → procedure → postcondition → teardown
- 结果写回：
  - `<project_root>/TestLog/result.txt`
  - 当前工作目录 `result.txt`
  - 若工程布局为 `<...>/project/<name>`，额外写 `<...>/workspace/<name>/result.txt`
- 每行格式：

```text
<testcase_number> <pass|fail> <begin> <end>
```

时间格式为 `YYYY-MM-DD-HH:MM:SS`。CIDA 模式主要依靠 `result.txt` 向旧 iAutos 执行器回传结果。

#### standalone 模式（带 `--*` 参数）

只要命令行出现 standalone 选项或以 `--` 开头，就走 standalone 批量执行：

```bash
python script.py --config project_config.json --report report.json
python script.py --ipu-host 10.0.0.1 --ipu-port 2323
python script.py --list
```

行为：

- 从 `swarmtest_utils` 解析参数、解析配置
- 逐用例执行，输出 `PASS/FAIL`、耗时、检查点统计
- 默认日志目录 `export_runs/<timestamp>/`
- `--report` 写 JSON 报告
- 退出码非零表示存在失败
- 导出脚本始终不启用平台模拟器，直接连接配置的真实 telnet/SSH 目标；`PlatformConfig.load()` 也会强制 `sim={}`

### 6. 导出脚本的超时

| 模式 | 控制项 | 语义 |
| :--- | :--- | :--- |
| CIDA 模式 | `lcm_config.py` 的 `script_max_runtime` | 缺省/`0`/负数：不限时；正数：单用例执行上限 |
| standalone 模式 | `--timeout` | `0`（默认）：沿用用例类 `timeout`（无则 600s）；正数：覆盖单用例超时 |

CIDA 模式下 `asyncio.wait_for(body(), timeout=None)` 表示不设超时；正数时超时后状态为
`timeout`，最终结果写 `fail`。

---

## 三、`script_max_runtime` 与旧 iAutos 的关系

同一概念在四层分别存在，各自作用于不同进程：

| 层 | 配置位置 | 默认 | 作用 |
| :--- | :--- | :--- | :--- |
| SwarmTest CIDA 执行机 | 项目 `config.json` 的 `cida.script_max_runtime` 或 `--script-max-runtime` | `0` = 不限时 | 每个 CIDA 任务内 `TestEngine.run_case()` 的单用例超时 |
| SwarmTest 导出 CIDA 脚本 | `TestConfig/lcm_config/lcm_config.py` 的 `script_max_runtime` | 缺省/`0` = 不限时 | 导出 `script.py` 在 CIDA 模式下单用例超时 |
| SwarmTest 导出 standalone | 命令行 `--timeout` | `0` = 用例类 `timeout`（通常 600s） | 离线 standalone 批量执行单用例超时 |
| 旧 iAutos 执行机 | `hutafagent.yml` 的 `Agent.script_max_runtime` | 旧代码 `or 3600` | 旧执行器启动每个脚本子进程的最大秒数 |

SwarmTest CIDA 执行机的超时优先级：

```text
--script-max-runtime
  > 项目 config.json 的 cida.script_max_runtime
  > run_policy.timeout_s（>0 时）
  > 不限时
```

非 CIDA 运行保持原逻辑：`run_policy.timeout_s` > 用例类 `timeout`。

旧 iAutos 的 `script_max_runtime` 与 SwarmTest 配置不共享进程：

- 旧 iAutos Agent 的 `iAutosAgent/config.py` 使用 `script_max_runtime or 3600`，因此写 `0` 会回退成 3600 秒。
- 要通过旧 iAutos 配置表达“近似不限时”，必须写一个足够大的正数；当前外部 `hutafagent.yml` 配置为 `315360000`。
- 若同时使用 SwarmTest CIDA 执行机和旧 iAutos 执行机，两边的执行器配置应分别确认；它们不互相覆盖。

---

## 四、关键设计约束与边界

1. **单 worker 串行**：同一个执行机同时只跑一个 CIDA 任务，避免共享板卡、串口、端点或模拟器端口冲突；新任务排队，`stopTEP` 取消当前及排队任务。
2. **失败隔离**：单个用例失败/超时/未匹配不中断整个任务；只有工程/环境/模拟器加载或执行器未处理异常才会使整任务变成 `error`。
3. **离线可用**：没有 `manager_url` 或加 `--no-register` 时，仍能完整执行并写 `AgentStore`，只是跳过 TEP 注册、keepalive、结果上传和 `complete`。
4. **不依赖深度诊断**：CIDA 回传只附带规则式初步推测；深度硬件探测和 LLM 诊断仍属于 Agent/Web 工作台链路的职责。
5. **结果持久化可追溯**：每个 CIDA 任务生成 `runs/cida/<run_id>/` 运行目录；`TestEngine` 在每个用例目录写 `result.json`/运行日志；任务级状态和事件写 `AgentStore`。
6. **导出包自包含**：运行时/兼容层/基类/小型数据和 FTP 文件都打包进 `TestScript/swarmtest_runtime.py`，不依赖安装 SwarmTest 包；导出脚本连接真实目标，不启动平台模拟器。
7. **协议请求安全**：请求体限制 4 MiB；TEPManager 客户端不读取宿主代理配置，带超时/重试上限；敏感凭据脱敏后再记录。

## 五、相关测试与文档

- `tests/test_cida_agent.py`
  - `sendTC`/`stopTEP` 协议解析
  - 注册、keepalive、productId 校验
  - 用例匹配、逐用例上传、批量补传、`complete`
  - 准备失败、停止、无 manager、脱敏
  - `script_max_runtime` 执行机行为
- `tests/test_export_standalone.py`
  - standalone 导出与运行
  - CIDA 模式导出脚本、`lcm_config.py` 读取
  - `script_max_runtime` 超时行为
- `README.md`：启动参数、`config.json` 示例、HTTP 路由、结果码与失败回传摘要
- `docs/cases-and-engine.md`：导出命令、产物结构、导出运行语义
