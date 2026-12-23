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
│   ├── cli.py                    # 入口：run / form / eval / knowledge / agent / sim / build / list / web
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
uv run swarmtest web --port 8080         # Web 工作台
uv run swarmtest export --format xlsx                       # 导出用例表单 Excel（21 列，与上传表单同构）
uv run swarmtest export --format xlsx --cases AMU_001 DPMP_004
uv run swarmtest export --format python --out cases_standalone  # 导出按用例拆分的独立 Python 脚本目录（含共享 runtime/utils）
uv run pytest -q                             # 框架回归
```

也可直接进入环境：`source .venv/bin/activate` 后使用 `swarmtest` 命令。

运行产物位于 `runs/<run_id>/`：`run.log`、`report.json`、`report.md`、
`<case>/result.json`、`<case>/targets/*.log`。

评测运行产物位于 `evals/`：`evals.db`、`runs/<run_id>/report.{json,md}`。
Agent/Web 数据位于 `var/`：`agent.db`（运行、用例结果、事件时间线）。
