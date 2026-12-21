# 本地知识库、Agent 执行诊断与 Web 工作台

参考 `fe2-remastered`（自主研究工作台：时间线、证据账本、SQLite 持久化、中文深色工作台 UI）设计。

## 1. 本地知识库（不进 git）

不同项目有不同的芯片架构、地址映射表、寄存器定义、测试点与模块文档。这些内容放在未跟踪的
项目工作区 `workspace/projects/<project>/knowledge/`（`workspace/` 已在 `.gitignore` 中排除）。

```bash
uv run fpga-autotest project init <project>     # 创建项目工作区（含 knowledge/ 骨架）
uv run fpga-autotest knowledge show             # 查看当前项目知识库
uv run fpga-autotest knowledge search DPM       # 检索当前项目知识库
uv run fpga-autotest knowledge resolve 'BASE_REG[0]+0x3300'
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
uv run fpga-autotest agent run --sim
uv run fpga-autotest agent run --sim --cases CASE_A CASE_B
uv run fpga-autotest agent runs
uv run fpga-autotest agent show [RUN_ID]
```

流程：

1. 逐用例执行（复用 `framework/engine.py`），实时记录 `agent_events` 时间线：
   `run_start → case_start → case_pass/case_fail → diagnosis_start → diagnosis → knowledge → probe → tool_call/llm → diagnosis_result → run_finish`。
2. 用例失败时运行诊断：
   - **规则 + 探针**（始终可用）：按错误签名分类（连接失败/超时/命令不存在/[ERR]/断言不匹配），
     检索知识库，执行只读探针，给出假设、证据、建议与置信度。
   - **LLM 工具循环**（配置了 `llm` 时）：OpenAI-compatible `/chat/completions`，最多 8 步，
     Agent 可调用只读工具 `run_command`（仅允许只读前缀）、`search_knowledge`、
     `resolve_address`、`read_knowledge_doc`、`read_case_source`，最后输出结构化 JSON 结论。
     LLM 不可用/调用失败时自动回退到规则诊断，不中断执行。
3. 运行结束生成最终分析：通过数、每个失败用例的根因与建议。

配置（`configs/*.json`）：

```json
"llm": {
  "base_url": "http://host:8000/v1",
  "model": "<model-name>",
  "api_key": "",
  "temperature": 0.1,
  "timeout": 60,
  "enabled": true
}
```

运行数据（不提交到 git，`.gitignore` 已排除 `var/`）：`var/agent/agent.db`，表
`agent_runs` / `agent_cases` / `agent_events`。

## 3. Web 工作台

```bash
uv run fpga-autotest web --port 8080 --knowledge workspace/projects/<project>/knowledge
# 浏览器打开 http://127.0.0.1:8080
```

纯标准库 HTTP 服务（无额外依赖），单页中文红白主题 UI，三栏布局（左侧运行与用例、中间运行详情/知识库预览、右侧对话指令），展示：

- **运行记录列表** + 运行状态/结论徽标
- **进度条与统计**：完成数/总数、通过/失败数
- **用例执行情况**：逐用例状态、耗时、检查点通过数、诊断摘要
- **用例详情**：错误、检查点表（步骤/预期/实际/结果）、执行日志（逐条带时间戳/级别/命令回显，可按“全部/检查点/日志/定位”分页查看并下载纯文本日志）、问题定位（根因、假设与建议、现场探针、知识库命中、定位思路）
- **执行与定位时间线**：按序号展示所有事件（含探针、知识库检索、LLM 工具调用）
- **侧栏操作**：勾选用例、选择模拟器/真实目标、启动运行、取消运行、知识库检索
- **知识库预览**（中间“知识库预览”页签）：文件列表（`project.yaml`/`address_map.yaml`/`registers.yaml`/`testpoints.yaml`/`docs/*.md`），点击预览内容、编辑保存、新建、删除、下载、上传文件
- **对话指令**（右侧栏）：用自然语言下发命令，支持“运行全部用例 / 运行 <CASE_ID> / 运行 <标签> 用例”“定位 <CASE_ID> / 分析上次失败”“上次运行状态”“查知识库 <关键字>”“帮助”；触发运行后自动切换并实时跟踪该运行。指令先走规则匹配，配置了 `llm` 时未命中可回退 LLM 意图解析

API：

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| GET | `/api/health` | 健康检查 |
| GET | `/api/cases` | 已注册用例 |
| GET | `/api/knowledge/summary` | 知识库摘要 |
| GET | `/api/knowledge/search?q=` | 知识库检索 |
| POST | `/api/agent/run` | 启动后台 Agent 运行 `{"cases": [...], "sim": true}` |
| GET | `/api/agent/runs` | 运行列表 |
| GET | `/api/agent/runs/<id>` | 运行详情（run + cases + events，cases 内含 `logs` 日志事件） |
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

Web 数据默认在 `var/web/agent.db`（`--data-dir` 可改）。
