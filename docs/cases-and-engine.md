# 用例编写与执行引擎

## 用例组织

用例不在框架仓库中维护，而是放在未跟踪的项目工作区 `workspace/projects/<name>/cases/*.py`。
`cases/registry.py` 在启动时扫描该目录自动发现并注册 `TestCase` 子类（`name` 非空、且非基类）。
新增用例只需在项目 `cases/` 下加一个 `.py` 文件，无需修改框架代码。

每个用例记录结构化检查点（expected/actual/detail），报告含环境信息、结果表和逐检查点明细。

### 目标别名 ap / cpu

`ap` 与 `cpu` 互为别名：`required_targets=('ap',)` 的用例即使配置里只有 `cpu`（或反之）也能解析到同一连接；两者同时配置时优先精确名称。连接与锁按解析后的目标名复用（同一连接），`self.targets['ap']` / `self.targets['cpu']` 均可访问。实现在 `swarmtest/framework/config.py` 的 `TARGET_ALIASES` / `resolve_target_name()` 与 `swarmtest/standalone_runtime.py`。

## 编写新用例

继承 `swarmtest.cases.base.ShellCase`（旧别名 `IpuCase` 仍可用）：

```python
from swarmtest.cases.base import ShellCase

class MyCase(ShellCase):
    name = "MY_CASE_001"
    title = "示例用例"
    category = "能效/原型验证/DPM"  # 可选：Web 侧边栏用例目录分级路径
    tags = ("my",)
    timeout = 60

    async def run(self) -> None:
        lines = await self.cmd("some status command")
        self.check("line count == 8", len(lines) == 8, expected=8, actual=len(lines))
```

- `self.cmd(command, timeout=..., expect_err=...)`：发送命令并返回过滤掉回显/提示符后的响应行
- `self.check(name, passed, expected=..., actual=..., detail=...)`：记录检查点
- 用例通过条件：无失败检查点、无异常逃逸、未超时
- 放进当前项目 `workspace/projects/<name>/cases/my_case.py` 即自动注册

## 执行引擎选项

`configs/*.json` 的 `case_options` 支持：

```json
{
  "case_options": {
    "retries": 1,
    "fail_fast": false,
    "CASE_A": {"retries": 2},
    "CASE_B": {"skip_run": true}
  }
}
```

| 选项 | 作用 |
| :--- | :--- |
| `retries`（全局或按用例） | 失败/错误/超时后额外重跑的尝试次数 |
| `fail_fast` | 首个非通过用例后停止 `run_cases` |
| `skip_run` | 只执行 `setup()`/`teardown()`，跳过 `run()` |

## 结果与报告

- 每个用例写 `<run_dir>/<case>/result.json`，字段：`case_id`、`name`、`title`、`status`、`duration_s`、`checks`、`error`、`started_at`、`attempts`、`steps`
- `steps` 为该用例执行期间记录的全部日志消息
- `report.json` 汇总全部用例；`report.md` 含结果表（含尝试次数）、检查点明细和步骤日志段

## 超时与 teardown

- 用例体（setup + run）超时由 `case.timeout` 控制
- teardown 独立 180s 超时，总是执行
- 用例结束后自动关闭 target 连接

## 用例导出

`swarmtest export` 把当前项目用例导出为两种交付形态：

### Excel 表单（与测试表单一一对应）

```bash
swarmtest export --format xlsx                          # 全部用例 -> exports/cases_export.xlsx
swarmtest export --format xlsx --cases AMU_001 DPMP_004 # 指定用例
swarmtest export --format xlsx --form 表单.xlsx          # 指定表单源（.xlsx/.json；默认取 forms/ 下最新 xlsx，其次 json）
```

- 输出为 21 列表单（Depth / 特性_* / 用例_*），优先用表单行回填；表单缺失字段
  回落到用例类属性与 `case_meta.yaml`；`用例_自动化脚本/路径` 填用例源文件相对路径。
- xlsx 写入用标准库（zipfile + inlineStr OOXML），无需 openpyxl；
  `swarmtest.export.read_xlsx_rows` 可读回校验。
- Web 工作台同步提供下载：`GET /api/export/excel?cases=A,B`（不传 cases 导出全部），
  前端用例树的「导出 Excel / 导出 Python」按钮。

### CIDA 用例格式 Python 导出（可离线 standalone 运行）

完整架构、双运行模式和超时语义见 [CIDA 集成说明](cida.md)。

```bash
swarmtest export --format python --out exports/cases_standalone
# 产物为 CIDA TestScript 树：每用例目录含 script.py + testcase_config.py
#   exports/cases_standalone/
#     TestScript/
#       swarmtest_runtime.py      # 共享运行时（兼容层/基类/reg_info 数据/CIDA 桥接）
#       swarmtest_utils.py        # 共享工具（config 快捷方式、run_cases、报告）
#       能效/原型验证/AMU/AMU_001/
#         script.py               # CIDA async IAutosCase 风格入口
#         testcase_config.py      # feature/name/topology/number/parameter
#       ...
#
# 上传 CIDA：把 TestScript/ 放到 <project>/<group>/TestScript/ 下，
# 目录结构与 CIDA 用例库一致；CIDA 执行机按以下方式调用，无需 --config：
python "./TestScript/能效/原型验证/AMU/AMU_001/script.py" <project_root>
# 读取 <project_root>/TestConfig/lcm_config/lcm_config.py 的 env_info/ftp_info，
# 以及可选的 script_max_runtime（秒；未配置/0=不限时，正数=单用例执行上限），
# 向 <project_root>/TestLog/result.txt 追加 "<case> <pass|fail> <begin> <end>"。

# 同一脚本离线 standalone 运行（无需安装 swarmtest 包）：
python script.py --config project_config.json --report report.json
python script.py --ipu-host 10.x.x.x --ipu-port 2323   # 简化 telnet 目标
python script.py --list                                # 查看内嵌用例
```

- `script.py` 保持 CIDA 风格：`from testcase_config import *`、
  `class IAutosCase(IautosTestCaseFrame)`、`precondition_async` /
  `procedure_async` / `postcondition_async` 三个 async 方法、`failure`、末尾
  `IAutosCase(testname=testcase_number[0]).startcase()`。
- 用例代码直接展开到 `IAutosCase` 的三个 phase 方法中（`precondition` /
  `procedure` / `postcondition` 重命名为 `*_async`，保留原有方法体、嵌套函数、
  类属性与辅助方法），不再内嵌整份用例源码或通过代理回调执行；`failure` 仅打印
  `4 失败`。共享 `swarmtest_runtime.py` 在 `sys.modules` 预置最小 `swarmtest.*`
  兼容模块，并内嵌 `iautos_compat.py`、用例基类、`iautos_data/reg_info/*.json`
  （zlib+base64，运行时解包到临时目录）及 FTP 小文件；`IautosTestCaseFrame`
  组合兼容层 `IAutosCaseBase`，使展开后的方法可直接使用 `self.targets` /
  `self.ipu` / `self.check_assert` 等接口。
- `startcase()` 根据参数自动分支：带 `--config/--ipu-host/--list` 等选项走
  standalone 批量执行；无选项时按 CIDA 模式定位 `TestConfig/lcm_config/lcm_config.py`。
- CIDA 模式默认不限制单用例执行时间；`lcm_config.py` 设置正数
  `script_max_runtime` 时按该秒数超时终止并标记 `timeout`（`0`/缺省表示不限时）。
  standalone 模式仍由 `--timeout` 控制（`0` 表示沿用用例类 `timeout`）。
- `swarmtest_utils.py` 提供 `quick_config(host, port)` / `load_config(path)` /
  `run_cases(...)`，可按需组合多个用例脚本批量执行。
- 依赖：Python 3.10+；telnet 目标需 `pip install telnetlib3`，SSH 目标需 `asyncssh`。
- 每个用例独立 setup/run/teardown，输出逐用例 PASS/FAIL/检查点统计，非零退出码表示存在失败。
- 模拟器配置（`sim`）在导出脚本中始终禁用：该脚本面向真实 telnet/SSH 目标。
- Web 工作台「导出 Python」按钮下载的是上述 `TestScript/` 树的 zip 包
  （`GET /api/export/python?cases=A,B`）。
