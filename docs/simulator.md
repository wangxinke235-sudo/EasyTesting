# 本地固件模拟器

`fpga_autotest/sim` 实现 1650L_1920 固件 shell 子集，输出格式对齐固件源码，用于离线回归。

## 启动

```bash
.venv/bin/python -m fpga_autotest sim --port 2323
```

或由 `run --sim` / `sim.autostart=true` 自动启动并重定向 target 连接。

## 支持的 shell 子集

- 提示符 `Huawei LiteOS #`；启动日志含 `Coco task enabled`
- `md` / `mfill`（宽度 1/2/4/8，十六进制长度与数据）
- `init inOs`、`cur_freq`、`temp dumpall|tempall|max_history`、`inj thermal`、`inj alert`
- `amu ctrl|read|set`、`ppu dfx|test tsensorPartEn|pwrModeEn`、`didt cfg`
- `dfs acg3 ...` / `dfs crg ...` / `dfs cppc rw`、`alert ...`、`dpm ...`、`ufs ...`
- `pmc_scan`、`pmc_stat`、`thermal read`、`coco_press`、`x2stream_test`
- `simctl load|info|reset`：模拟烧写/版本回读

## 地址与拓扑

按 `soc/1650L_1920/subsys_addr.h`、`res_comm.c`、`ppu_pcu_t_reg.h`（1650L 段）建模：

- 8 核（FPGA 默认 profile）
- PPU ATS 基址 `0x07C00000`，stride `0x10000`
- PMC DATA_MEM `0x200000`
- PMC 寄存器：`PMC_CPU_BASE = CPUDIE0_CFGBUS + 0x06000000 + 0x400000`，PMC 寄存器块 `PMC_CPU_BASE + 0x01000000`

## 模拟器特有命令

| 命令 | 说明 |
| :--- | :--- |
| `simctl load <path> <size> <sha256>` | 模拟烧写，返回 `OK` |
| `simctl info` | 返回 `loaded: <path> size=<n> sha256=<hex>` |
| `simctl reset` | 复位模拟器状态 |

## 已知固件行为（测试已覆盖）

- `inj thermal` 负温度：`tsensor_data_transform` 对补码取反后未做符号扩展（文档记录，用例只校验命令接受）。
- `temp tempall core` 固定循环 48 个 PPU，8 核 profile 下仅 16 个有效传感器，其余槽位读 0.0。
- `thermal read datamem/tsensor`、`pmc_scan dfs`、`dpm sta/dyn pwr|clr` 在 1650L 上为空/TODO 实现，用例按实际行为校验。
- `ufs` 依赖 1650L 不存在的 `PPU_SRAM_Type`/`SRAM_PLL_Type`，模拟器仅校验命令与范围检查。
- `alert state` 在 1650L 下正文被 `#if !PRODUCT_1650L` 屏蔽，无输出。
