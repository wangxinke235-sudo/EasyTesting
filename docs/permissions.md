# 项目授权与隔离复测操作手册

## 一、从空目录演练

已验证 Linux x86_64、普通用户、系统 Python 3.13、Git、uv、Bubblewrap 和 libseccomp.so.2。需要允许非特权用户命名空间、seccomp 和本地文件锁。请在含 pyproject.toml 的仓库根目录操作。先安装锁定依赖，后续 demo 全程只使用本地模拟器。生产前端已随项目构建。

```bash
umask 077
uv sync --locked --python /usr/bin/python3.13
.venv/bin/python -c 'from fpga_autotest.agent.sandbox import available; available()'
LAB="$(mktemp -d)/demo"
.venv/bin/python -m fpga_autotest.sim.demo "$LAB" --enable
export FPGA_AUTOTEST_WORKSPACE="$LAB/workspace"
export EASYTESTING_ACCESS_FILE="$LAB/access.json"
printf '私有演练目录 %s\n' "$LAB"
.venv/bin/autotest web --host 127.0.0.1 --port 8080 --data-dir "$LAB/var"
```

创建命令拒绝覆盖已存在目录。去掉 `--enable` 可验证默认禁用行为。浏览器打开 <http://127.0.0.1:8080/>，使用账号 `demo` 和本次演练私有目录中 `password` 文件的完整随机口令登录。不要把该文件、工作区或配置提交到仓库。预检遇到 `ISOLATION_UNAVAILABLE` 时检查系统 Python 的实际位置是否在 /usr/bin 下、bwrap 可执行性和用户命名空间策略。保留只读查询，禁止在宿主直接运行候选作为回退。

1. 在右侧发送“把这次失败原因补进寄存器文档”。应看到 `KB_WRITE_DENIED` 和草稿提示。可在知识库页面人工保存项目文档，demo 无公共库写权限。
2. 保持“模拟器”勾选，不激活平台环境。单选 `SIM_INCREMENT` 点“运行选中”，单用例 demo 也可点“全部用例”。预期 4，实际 2。若从聊天发起，请回到人工运行页重新采集。
3. 打开这次失败，点“隔离修复并复测”，核对用例和固件范围后确认。页面打开新任务。原任务仍失败。新任务的运行结果也保留原判据的失败状态。
4. 点新任务中的用例行，再选“问题定位”。第一轮增加输入日志，实际 2。第二轮单独调整固件，实际 4，待审核。展开复测证据检查用例文件、摘要和镜像。点击“查看差异”“复制完整 Diff”或“下载 .patch”。刷新后从左侧运行记录重开。剪贴板权限不可用时用下载。
5. 再次人工运行原用例，仍应得到 2。用 Ctrl+C 停服。存档和审计留在演练目录。换回原项目时请使用新的终端，避免沿用演练环境变量。

## 二、配置身份和项目

`EASYTESTING_ACCESS_FILE` 指向服务进程可读、处于仓库与知识库外的私有 JSON 文件。一个用户一个高熵随机令牌，浏览器使用 HTTP Basic，API 支持 Basic 或 Bearer。令牌长度 32 至 256 个字符。文件保存令牌 UTF-8 字节的 SHA-256 小写十六进制摘要。沿用 demo 的随机生成方式，避免使用短密码或重复令牌。下面的占位符不能用于登录。

```json
[
  {"user":"operator","sha256":"<随机令牌摘要>","projects":{"demo":["read","run","patch","repair"]}},
  {"user":"editor","sha256":"<另一随机令牌摘要>","projects":{"demo":["read","kb.write"]}}
]
```

未配置文件时，匿名用户可读项目普通信息并使用规则对话。普通聊天仍会保存会话。配置文件后需登录。损坏或读不到文件会拒绝登录。授权按请求重新读取。浏览器标签 ID、模型返回值、请求体角色均不授予权限。默认只绑定回环地址，跨主机部署需由受信任的 HTTPS 网关保护。项目内运行与会话历史共享，不具备逐用户私有空间。每个项目使用独立的 `--data-dir`。首次打开会绑定当前项目名，缺省为 `local`。升级前应停服备份旧目录并确认旧记录归属。

| 动作 | 授权范围 |
| --- | --- |
| read | 其余授权的前提，普通项目查询与会话 |
| run | 人工执行、取消普通运行，以及从对话执行受限模拟测试 |
| hardware | 人工普通任务使用真实目标还需 run。修复和对话均不继承该能力 |
| kb.write / common.write | 在人工页面分别编辑项目库或公共库，两者独立 |
| manage | 管理环境、模型配置和删除或清空共享会话 |
| patch | 查看关联任务、诊断补丁、详情、下载及事件 |
| repair | 与 read、patch 一起允许人工发起一次授权修复。采集和取消还需 run |

普通人工入口保留原有工作区脚本加载能力，只给受信任的操作人和项目使用。Web 展示和聊天通过 AST 读取字面量元数据，动态生成类可能无法列出。对话仅支持能在隔离进程内使用内置 ipu 控制台和只读依赖运行的模拟用例。普通测试中需要额外服务、外部包或多端点的用例请走受信任人工流程。自定义调用 AgentRunner 时要给 runner.access 传入与 run_id 对应的 Access，丢失、替换或越权即拒绝。

## 三、启用特定模拟器用例

将下方片段合并到当前项目的 `config.json`，保留同级现有配置。示例默认关闭。只在授权演练项目将 enabled 改成 true 并重启。与其他项目共享同一逻辑模拟器时，使用相同的 instance、同一服务账号及 HOME，共用本机文件锁。

```json
{
  "sim": {
    "repair": {
      "enabled": false,
      "instance": "offline-demo",
      "provider": "demo",
      "cases": {
        "SIM_INCREMENT": {"file":"example.py","firmware":["logic.py"]}
      }
    }
  }
}
```

- 支持项目 `cases/` 下的单个声明式 FirmwareCase 和 `sim_firmware/` 下明确列出的 1 至 16 个平铺 UTF-8 Python 模块。首个模块必须实现 `evaluate(x, sim)` 并返回整数。用例只允许变更诊断 note，原输入、预期值和模块绑定冻结。修改判据、不能独立验证或未采集基线时停止自动尝试。旧失败可以只读分析。
- 每个任务最多两轮，每轮从原基线生成独立候选。最多改动 8 个文件，单文件上限 256 KiB，基线及单轮新旧改动字节分别限 1 MiB。无改动不生成补丁。隔离进程 CPU 限额 20 秒，地址空间 512 MiB，单文件输出 1 MiB，临时目录 32 MiB。单次复测墙钟 15 秒，普通对话执行 30 秒。
- `provider=demo` 只用于固定样例，使用内置提案，不调用外部模型。实际模型需显式指定 `provider=model` 以及受信任的项目 `llm.base_url`、`llm.model`、`llm.tool_loop=true` 并启用模型。修复使用项目配置，不采纳标签页覆盖。模型将接收授权源文件内容和必要复测信息，源码总量限制 32 KiB。必须先核实数据出域许可、端点与脱敏要求。敏感特征扫描不能保证识别全部秘密。未经确认请保持关闭。
- 常用 API 为 `POST /api/agent/run`，请求体 `{"sim":true,"cases":["SIM_INCREMENT"]}`。确认后向 `POST /api/agent/runs/{原始运行ID}/repair` 提交 `{"sim":true,"case_id":"SIM_INCREMENT","targets":["case","firmware"]}`。使用返回的新 ID 查询下列只读接口。敏感内容不放入 URL。

| 修复任务相对路径，前缀为 `/api/agent/runs/{新ID}` | 用途 |
| --- | --- |
| /stream | SSE 时间线，支持 Last-Event-ID |
| /patches?case=SIM_INCREMENT | 按用例查看尝试、恢复和补丁列表 |
| /patches/{补丁ID} | 查看摘要及最多 8192 字节预览，truncated 表示截断 |
| /patches/{补丁ID}/download | 下载完整原始字节，按 SHA-256 核对 |

## 四、归档、故障和关闭

保留整个数据目录，包括 `agent.db`、SQLite 附属文件和 `diagnostics/`。其中 `baselines/<基线ID>/source/{case,firmware}` 保存复现输入，`patches/<尝试ID>/` 保存清单与补丁，`work/<所有者ID>/` 保存工作副本或待检查现场。以服务账号保护这些目录，禁止把归档根映射为静态目录。补丁按应用根区分，始终从同一基线新建临时副本，分别在 case 和 firmware 目录执行 `git apply --check` 和 `git apply`。仅组合相同尝试的补丁，跨尝试禁止累加。工作台不提供在线应用、自动提交或真机刷写。

| 提示或状态 | 处理 |
| --- | --- |
| BASELINE_REQUIRED / FAILED_SIM_REQUIRED | 从人工入口单选已配置的模拟用例重新采集，保留旧记录 |
| BASELINE_CHANGED / REVIEW_REQUIRED / BASELINE_NOT_REPRODUCED | 核对输入、外部编辑和失败证据，不能把当前源码当作旧基线 |
| RESOURCE_BUSY | 等待合法任务结束。检查是否存在隔离标记，禁止抢锁 |
| ARCHIVE_REVIEW / ARCHIVE_CORRUPT / CLEANUP_REVIEW | 停止新任务，保留唯一副本。核对空间、SQLite、owner、清单和补丁摘要。先备份，再由维护者决定处理方式 |
| SIMULATOR_QUARANTINED | 停用受影响实例并核对进程、资源所有者与健康检查。没有自动解隔离操作，禁止删除锁文件来强行恢复 |

停止新修复可先从授权文件撤去 repair，保留 patch。取消或等待在途任务安全结束，设置 `sim.repair.enabled=false` 并重启。保留 cases 映射时仍可采集模拟器基线。启动时 Web 和 agent run 在各自数据目录对非终态任务做恢复处理，不抢占活跃任务。已进入 review 或 quarantined 的记录要求人工复核，不会在启动时强制清理。检查运行概览和 SQLite 的 repair_jobs、repair_attempts、repair_patches、access_audit。保留历史数据和 `~/.local/state/easytesting/locks/`。如需切回旧版程序，先完整停服备份，新旧版应使用分离的数据目录。旧版没有本次权限保护，不应直接对外提供服务。

## 五、复跑验证

在独立测试环境执行。测试用临时项目、数据库、模拟器和测试身份，不需要外部模型或硬件。完整 T06 Git 验证需要保留项目 Git 基线。

```bash
TESTROOT="$(mktemp -d)"
env -i PATH="$PATH" HOME="$TESTROOT" FPGA_AUTOTEST_WORKSPACE="$TESTROOT/ws" .venv/bin/pytest -q
(
  cd fpga_autotest/web/frontend
  npm ci
  node --test tests/*.mjs
  npm run build
)
```

单独复跑两轮修复可将 pytest 参数改为 `-q -s tests/test_repair.py -k T18`。前端构建会更新仓库内生产资源，请在干净副本执行。
