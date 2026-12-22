# 本地固件模拟器

`fpga_autotest/sim` 提供一个可配置的固件 shell 模拟器，用于无硬件环境下离线回归。
命令输出格式对齐目标固件源码；地址拓扑与寄存器模型由本地知识库/配置决定，不写死在框架里。

## 启动

```bash
uv run fpga-autotest sim --port 2323
```

或由 `run --sim` / `sim.autostart=true` 自动启动并重定向 target 连接。

## 支持的 shell 子集

- 提示符可配置（`targets.<name>.idle_resp`）；启动日志包含固定 banner
- `md` / `mfill`（宽度 1/2/4/8，十六进制长度与数据）
- 固件业务命令：频率/温度/功耗/告警/DFX/PMC 等控制在模拟器中按子命令路由
- `simctl load|info|reset`：模拟烧写、版本回读、复位状态

具体支持的命令以 `fpga_autotest/sim/server.py` 的 `_cmd_*` 路由为准；新增项目命令可在
`FirmwareSim` 中扩展，或在真实硬件上运行。

## 地址与拓扑

地址映射由 `SimState`（`fpga_autotest/sim/state.py`）与本地知识库共同描述：

- 核数、基址、stride、外设块均由配置/模型定义
- 项目相关的地址符号、寄存器定义、位域说明放在 `workspace/projects/<project>/knowledge/`
- 模拟器只实现被测命令所需的最小寄存器/内存行为

## 模拟器特有命令

| 命令 | 说明 |
| :--- | :--- |
| `simctl load <path> <size> <sha256>` | 模拟烧写，返回 `OK` |
| `simctl info` | 返回 `loaded: <path> size=<n> sha256=<hex>` |
| `simctl reset` | 复位模拟器状态 |

## 已知固件行为

用例应断言固件的真实行为（含已知缺陷/空实现），而不是理想行为。项目相关的已知行为记录在
本地知识库 `workspace/projects/<project>/knowledge/docs/` 中，由 Agent 诊断时检索；用例按实际情况校验并在
检查点 `detail` 中注明。

## 固件缺陷注入（faults）

用于模拟“固件写错”场景：`sim.faults` 或运行接口 `faults` 参数对 PPU 寄存器回读做字段级篡改，
命令行（`dfs ...`/`cur_freq`）行为保持正常，从而让用例失败指向固件缺陷而非用例或环境问题。

| kind | 参数 | 效果 |
| :--- | :--- | :--- |
| `read_value` | `offset`, `value` | 该寄存器永远读回 `value` |
| `bit_clear` | `offset`, `bit` | 该状态位永远为 0（固件漏置位） |
| `bit_set` | `offset`, `bit` | 该状态位卡在 1 |
| `field_stuck` | `offset`, `mask`, `value` | 位域永远读回 `value`（旧值/未更新） |

示例（`PPU_T_PPU_CUR_DIV_FREQ_CFG_REG` 的 `freq_cfg` 位域恒为旧值 1600）：

```json
"sim": {
  "autostart": true,
  "faults": [
    {"kind": "field_stuck", "offset": "0x3300", "mask": "0xfff", "value": "1600"}
  ]
}
```

Web 触发：`POST /api/agent/run {"cases":["FW_BUG_001"],"sim":true,"faults":[...]}`，
运行记录 `meta.faults` 会保存注入项并在工作台标题区显示“固件故障注入”。
