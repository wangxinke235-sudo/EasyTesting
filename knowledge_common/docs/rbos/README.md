# RBOS（QuickBoot Firmware）

RBOS v2 是面向通用处理器芯片验证/开发的 QuickBoot 固件，结构类似 ARM Trusted Firmware（ATF）：集成镜像加载代码与交互式 shell，各芯片项目主要在 `plat/` 下做平台适配。原型验证阶段常用于替代完整 OS 启动流程，直接通过 shell 做 CPU/SMU/互连/低功耗/AMU 等寄存器与核间控制测试。

代码仓库：`rbos_v2/`（与 `fpga_autotest/` 同级）。

## 目录结构

```
rbos_v2/
├── boot/            BOOT 镜像（一级加载，负责加载 BOOT_EL1）
├── boot_el1/        BOOT_EL1 镜像（解析 image descriptor，加载后续镜像并交接）
├── rt_el3/          EL3 runtime（PSCI、异常/中断、安全世界切换）
├── rt_ns_el2/       Non-Secure EL2 runtime（SPD=spd 安全构建时使用）
├── rt_ns_el1/       Non-Secure EL1 runtime（主/从核 shell，用例交互主体）
├── rt_s_el1/        Secure EL1 runtime（SPD=spd 安全构建时使用）
├── plat/hisilicon/  平台适配目录（42 个芯片/产品平台 + common/ 共享代码）
├── drivers/         通用外设驱动（GIC、PMU、GITS、SMMU 等）
├── lib/             通用库（含 shell v1/v2、xlat、interrupt 等）
├── services/        SPD 服务（services/spd/）
├── tc_common/       跨平台测试用例公共代码
├── include/         公共头文件与平台接口
├── scripts/         构建辅助工具（符号表、镜像转换等）
├── Makefile         顶层构建入口（PLAT=<平台> DEBUG=1 <镜像>）
├── build_rbos.sh    构建主菜单
└── build_*.sh       非安全/安全/批量/EMU2ST 构建脚本
```

平台目录示例（`plat/hisilicon/hi1650_v200/`）：`platform.mk`、`include/platform_def.h`、`include/hw_memmap.h`、`hi1650_v200_def.h`、`hi1650_v200_boot_el1_mem_params_desc.c`、各阶段 setup（boot/boot_el1/rt_el3/rt_ns_el1/rt_ns_el2）、`aic/gic/pm/scmi/topology/image_load/private` 等源文件、`drivers/plat_drv.mk`、`testcase/plat_testcase.mk`、`aarch64/*.S`。新增平台复用同一套骨架，细节见 [平台适配与 Hi1650Lite 现状](platform-porting.md)。

## 最短使用链路

1. 准备交叉工具链 `aarch64-none-elf-`（构建脚本已导出 `CROSS_COMPILE`）。
2. 构建：
   - 非安全（常用）：`./build_rbos_ns.sh hi1650_v200`，或直接 `make PLAT=hi1650_v200 DEBUG=1 boot` 等逐镜像构建（参数见 [构建、镜像与合并](build-and-artifacts.md)）。
   - 安全（含 Secure-Runtime）：`./build_rbos_sec.sh hi1650_v200`，或 `make PLAT=<plat> DEBUG=1 SPD=spd all`。
3. 产物位于 `build/<plat>/debug/`，核心镜像：`boot.bin`、`boot_el1.bin`、`rt_el3.bin`、`rt_ns_el2.bin`、`rt_ns_el1.bin`、`rt_s_el1.bin`；合并镜像脚本可生成 `rbos.bin`。
4. 通过 UEFI Shell 的 `provision` 把各镜像加载到约定内存地址、`flushcache`，再 `startubos` 启动；启动完成后进入 RBOS shell，提示符由平台 `PLAT_SHELL_TIPS` 决定（如 `hi1650->`、`hi1650_v200->`）。
5. 在 shell 下发函数调用、核间命令、寄存器读写等测试指令（详见 [启动流程与 Shell 使用](boot-and-shell.md)）。

`fpga_autotest` 已封装 RBOS 适配：`swarmtest/cases/iautos_compat.py` 中 `ApOsType.RBOS`、`start_os(ApOsType.RBOS)`、`uefi2rbos()` 以及 `send`/`sends`/AMU/唤醒全核等 helper 可直接复用，见 [启动流程与 Shell 使用](boot-and-shell.md)。

## Hi1650 家族支持现状

| 平台目录 | 对应产品/用途 | 核库 | RME | FPGA 配置 | `PLAT_SHELL_TIPS` |
|---|---|---|---|---|---|
| `hi1650` | Hi1650（KP950 命名对应） | linxcore_930 | 1 | 是 | `hi1650->` |
| `hi1650_es_n7` | Hi1650 ES | linxcore_930 | 0 | 否 | `hi1650_es_n7->` |
| `hi1650_v110` | Hi1650 V110 | linxcore_930 | 0 | 否 | `hi1650_v110->` |
| `hi1650_v170` | Hi1650 V170 | linxcore_930_v170 | 1 | 是 | `hi1650_v170->` |
| `hi1650_v190` | Hi1650 V190 | linxcore_930_v190 | 0 | 否 | `hi1650_v190->` |
| `hi1650_v200` | Hi1650 V200 | linxcore_950 | 0 | 否 | `hi1650_v200->` |

- Hi1650 家族共同：`ARM_ARCH=8.7`、`TOTEM_ARCH_VERSION=3`、`GIC_ARCH_MAJOR=4`、`GIC_ARCH_MINOR=1`、`LOAD_IMAGE_V2=1`、`COLD_BOOT_SINGLE_CPU=1`、`HW_ASSISTED_COHERENCY=1`、`ENABLE_LSE_ATOMIC=1`、`ENABLE_LMBENCH=1`、`ENABLE_TRACE_PLAT=1`、`ENABLE_SYS_REG_TRACE_FOR_NS=1`、`ENABLE_SMMU=0`、`ENABLE_DTS_LINUX=0`、`MEM_MALLOC_VERSION=2`、`PLAT_XLAT_TABLES_DYNAMIC=1`。
- `hi1650`/`hi1650_v170`（RME=1）：`ENABLE_RME=1` + `SEPARATE_CODE_AND_RODATA=1`（Makefile 硬约束）、`ENABLE_MPAM=1`、`RT_EL3_BIG_SIZE=1`（`RT_EL3_BASE=0x44000000`）、`ENABLE_GICV4_LPI=1`、`ENABLE_GICV4_VIRTUAL=1`、`ENABLE_AUTOCASE=0`。
- `hi1650_v200`：`ENABLE_GQM=1`、`ENABLE_PA=1`、`ENABLE_UB=1`、`ENABLE_UB_MEM=0`、`ubmem_mode=2`、`RBOS_USER_MODE=2`、`ENABLE_MPAM=0`、`ENABLE_PCIE=0`；是唯一引用 `linxcore_950` 核库的平台（`include/drivers/cpus/linxcore_950/` + `lib/cpus/aarch64/linxcore_950.S`）。
- `hi1650_v190`/`hi1650_v200`：`ENABLE_RME=0`、`SEPARATE_CODE_AND_RODATA=0`。

### Hi1650Lite / KP950Lite：尚未适配

- `rbos_v2` 全仓与 git 历史中不存在 `hi1650Lite*`、`KP950*`、`950Lite` 平台目录或命名；`build_rbos_ns.sh` / `build_rbos_sec.sh` / `build_emu2st.sh` 菜单、`build_all.sh` 的 `MERGE_CHIPS` 均无 Lite 选项。
- `hi1650`（对应 KP950 命名、linxcore_930）不等于 Hi1650Lite/1650L；不能把 `hi1650` 或 `hi1650_v200` 的镜像/驱动直接用于 Hi1650Lite 板卡。
- 可复用资产：`linxcore_950` 核库（Hi1650Lite 使用的核）、`plat/hisilicon/common/`、通用驱动与 shell；必须新建平台目录并补齐拓扑/地址/PPU/PCU/中断/GIC/SCMI/testcase 等适配。具体差距与 checklist 见 [平台适配与 Hi1650Lite 现状](platform-porting.md)。

## 文档索引

- [构建、镜像与合并](build-and-artifacts.md)：构建脚本与 make 目标、非安全/安全差异、产物与地址、merge 脚本、EMU2ST、注意事项。
- [启动流程与 Shell 使用](boot-and-shell.md)：boot → boot_el1 → rt_el3 → rt_s_el1/rt_ns_el2/rt_ns_el1 链路、v1/v2 shell 机制与命令、常用函数符号、内存布局、`fpga_autotest` 集成。
- [平台适配与 Hi1650Lite 现状](platform-porting.md)：新增平台文件清单、关键配置项、Hi1650 家族配置矩阵、Hi1650Lite 适配差距与接入步骤。
