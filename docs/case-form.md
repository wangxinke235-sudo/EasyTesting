# 用例表单 → 验证方案 / 用例执行

`framework/form.py` + `form` / `run --form` 子命令支持只给“用例表单 + 模块说明文档”。

## 命令

```bash
uv run fpga-autotest form workspace/projects/<project>/forms/case_form_sample.md --list
uv run fpga-autotest form workspace/projects/<project>/forms/case_form_sample.md \
    --doc 模块说明.md --plan-out plan.md          # 生成 Markdown 验证方案
uv run fpga-autotest run --sim --form workspace/projects/<project>/forms/case_form_sample.md
```

`form` 子命令参数：

| 参数 | 说明 |
| :--- | :--- |
| `form_path` | 表单文件：`.md` / `.csv` / `.yaml` / `.yml` / `.json` |
| `--doc` | 模块说明文档（Markdown），追加到验证方案的“模块说明摘要” |
| `--plan-out` | 验证方案输出路径；省略则打印到 stdout |
| `--list` | 仅列出解析出的用例 ID/模块/标题/命令数 |

## 表单格式

支持格式：

- `.md`：第一个含 `id`（或 `case`/`case_id`）列表头的 Markdown 表格
- `.csv`：首行为表头
- `.yaml`/`.yml`：`cases:` 列表
- `.json`：`{"cases": [...]}` 或直接列表

列名（大小写不敏感，缺列容忍）：

| 列 | 说明 |
| :--- | :--- |
| `id`（或 `case`/`case_id`） | 用例 ID；缺省自动生成 `FORM_001`… |
| `module`（或 `domain`） | 模块名，写入验证方案 |
| `title`（或 `name`） | 用例标题 |
| `preconditions` | 前置条件文本，写入验证方案 |
| `steps` | 手工测试步骤文本，写入验证方案 |
| `commands`（或 `command`） | 自动执行命令，`;` 或换行分隔 |
| `expected`（或 `expect`/`pass_criteria`） | 预期结果文本，写入验证方案 |
| `tags` | 逗号/空格分隔标签 |
| `timeout` | 用例超时秒数，默认 120 |
| `notes`（或 `description`） | 备注 |

### commands 语法

每条命令写成：

```text
命令 => 期望
```

- 分隔符：`;` 或换行
- `=>`（也接受 `->`）左侧为发送到目标机的命令，右侧为期望
- 期望类型：
  - 普通文本：命令回复中必须包含该文本
  - `re:<正则>`：回复中必须匹配该正则（`re.search`）
  - `not:<文本>`：回复中不得出现该文本
  - 留空：只要求命令正常返回

带 `commands` 的行生成可执行用例（`build_scripted_cases`）；无 `commands` 的行（人工项）只进入验证方案。

## 示例

```markdown
| id | module | title | preconditions | steps | commands | expected | tags | timeout |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: |
| FIX_001 | TIME | 时钟分频回读 | 设备上电 | 1. 设为 1000 2. 回读 | clk div 0 1000 => OK; clk info => freq 1000 | 分频回读一致 | clk,div | 60 |
```

表单文件同样放在未跟踪的项目工作区 `workspace/projects/<project>/forms/` 下。
