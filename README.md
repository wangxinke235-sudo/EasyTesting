# FPGA 低功耗固件自动化测试平台 (1650L_1920)

面向 1650L_1920 低功耗 IPU 固件（`LowPower/Kunpeng/1650_V200`，分支 `1650L_1920/main`）的自动化测试平台：
固件构建 → 烧写/回读 → 环境复位 → 用例执行 → 寄存器/日志回读 → 报告与留痕。

默认在**本地固件模拟器**上运行（无需 FPGA 硬件）；同一套用例可通过配置指向真实 Telnet 串口。

## 目录结构

```
fpga_autotest/
├── configs/local.json          # 本地模拟器配置（默认）
├── examples/case_form_sample.md  # 用例表单示例
├── fpga_autotest/
│   ├── cli.py                  # 入口：run / form / sim / build / list
│   ├── framework/
│   │   ├── target_machine.py   # Telnet 目标机（提示符分帧、命令分块发送、日志）
│   │   ├── engine.py           # 用例执行引擎（超时、重试、fail-fast、teardown）
│   │   ├── checks.py           # 结构化检查点（expected / actual / detail）
│   │   ├── report.py           # report.json + report.md
│   │   ├── firmware.py         # 构建 / 校验 / 烧写（sim + FPGA）/ 复位
│   │   ├── form.py             # 用例表单 → 验证方案 + 可执行用例
│   │   └── config.py           # 平台配置
│   ├── cases/                  # 1650L 用例（DFS/TEMP/AMU/PPU/DIDT/ALERT/DPM/PMC/...）
│   └── sim/                    # 本地固件模拟器（telnetlib3 server + 寄存器/内存模型）
├── tests/                      # 框架回归测试（pytest）
└── pyproject.toml
```

## 快速开始

```bash
cd fpga_autotest
uv venv .venv && uv pip install --python .venv/bin/python -e . pytest pytest-asyncio
.venv/bin/python -m fpga_autotest list                 # 列出用例
.venv/bin/python -m fpga_autotest run --sim            # 模拟器上跑全部用例
.venv/bin/python -m fpga_autotest run --sim --cases DVFS_DFS_001 TEMP_INJ_001
.venv/bin/python -m fpga_autotest run --sim --tag dfs  # 按标签筛选
.venv/bin/python -m fpga_autotest sim --port 2323      # 单独启动模拟器
.venv/bin/python -m fpga_autotest build                # 构建 1650L_1920 固件
.venv/bin/python -m pytest -q                          # 框架回归
```

运行产物位于 `runs/<run_id>/`：`run.log`、`report.json`、`report.md`、
`<case>/result.json`、`<case>/targets/*.log`。

## 用例表单 → 验证方案 / 用例执行

`framework/form.py` + `form` / `run --form` 子命令支持只给“用例表单 + 模块说明文档”：

```bash
.venv/bin/python -m fpga_autotest form examples/case_form_sample.md --list
.venv/bin/python -m fpga_autotest form examples/case_form_sample.md \
    --doc 模块说明.md --plan-out plan.md          # 生成 Markdown 验证方案
.venv/bin/python -m fpga_autotest run --sim --form examples/case_form_sample.md
```

支持 `.md`（首个含 `id` 列表头的表格）、`.csv`、`.yaml`/`.yml`、`.json`。
列：`id, module, title, preconditions, steps, commands, expected, tags, timeout`。
`commands` 用 `;` 或换行分隔；每条命令可写 `命令 => 期望`：
`期望` 为普通文本（回复必须包含）、`re:<正则>`（正则匹配）、`not:<文本>`（不得出现）。
带 `commands` 的行生成可执行用例；无 `commands` 的行（人工项）只进入验证方案。
模块说明文档通过 `--doc` 附加到验证方案中。

## 执行引擎选项

`configs/*.json` 的 `case_options` 支持：

- `{"<CASE_NAME>": {"retries": 2}}` 或全局 `{"retries": 1}`：失败/错误/超时后重跑
- `{"fail_fast": true}`：首个非通过用例后停止
- `{"skip_run": true}`（或按用例）：只跑 setup/teardown

每个用例结果写入 `<run_dir>/<case>/result.json`，包含 `attempts` 与 `steps`，
并汇入 `report.json` 和 `report.md` 的步骤日志段。
## 本地固件模拟器

`fpga_autotest/sim` 实现 1650L_1920 固件 shell 子集，输出格式对齐固件源码：

- 提示符 `Huawei LiteOS #`；启动日志含 `Coco task enabled`
- `md` / `mfill`（宽度 1/2/4/8，十六进制长度与数据）
- `init inOs`、`cur_freq`、`temp dumpall|tempall|max_history`、`inj thermal`、`inj alert`
- `amu ctrl|read|set`、`ppu dfx|test tsensorPartEn|pwrModeEn`、`didt cfg`
- `dfs acg3 ...` / `dfs crg ...` / `dfs cppc rw`、`alert ...`、`dpm ...`、`ufs ...`
- `pmc_scan`、`pmc_stat`、`thermal read`、`coco_press`、`x2stream_test`
- `simctl load|info|reset`：模拟烧写/版本回读

地址与拓扑按 `soc/1650L_1920/subsys_addr.h`、`res_comm.c`、`ppu_pcu_t_reg.h`（1650L 段）建模：
8 核（FPGA 默认 profile），PPU ATS 基址 `0x07C00000`，stride `0x10000`，PMC DATA_MEM `0x200000`。

## 固件工作流

`framework/firmware.py`：

1. `build()`：`make -C build DEFCONFIG=1650L_1920_FPGA_defconfig defconfig` + `make -C build -j2`，
   校验 `out/KP920G_IPU.bin`（262144 B，SHA-256）。
   固件构建串行执行（共享 `out/`，禁止并行）。
2. `flash()`：模拟器走 `simctl load` + `simctl info` 回读校验；真实 FPGA 走
   `ftp` 上传 + `firmware.load_command` 串口加载 + `firmware.verify_command`
   回读（占位符 `{remote} {addr} {size} {sha256} {name}`）。
3. `reset()`：优先 `reset_url` HTTP 钩子；否则发 `reboot` 并等待提示符。

## 1650L 固件修改（LowPower 仓库）

本次已提交 `LowPower` commit `f34056c`：

- `app/dvfs/dfs.c`：实现 1650L `PpuDfsCfgCheck`（原为 `TODO` 空分支，导致 `dfs acg3` 恒报 ERR），
  回读 `PPU_T_PPU_CUR_DIV_FREQ_CFG_REG` 与 `PPU_T_IsAcg3DfsDone`，容差 `MIN_FREQ_STEP=25`。
- `app/inject/inject.c`：修复 1650L `AlertInject` 字段错位（`maxPwrAlertSys`/`maxTempAlertSys`
  误用 `coreSveAlertSys` / `maxPwrAlertSys`），与 `PPU_T_AlertThInject` 位定义对齐。

## 用例清单（27 个）

| 模块 | 用例 |
| :--- | :--- |
| DFS/DVFS | `DVFS_DFS_001` 单核调频回读、`DVFS_DFS_002` 状态查询、`DVFS_DFS_003` 全核扫频、`DVFS_CPPC_001` CPPC 读写、`DVFS_CRG_001` CRG 分频 |
| 温度 | `TEMP_READ_001` tempall/dumpall、`TEMP_INJ_001` 固定值注入、`TEMP_INJ_002` 单通道、`TEMP_INJ_003` 随机范围、`TEMP_HIST_001` max_history、`TEMP_TSEN_EN_001` 通道三段使能 |
| AMU/PPU | `AMU_READ_001`、`PPU_DFX_001`、`PPU_PWRMODE_001`、`DIDT_CFG_001` |
| 告警 | `ALERT_CFG_001` 阈值/分频寄存器回读、`ALERT_INJ_001` 注入位回读 |
| 寄存器 | `REG_RW_001` md/mfill 往返 |
| 热/DPM/其他 | `THERMAL_READ_001`、`DPM_INIT_001`、`DPM_SCALE_001`、`UFS_FREQ_001`、`UFS_INVALID_001`、`PMC_STAT_001`、`PMC_SCAN_001`、`COCO_PRESS_001`、`X2STREAM_001` |

每个用例记录结构化检查点（expected/actual/detail），报告含环境信息、结果表和逐检查点明细。

## 已知固件行为（测试已覆盖）

- `inj thermal` 负温度：`tsensor_data_transform` 对补码取反后未做符号扩展（文档记录，用例只校验命令接受）。
- `temp tempall core` 固定循环 48 个 PPU，8 核 profile 下仅 16 个有效传感器，其余槽位读 0.0。
- `thermal read datamem/tsensor`、`pmc_scan dfs`、`dpm sta/dyn pwr|clr` 在 1650L 上为空/TODO 实现，用例按实际行为校验。
- `ufs` 依赖 1650L 不存在的 `PPU_SRAM_Type`/`SRAM_PLL_Type`，模拟器仅校验命令与范围检查。
- `alert state` 在 1650L 下正文被 `#if !PRODUCT_1650L` 屏蔽，无输出。

## 指向真实 FPGA

复制 `configs/local.json` 为 `configs/hw.json`，修改 `targets.ipu.conn.host/port`、
`idle_resp`（同固件提示符）、`send_chunk_size`（串口通常 4~8）、`send_chunk_delay` 与 `sim.autostart=false`，
然后 `python -m fpga_autotest run --config configs/hw.json`。

真实 FPGA 烧写需在配置中补齐：

```json
"ftp": {"host": "10.0.0.1", "user": "ftpuser", "passwd": "p"},
"firmware": {
  "remote_dir": "/home/ftpuser",
  "load_addr": "0x20000000",
  "load_command": "loadfile {remote} {addr}",
  "verify_command": "md {addr}",
  "verify_expect": "<镜像 SHA-256 前缀>",
  "load_timeout": 120
}
```
