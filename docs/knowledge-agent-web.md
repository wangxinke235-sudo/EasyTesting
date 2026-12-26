# 本地知识库、Agent 执行诊断与 Web 工作台

参考 `fe2-remastered`（自主研究工作台：时间线、证据账本、SQLite 持久化、中文深色工作台 UI）设计。

## 1. 本地知识库（不进 git）

不同项目有不同的芯片架构、地址映射表、寄存器定义、测试点与模块文档。这些内容放在未跟踪的
项目工作区 `workspace/projects/<project>/knowledge/`（`workspace/` 已在 `.gitignore` 中排除）。

```bash
uv run swarmtest project init <project>     # 创建项目工作区（含 knowledge/ 骨架）
uv run swarmtest knowledge show             # 查看当前项目知识库
uv run swarmtest knowledge search DPM       # 检索当前项目知识库
uv run swarmtest knowledge resolve 'BASE_REG[0]+0x3300'
```

目录结构：

```
workspace/projects/<project>/knowledge/
├── project.yaml        # 芯片架构、核数、产品、说明
├── address_map.yaml    # 命名地址块：name/base/stride/count/aliases/description
├── registers.yaml      # 寄存器：name/base/offset/access/description/fields/aliases
├── testpoints.yaml     # 测试点 / 用例表单行 / 预期
└── docs/*.md           # 模块说明文档
```

`framework/knowledge.py` 提供：

- `KnowledgeBase.load(dir)`、`summary()`、`search(query)`
- `resolve_address("NAME[index]+offset")` → 绝对地址
- `find_register(name_or_offset)`、`register_address(reg, index=...)`
- `prompt_context(query=...)`：给 Agent 的紧凑上下文

不同芯片项目只需维护各自的知识库目录，用例生成、校验方式与 Agent 诊断都会读取它。

## 2. Agent 执行与失败定位

```bash
uv run swarmtest agent run --sim
uv run swarmtest agent run --sim --cases CASE_A CASE_B
uv run swarmtest agent runs
uv run swarmtest agent show [RUN_ID]
```

流程：

1. 逐用例执行（复用 `framework/engine.py`），实时记录 `agent_events` 时间线：
   `run_start → case_start → case_pass/case_fail → diagnosis_start → diagnosis → knowledge → probe → tool_call/llm → diagnosis_result → run_finish`。
2. 用例失败时运行诊断：
   - **规则 + 探针**（始终可用）：按错误签名分类（连接失败/超时/命令不存在/[ERR]/断言不匹配），
     检索知识库，执行只读探针，给出假设、证据、建议与置信度。
   - **AI 诊断**（配置了 `llm` 时）：OpenAI-compatible `/chat/completions`。
     默认 **单次推理**（`llm.tool_loop=false`）：把失败检查点、命令步骤、规则假设、探针与知识库命中
     作为证据一次性交给模型，输出结构化 JSON（root_cause / summary / hypotheses / analysis），
     耗时一次请求、稳定可靠；设置 `llm.tool_loop=true` 可启用**工具循环**（最多 4 步，开启定位代码修改时最多 6 步 + 墙钟预算 75s），
     Agent 可调用只读工具 `run_command`（仅只读前缀）、`search_knowledge`、`resolve_address`、
     `read_knowledge_doc`、`read_case_source`。
     LLM 不可用/超时/调用失败时自动回退到规则诊断，不中断执行。
3. 运行结束生成最终分析：通过数、每个失败用例的根因与建议。
4. 每次运行前后有现场保护：运行开始前快照当前项目工作区（`cases/`、`knowledge/`、`forms/`、
   `case_meta.yaml`）与固件仓库；运行中发生的修改按用例归因生成 unified diff 补丁，
   结束后写入 `<data_dir>/runs/<run_id>/patches/`（`<patch_id>.patch` 与 `manifest.json`）
   并恢复到运行前现场。运行前已有的固件工作区改动会保留；Agent 不会执行 `git add/commit/push`，
   若检测到 `HEAD`/分支/暂存区变化只告警（`vcs_violation`），不会自动回退。
   时间线会记录 `guard_snapshot`、`patch_captured`、`restore_done`、`restore_error` 等事件。

AI 接入点（`agent/llm.py` 为统一 OpenAI 兼容客户端）：

- **失败诊断**（`agent/diagnose.py`）：LLM 工具循环，工具为只读探针 `run_command`、`search_knowledge`、`resolve_address`、`read_knowledge_doc`、`read_case_source`；
- **Web 对话**（`agent/chat_agent.py`）：LLM 工具循环，工具可真正启动运行/查询状态/诊断/查知识库；
- 两处都支持无 LLM 回退（规则 + 探针 / 规则指令）。

### 定位时的受控代码修改（默认关闭）

项目级 `run_policy.allow_diagnose_edits=true`（Web“项目设置”勾选“允许定位时修改用例/固件代码”，或命令行
`swarmtest agent run --allow-edits`）且 AI 工具循环 `llm.tool_loop=true` 时，失败诊断 Agent 额外获得四个工具：
`read_case_script`、`edit_case_script`、`read_firmware_file`、`edit_firmware_file`。

- 仅手动运行（operator）在开关打开时提升为 `operator_edit` 权限档案；对话触发的运行始终使用 `chat`
  档案，即使项目开关打开也没有代码编辑工具；
- 编辑经由受控网关（`agent/edit_gateway.py`）执行：仅允许项目 `cases/*.py` 与固件源码目录；禁止知识库、
  `cases/` 之外的项目文件、固件 `build/out/artifacts`、隐藏目录/符号链接、二进制或超大文件；仅支持
  精确单次文本替换；不提供任何 git/shell 命令；
- 修改仅用于验证定位思路：本次运行结束后由现场保护自动还原，改动生成 `.patch` 备份并展示在 Web 页面，
  不会自动提交到 git；时间线记录 `code_edit` / `code_edit_summary`；
- 未配置可用 LLM 或未开启工具循环时，即使开关打开也不会出现编辑工具，并记录 `edit_skipped` 事件。

配置 `base_url / model / api_key` 有两种方式：

1. **Web 对话框（推荐，即时生效）**：打开 `uv run swarmtest web`，右侧“对话指令”栏顶部点击 **“AI 设置”** 按钮，
   填写 Base URL（如 `http://127.0.0.1:8000/v1`）、Model、API Key、Temperature、Timeout 并保存。
   配置写入 `var/web/agent.db`（或 `--data-dir` 下的 `agent.db`）的 `settings` 表，覆盖项目 `config.json` 的 `llm`；
   保存后“AI 未配置”徽标变为“AI 已启用”，对话与失败诊断均使用该模型，无需重启。
2. **项目配置文件**：编辑 `workspace/projects/<project>/config.json` 的 `llm` 字段（`web`、`agent run`、`eval` 通用）：

```json
"llm": {
  "base_url": "http://host:8000/v1",
  "model": "<model-name>",
  "api_key": "",
  "temperature": 0.1,
  "timeout": 180,
  "enabled": true,
  "tool_loop": false
}
```

Web 的“AI 设置”对话框中点击“发现模型”可调用 `POST /api/settings/llm/discover`
（服务端代填 `base_url/api_key` 后请求 `{base_url}/models`）自动列出可用模型。
运行记录 `meta.llm` 只保存模型名与诊断模式（工具循环/单次推理），不保存任何凭据。

也可用 CLI 查看/设置当前生效配置：

```bash
curl -s http://127.0.0.1:8080/api/settings/llm
curl -s -X POST http://127.0.0.1:8080/api/settings/llm -H 'Content-Type: application/json' \
  -d '{"base_url":"http://host:8000/v1","model":"<model-name>","api_key":"<key>"}'
```

运行数据（不提交到 git，`.gitignore` 已排除 `var/`）：`var/agent/agent.db`，表
`agent_runs` / `agent_cases` / `agent_events` / `agent_patches`；补丁全文保存在
`<data_dir>/runs/<run_id>/patches/`。

权限边界：对话指令只能读取知识库，不能修改知识库、修改用例脚本/固件代码或执行 git 提交；
知识库写操作仅由“知识库预览”页面的人工编辑接口触发。对话与手动运行触发的运行都会记录权限
profile 到 `agent_runs.meta.permission_profile`（`{id, permissions}`），被拒绝的对话工具调用会记入
`tool_calls` 并标记 `permission_denied`。

## 3. Web 工作台

```bash
uv run swarmtest web --port 8080 --knowledge workspace/projects/<project>/knowledge
# 浏览器打开 http://127.0.0.1:8080
```

纯标准库 HTTP 服务（无额外依赖），单页中文红白主题 UI，三栏布局（左侧运行与用例、中间运行详情/知识库预览、右侧对话指令），展示：

- **运行记录列表** + 运行状态/结论徽标
- **进度条与统计**：完成数/总数、通过/失败数
- **用例执行情况**：逐用例状态、耗时、检查点通过数、诊断摘要
- **用例详情**：错误、检查点表（步骤/预期/实际/结果）、执行日志（逐条带时间戳/级别/命令回显，可按“全部/检查点/日志/定位”分页查看并下载纯文本日志）、问题定位（根因、假设与建议、现场探针、知识库命中、定位思路）、代码修改备份（所属用例的补丁文件列表、增删行数、已还原/恢复失败徽标、diff 查看与 `.patch` 下载）
- **代码修改备份**：运行详情顶部显示修改文件数与还原汇总徽标；恢复失败或 VCS 异常时红色警示并显示备份路径；页面列出本 run 的所有补丁，可展开查看 unified diff、下载 `.patch`
- **执行与定位时间线**：按序号展示所有事件（含探针、知识库检索、LLM 工具调用，以及现场快照、补丁捕获、现场恢复、VCS 异常等专属样式）
- **侧栏操作**：勾选用例、选择模拟器/真实目标、启动运行、取消运行、知识库检索
- **知识库预览**（中间“知识库预览”页签）：文件列表（`project.yaml`/`address_map.yaml`/`registers.yaml`/`testpoints.yaml`/`docs/*.md`），点击预览内容、编辑保存、新建、删除、下载、上传文件
- **对话指令**（右侧栏，类 fe2 AI Agent）：
  - 配置 OpenAI 兼容模型后（“AI 设置”对话框填写 Base URL / Model / API Key / Temperature / Timeout，可运行时保存到 `agent.db` 的 `settings` 表，覆盖项目 `config.json` 的 `llm`），对话由 LLM 工具循环处理：模型可调用 `list_cases`、`run_cases`、`get_run_status`、`diagnose_cases`、`search_knowledge`、`list_knowledge_files`、`read_knowledge_file`，最多 8 步，最终用中文回答；对话工具受能力档案约束，知识库只读，用户要求修改知识库时会提示去“知识库预览”手动编辑；
  - 未配置 AI 或 LLM 调用失败时自动回退到规则指令（运行/定位/状态/知识库/帮助），保证离线可用；
  - 触发运行后自动切换并实时跟踪该运行

API：

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| GET | `/api/health` | 健康检查 |
| GET | `/api/cases` | 已注册用例 |
| GET | `/api/knowledge/summary` | 知识库摘要 |
| GET | `/api/knowledge/search?q=` | 知识库检索 |
| POST | `/api/agent/run` | 启动后台 Agent 运行 `{"cases": [...], "sim": true}` |
| GET | `/api/agent/runs` | 运行列表 |
| GET | `/api/agent/runs/<id>` | 运行详情（run + cases + events + patches，cases 内含 `logs` 日志事件，patches 为补丁元数据） |
| GET | `/api/agent/runs/<id>/patches` | 本 run 的补丁元数据列表 |
| GET | `/api/agent/runs/<id>/patches/<patch_id>` | 补丁详情（含 unified diff 文本） |
| GET | `/api/agent/runs/<id>/patches/<patch_id>/download` | 下载 `.patch` 文件 |
| GET | `/api/agent/runs/<id>/cases/<name>/logs` | 单用例纯文本日志 |
| GET | `/api/agent/runs/<id>/stream` | SSE 实时事件流 |
| POST | `/api/agent/runs/<id>/cancel` | 取消运行 |
| GET | `/api/knowledge/files` | 知识库文件列表 |
| GET | `/api/knowledge/file?path=` | 读取文件内容 |
| GET | `/api/knowledge/download?path=` | 下载文件 |
| POST | `/api/knowledge/file` | 新建/保存文件 `{"path","content"}` |
| POST | `/api/knowledge/upload` | 上传文件（multipart：`path` + `file`） |
| POST | `/api/knowledge/delete` | 删除文件 `{"path"}` |
| GET | `/api/chat` | 对话历史 |
| POST | `/api/chat` | 下发指令 `{"message"}`，返回回复与可选 `run_id` |
| POST | `/api/chat/clear` | 清空对话历史 |
| GET | `/api/settings/llm` | 查询 AI 配置状态（不回显 api_key） |
| POST | `/api/settings/llm` | 保存 AI 配置（`base_url/model/api_key/temperature/timeout/enabled/tool_loop`） |
| POST | `/api/settings/llm/discover` | 发现模型（请求 `{base_url}/models`，返回模型 ID 列表） |

Web 数据默认在 `var/web/agent.db`（`--data-dir` 可改）。
