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
uv run autotest project init <project>     # 创建项目骨架并设为 active
uv run autotest project list               # 列出所有项目
uv run autotest project show [name]        # 查看项目用例、知识库、配置

uv run autotest list                       # 列出当前项目用例
uv run autotest run --sim                  # 执行当前项目用例
uv run autotest knowledge show             # 当前项目知识库摘要
uv run autotest knowledge search <query>
uv run autotest knowledge resolve '<SPEC>'
uv run autotest agent run --sim            # 默认使用当前项目知识库
uv run autotest eval run workspace/projects/<project>/evals/<suite>.py --sim
uv run autotest web --port 8080            # 默认读取当前项目用例与知识库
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

## 测试环境 / 平台管理

每个项目可维护多个测试环境，存放在未跟踪的项目目录：

```
workspace/projects/<project>/
  environments/<id>.json      # 单个环境的设备、固件、模拟器、运行策略、可选 AI 配置
  environments.yaml           # active: <id>
```

- 环境字段：`name/description/tags/status`、`dut`（`dut_id` 逻辑引用键 +
  `board_id/serial_no/hardware_rev` 物理资产属性）、`targets`（按目标覆盖连接与超时）、
  `firmware`、`sim`（含 `autostart/port/faults`）、`ftp`、`run_policy`、可选 `llm`。
- 环境的 `targets` 整体替换项目 `config.json` 中的目标定义（字段可在界面编辑）；
  其他字段按字段合并且优先于项目默认。
- 运行接口 `POST /api/agent/run` 可传 `environment_id`；不传则使用当前激活环境。
  运行记录 `meta.environment` 保存环境快照（凭据脱敏）。
- 管理 API：`GET/POST /api/environments`、`GET/PUT /api/environments/<id>`、
  `POST /api/environments/<id>/{activate,duplicate,delete,check}`。
  连通性检测：模拟器环境直接通过；硬件环境对每个 target 做 TCP 探测并更新状态
  （`online/offline`）。API 永不回显 `llm.api_key`、`ftp.passwd`。


## 知识库分层：通用知识库 + 项目知识库

知识库由两层组成，检索/诊断时合并加载，项目层同名条目覆盖通用层：

```
knowledge_common/                 # 通用知识库（仓库内置，跨项目复用）
  project.yaml / address_map.yaml / registers.yaml / testpoints.yaml
  docs/**.md

workspace/projects/<project>/knowledge/   # 项目知识库（未跟踪）
  project.yaml / address_map.yaml / registers.yaml / testpoints.yaml
  docs/**.md
```

- 代码入口：`KnowledgeBase.load_layered(project_root, common_root)`；
  `Project.knowledge()`、`agent run`、Web 工作台均默认按此分层加载。
- 条目覆盖规则：`address_map` / `registers` 按 `name` 覆盖；`docs` 中通用文档以
  `common/<相对路径>` 命名，同名项目文档覆盖通用文档。
- Web 知识库页通过“通用知识库 / 项目知识库”切换查看与编辑；
  文件管理 API 用 `scope=common|project` 区分（默认 project）。

## 多端口环境与协议（telnet / ssh）

环境端口列表 `endpoints` 表示同一环境下的多个连接口（例如 FPGA telnet: btb/cpu/ipu；
ASIC ssh: bmc/cpu；ASIC telnet: btb/cpu/ipu）：

- 每个端口：`id`（环境内唯一）、`role`（用例 target_name，如 `ipu/cpu/btb/bmc`）、
  `protocol`（`telnet` 或 `ssh`）、`host`、`port`、`prompt`、
  `auth`（SSH 的 `username/password`，支持 `key_file`/`passphrase`，可选 `pty`）、
  `read_timeout`、`hang_timeout`、`enabled`、`tags`。
- `role_bindings`：`角色 -> 端口 id`，决定用例 `ctx.target("ipu")` 实际连哪个端口；
  未绑定的启用端口按 `role` 自动生效。
- 旧格式 `targets{name: {conn, idle_resp}}` 在读取时自动迁移为 endpoint + binding。
- SSH 使用 `asyncssh`（交互式 shell，默认不申请 PTY，避免本地回显噪声；
  `auth.pty=true` 时申请 xterm）。telnet 仍使用 `telnetlib3`。
- 运行记录 `meta.environment.endpoints` 保存端口快照（密码脱敏）。
- 平台管理 UI 以表格管理端口，逐行选择协议/角色并编辑连接参数；
  角色绑定区为每个角色选择使用的端口。
