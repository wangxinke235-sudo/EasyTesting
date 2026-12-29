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

- `SWARMTEST_WORKSPACE`：覆盖工作区根目录（默认仓库下 `workspace/`）。

## 命令

```bash
uv run swarmtest project init <project>     # 创建项目骨架并设为 active
uv run swarmtest project list               # 列出所有项目
uv run swarmtest project show [name]        # 查看项目用例、知识库、配置

uv run swarmtest list                       # 列出当前项目用例
uv run swarmtest run --sim                  # 执行当前项目用例
uv run swarmtest knowledge show             # 当前项目知识库摘要
uv run swarmtest knowledge search <query>
uv run swarmtest knowledge resolve '<SPEC>'
uv run swarmtest agent run --sim            # 默认使用当前项目知识库
uv run swarmtest eval run workspace/projects/<project>/evals/<suite>.py --sim
uv run swarmtest web --port 8080            # 默认读取当前项目用例与知识库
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

此前提交在仓库里的 `configs/local.json`、`swarmtest/cases/<project>*.py`、`evals/smoke_suite.py`、
`examples/case_form_sample.md` 已移出 git，放入 `workspace/projects/1650L_1920/` 对应的子目录，
作为本地示例保留（未跟踪）。

## 测试环境 / 平台管理

每个项目可维护多个测试环境，存放在未跟踪的项目目录：

```
workspace/projects/<project>/
  environments/<id>.json      # 单个环境的设备、端口、模拟器、可选 AI 配置
  environments.yaml           # active: <id>
  case_meta.yaml              # 用例详情元数据（描述 / 前置 / 执行步骤 / 成功判定依据）
  forms/*.json                # 用例表单（例如 Excel 导出的 case_form.json）
```

- 环境字段：`name/description/tags/status`、`dut`（`dut_id` 逻辑引用键 +
  `board_id/serial_no/hardware_rev` 物理资产属性）、`endpoints`/`role_bindings`、
  `targets`（按目标覆盖连接与超时）、`sim`（含 `autostart/port/faults`）、`ftp`、可选 `llm`。
- **固件配置（`firmware`）与运行策略（`run_policy`）属于项目而非单个环境**，统一存放在
  `workspace/projects/<project>/config.json`，所有环境共用：
  - `GET /api/project/settings` 返回项目固件、运行策略与生效值；
  - `PUT /api/project/settings` 修改并写回 `config.json`，同时同步到当前服务的 `PlatformConfig`；
  - Web 侧栏“项目”页可编辑固件仓库/defconfig/产物/烧写命令与单用例超时/重试/自动诊断/默认标签；
  - 运行记录前缀是**单次运行级**选项：Web 点击“运行选中”弹出启动对话框，可选择执行平台（环境/模拟器）、
    填写本次运行前缀并查看选中用例总览；CLI 用 `swarmtest agent run --run-prefix <prefix>`，
    `--run-id` 仍可直接指定完整 ID。运行记录 ID 格式为 `<prefix>_<UTC yyyymmddTHHMMSS>_<6位hex>`（单下划线分隔，前缀留空=agent）。
  - 运行策略由执行引擎应用：`timeout_s` 覆盖用例默认超时（0=用例自身 `timeout`），
    `retries` 为失败重试次数（用例级 `case_options` 优先），`auto_diagnose=false` 跳过失败自动诊断。
  - 旧环境文件若带有 `firmware`/`run_policy` 字段，会在服务启动时自动迁移到项目 `config.json`
    （`EnvironmentStore.migrate_legacy_fields()`）。
- 环境的 `endpoints`/`targets` 决定连接目标；其他环境字段按字段合并且优先于项目默认。
- 运行接口 `POST /api/agent/run` 可传 `environment_id`；不传则使用当前激活环境。
  运行记录 `meta.environment` 保存环境快照（凭据脱敏）。
- 管理 API：`GET/POST /api/environments`、`GET/PUT /api/environments/<id>`、
  `POST /api/environments/<id>/{activate,duplicate,delete,check}`。
  连通性检测：模拟器环境直接通过；硬件环境对每个 target 做 TCP 探测并更新状态
  （`online/offline`）。API 永不回显 `llm.api_key`、`ftp.passwd`。

## 用例详情页

用例在 Web 侧栏目录树中点击即可进入详情页（`CaseDetailPage.jsx`）：

- **用例说明**：名称/标签/分类/超时/源码位置、描述、前置条件、判定要点、表单信息与相关知识库。
- **执行过程**：用例步骤（来自 `case_meta.yaml` 或表单 `steps`）与判定成功依据（检查点规则）。
- **成功判定依据**：`case_meta.yaml` 的 `success_criteria` 或表单 `expect`，并附引擎通过条件
  （全部检查点 PASS、无异常逃逸、未超时）。
- **执行代码**：展示该用例定义所在 Python 源文件内容（`case.source.code`，接口返回），
  标题右侧标注相对路径与类起始行号。
- **历史执行**：该用例在 agent run 中的历史结果（状态/耗时/检查点/时间），点击可跳转对应运行详情。
- 数据接口：`GET /api/cases/<name>?run_limit=N` 返回 `case`（元数据）、`form`（表单行）、
  `knowledge`（相关文档/寄存器）、`recent_runs`（历史执行摘要）；`/api/cases` 列表额外返回
  `form_id`、`timeout`、`b_version`，以及最近一次执行结果 `last_status` / `last_run_id`
  （当前项目最近运行中该用例的状态；无记录为空=未运行）。
- 侧栏目录树每条用例显示状态圆点（绿=通过、红=未通过、灰=未运行）与 B 版本角标；
  搜索框下方可按运行状态（全部/通过/未通过/未运行）和 B 版本筛选。
- **模拟器执行的运行不计入用例状态**：运行 meta 标记 `sim=true`（环境 `sim.autostart` 或强制模拟器）
  时，`/api/cases` 的 `last_status/last_run_id` 会跳过该运行，避免模拟结果把用例标成通过/失败。
- **手动上传执行结果（以单个用例为单位）**：用例详情页「上传结果/日志」可填写该用例的执行结果
  （通过/未通过/跳过）或上传结果文件（CSV / TSV / JSON / Excel），并可粘贴日志文本或上传日志文件；
  接口 `POST /api/cases/<name>/result/upload`（multipart `status`/`result`/`log`/`log_text`，或 JSON
  `{"status","log_text"}`），会创建一条 `manual_<时间>_<hex>` 运行记录并写入该用例结果与日志，
  刷新用例状态与历史执行。原侧栏批量「上传执行结果」按钮与 `/api/agent/results/upload` 已移除。
- **运行记录备注与标签**：每条运行记录可通过 `PUT /api/agent/runs/<id>` 保存 `note`（备注）与
  `tags`（标签数组或逗号分隔字符串），显示在侧栏运行卡片与运行详情；侧栏运行记录支持按标签筛选。
- 用例详情元数据来源优先级：用例类属性（`description/preconditions/steps/success_criteria/form_id/b_version`）
  > 项目 `case_meta.yaml` > 表单字段。
- `b_version` 为用例 B 版本号（如 `B300`、`B500`，当前未定可留空），列表接口
  `/api/cases` 与详情接口均返回；详情页头部显示 `B版本` 徽标，表单信息区显示 `B版本` 行。
  Web 详情页头部可点击铅笔直接修改并保存：`PUT /api/cases/<name>` `{"b_version": "B300"}`
  （留空清除），写入项目 `case_meta.yaml` 并优先于用例类属性与表单字段。
  侧栏目录树勾选用例后可点「批量改B版本」一次性修改多选用例：
  `PUT /api/cases/batch` `{"cases": [...], "b_version": "B300"}`（留空清除覆盖，未知用例返回 400）。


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
