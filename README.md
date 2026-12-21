# FPGA 低功耗固件自动化测试平台 (1650L_1920)

面向 1650L_1920 低功耗 IPU 固件（`LowPower/Kunpeng/1650_V200`，分支 `1650L_1920/main`）的自动化测试平台：
固件构建 → 烧写/回读 → 环境复位 → 用例执行 → 寄存器/日志回读 → 评测评分 → 报告与留痕。

默认在**本地固件模拟器**上运行（无需 FPGA 硬件）；同一套用例可通过配置指向真实 Telnet 串口。

## 文档索引

| 文档 | 内容 |
| :--- | :--- |
| [docs/architecture.md](docs/architecture.md) | 分层架构、执行流程、运行产物、配置模型、关键设计决策 |
| [docs/case-form.md](docs/case-form.md) | 用例表单 → 验证方案 / 可执行用例（字段、`commands` 语法、示例） |
| [docs/cases-and-engine.md](docs/cases-and-engine.md) | 内置 27 用例清单、用例编写、执行引擎选项（retries/fail-fast）、报告字段 |
| [docs/simulator.md](docs/simulator.md) | 本地固件模拟器支持的 shell 子集、地址拓扑、已知固件行为 |
| [docs/firmware-and-hardware.md](docs/firmware-and-hardware.md) | 构建/烧写/复位工作流、1650L 固件修改记录、真实 FPGA 配置 |
| [docs/evaluation.md](docs/evaluation.md) | 评测层（参考 fe2/evals）：Task/Criterion/Suite/Iteration/SQLite 持久化 |
| [docs/knowledge-agent-web.md](docs/knowledge-agent-web.md) | 本地知识库（不进 git）、Agent 执行/失败定位、Web 工作台 |

## 目录结构

```
fpga_autotest/
├── configs/local.json            # 本地模拟器配置（默认）
├── examples/case_form_sample.md  # 用例表单示例
├── evals/smoke_suite.py          # 评测套件示例
├── docs/                         # 文档（见上表）
├── fpga_autotest/
│   ├── cli.py                    # 入口：run / form / eval / sim / build / list
│   ├── framework/                # 执行层
│   │   ├── target_machine.py     # Telnet 目标机（提示符分帧、命令分块发送、日志）
│   │   ├── engine.py             # 用例执行引擎（超时、重试、fail-fast、teardown）
│   │   ├── checks.py             # 结构化检查点（expected / actual / detail）
│   │   ├── report.py             # report.json + report.md
│   │   ├── firmware.py           # 构建 / 校验 / 烧写（sim + FPGA）/ 复位
│   │   ├── form.py               # 用例表单 → 验证方案 + 可执行用例
│   │   ├── knowledge.py          # 本地知识库（地址映射/寄存器/测试点/文档，gitignored）
│   │   └── config.py             # 平台配置
│   ├── evaluation/               # 评测层（Task / Criterion / Suite / Iteration / SQLite）
│   ├── agent/                    # Agent 执行、失败诊断（规则 + LLM 工具循环）、SQLite 时间线
│   ├── web/                      # Web 工作台（stdlib HTTP + SSE + 单页 UI）
│   ├── cases/                    # 1650L 用例（DFS/TEMP/AMU/PPU/DIDT/ALERT/DPM/PMC/...）
│   └── sim/                      # 本地固件模拟器（telnetlib3 server + 寄存器/内存模型）
├── tests/                        # 框架回归测试（pytest）
└── pyproject.toml
```

## 快速开始

```bash
cd fpga_autotest
uv venv .venv && uv pip install --python .venv/bin/python -e . pytest pytest-asyncio
.venv/bin/python -m fpga_autotest list                    # 列出用例
.venv/bin/python -m fpga_autotest run --sim               # 模拟器上跑全部用例
.venv/bin/python -m fpga_autotest run --sim --cases DVFS_DFS_001 TEMP_INJ_001
.venv/bin/python -m fpga_autotest run --sim --tag dfs     # 按标签筛选
.venv/bin/python -m fpga_autotest sim --port 2323         # 单独启动模拟器
.venv/bin/python -m fpga_autotest build                   # 构建 1650L_1920 固件
.venv/bin/python -m fpga_autotest eval run evals/smoke_suite.py --sim  # 评测套件
.venv/bin/python -m fpga_autotest knowledge init knowledge/1650L_1920  # 初始化本地知识库
.venv/bin/python -m fpga_autotest agent run --sim --knowledge knowledge/1650L_1920  # Agent 执行+定位
.venv/bin/python -m fpga_autotest web --port 8080      # Web 工作台
.venv/bin/python -m pytest -q                             # 框架回归
```

运行产物位于 `runs/<run_id>/`：`run.log`、`report.json`、`report.md`、
`<case>/result.json`、`<case>/targets/*.log`。

评测运行产物位于 `evals/`：`evals.db`、`runs/<run_id>/report.{json,md}`。
