# 项目工作区（未跟踪）

框架仓库只维护**通用代码**（执行引擎、目标机、评测层、Agent、Web、模拟器）。
具体项目的用例、知识库、配置、表单、评测套件都放在未跟踪的 `workspace/` 目录，**不提交到 git**。

## 目录结构

```
workspace/                              # .gitignore 已排除
├── project.yaml                        # active: <project>
└── projects/<project>/
    ├── config.json                     # 目标机 conn/idle_resp、固件、sim、llm、case_options
    ├── cases/*.py                      # 用例定义（TestCase 子类），自动发现
    ├── knowledge/                      # 项目知识库
    │   ├── project.yaml                # 芯片架构、核数、产品
    │   ├── address_map.yaml            # 命名地址块（base/stride/count/aliases）
    │   ├── registers.yaml              # 寄存器（base/offset/fields/aliases）
    │   ├── testpoints.yaml             # 测试点 / 预期
    │   └── docs/*.md                   # 模块说明文档
    ├── forms/                          # 用例表单（.md/.csv/.yaml/.json）
    └── evals/                          # 评测套件（Suite）
```

## 环境变量

- `FPGA_AUTOTEST_WORKSPACE`：覆盖工作区根目录（默认仓库下 `workspace/`）。

## 命令

```bash
uv run fpga-autotest project init <project>     # 创建项目骨架并设为 active
uv run fpga-autotest project list               # 列出所有项目
uv run fpga-autotest project show [name]        # 查看项目用例、知识库、配置

uv run fpga-autotest list                       # 列出当前项目用例
uv run fpga-autotest run --sim                  # 执行当前项目用例
uv run fpga-autotest knowledge show             # 当前项目知识库摘要
uv run fpga-autotest knowledge search <query>
uv run fpga-autotest knowledge resolve '<SPEC>'
uv run fpga-autotest agent run --sim            # 默认使用当前项目知识库
uv run fpga-autotest eval run workspace/projects/<project>/evals/<suite>.py --sim
uv run fpga-autotest web --port 8080            # 默认读取当前项目用例与知识库
```

## 解析规则

- **当前项目**：`workspace/project.yaml` 的 `active`；未设置时取 `workspace/projects/` 下第一个目录。
- **配置**：`--config` 优先；否则当前项目 `config.json`；缺失时使用 `framework/project.py::default_config`。
- **用例注册**：`cases/registry.py` 每次需要时调用 `reload_registry()`，扫描当前项目 `cases/*.py`，
  注册模块内定义的 `TestCase` 子类（`name` 非空且不为 `unnamed`）。
- **知识库**：`agent`、`web`、`knowledge` 命令默认读取当前项目 `knowledge/`；显式 `--knowledge/--dir` 可覆盖。

## 多项目切换

```bash
# 切到另一项目：改 workspace/project.yaml 的 active，或
printf 'active: other_project\n' > workspace/project.yaml
```

每个项目互不干扰；框架代码、用例 ID 约定和执行/评测/诊断流程保持一致，差异全部落在项目工作区里。

## 迁移旧结构

此前提交在仓库里的 `configs/local.json`、`fpga_autotest/cases/<project>*.py`、`evals/smoke_suite.py`、
`examples/case_form_sample.md` 已移出 git，放入 `workspace/projects/1650L_1920/` 对应的子目录，
作为本地示例保留（未跟踪）。
