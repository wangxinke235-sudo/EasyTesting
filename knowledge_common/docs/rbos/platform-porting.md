# 平台适配与 Hi1650Lite 现状

RBOS 设计为平台差异集中在 `plat/hisilicon/<plat>/`：顶层 `boot`/`boot_el1`/`rt_*`/`drivers`/`lib`/`services`/`tc_common` 可跨芯片复用，新芯片主要补齐平台目录与构建接线。

## 新增平台：目录与文件清单

以 `plat/hisilicon/hi1650_v200/` 为参照，至少需要：

| 文件/目录 | 作用 |
|---|---|
| `platform.mk` | 平台开关（`ARM_ARCH_MAJOR/MINOR`、`TOTEM_ARCH_VERSION`、`ENABLE_RME`、`ENABLE_FPGA_PLAT`/`ENABLE_ESL_PLAT`、`MULTI_CHIP`、`GIC_ARCH_*`、`LOAD_IMAGE_V2`、`ENABLE_SMMU`、`ENABLE_UB`、`RBOS_USER_MODE` 等）、`PLAT_INCLUDES`、各镜像 `*_SOURCES`（`BOOT_SOURCES`/`BOOT_EL1_SOURCES`/`RT_EL3_SOURCES`/`RT_NS_EL1_SOURCES`/`RT_NS_EL2_SOURCES`/`RT_S_EL1_SOURCES`）、引入 `lib/xlat_tables_v2/xlat_tables.mk`、`lib/shell/shell.mk`、`lib/interrupt/interrupt.mk`、`drivers/plat_drv.mk`、`testcase/plat_testcase.mk`、`tc_common/tc_common.mk`、`HISI_GIC_SOURCES` 等 |
| `include/platform_def.h` | 内存布局（BOOT/BOOT_EL1/RT_EL3/RT_NS_EL2/RT_NS_EL1/RT_S_EL1 基址与 limit、shell 缓冲区大小）、`PLAT_SHELL_TIPS`、核数推导（`PLATFORM_CORE_COUNT` 等）、MPIDR 字段与 `MPIDR_FORMAT`、启动/就绪标志、PSCI/电源域参数 |
| `include/hw_memmap.h` | 硬件地址与拓扑开关：`CPU_CORE_MASK`（1/2/4/7/8/9/10/11/12/14/16 核模式及定制掩码）、`CPU_SOCKET_MASK`（socket0..3 组合）、cluster/totem/socket 数量、die/PPU/内存映射等 |
| `<plat>_def.h`、`include/hw_*.h` | 平台寄存器/常量/接口定义（按芯片外设裁剪） |
| `<plat>_boot_el1_mem_params_desc.c` | `LOAD_IMAGE_V2=1` 的镜像描述符：各镜像 `image_base`/`image_max_size`、`ep_info`（入口、EL、`EP_FIRST_EXE`）、`next_handoff_image_id` |
| `<plat>_boot_setup.c`、`<plat>_boot_el1_setup.c`、`<plat>_image_load.c` | 各启动阶段平台初始化与镜像加载钩子 |
| `<plat>_rt_el3_setup.c`、`<plat>_pm.c`、`<plat>_power_switch.c` | EL3 初始化、PSCI 电源管理、CPU 上下电 |
| `<plat>_rt_ns_el1_setup.c`、`<plat>_rt_ns_el2_setup.c`、`<plat>_stdlib.c` | NS EL1/EL2 平台初始化、标准库/内存分配适配 |
| `<plat>_gic.c`、`include/plat_gic_api.h`、`<plat>_topology.c`、`<plat>_drv.c`、`<plat>_scmi.c/.h`、`<plat>_private.h` | 中断控制器（提供 `plat_send_sgi_to_cpu` 等）、拓扑（核/簇/MPIDR→core id 映射）、驱动入口、SCMI、内部声明 |
| `aarch64/*.S`、`aarch64/*.c` | 启动辅助汇编（如 `boot_threadmill.S`/`helpers.S`/`boot_threadmill_accessory.c`） |
| `drivers/plat_drv.mk`、`drivers/<模块>/` | 平台专用外设驱动（电源/温度/时钟/互连/内存控制器等）与编译清单 |
| `testcase/plat_testcase.mk`、`testcase/**` | 平台专用测试命令/用例（链接进 shell 符号表） |
| `rt_s_el1/` | 安全侧平台文件（`SPD=spd` 时使用） |
| 核库 | `<ARCH>` 对应 `include/drivers/cpus/<core>/` 与 `lib/cpus/aarch64/<core>.S`，并在 `PLAT_INCLUDES` 与各 `*_SOURCES` 中引用 |

公共依赖：`plat/hisilicon/common/`（平台公共代码）、`drivers/hisilicon/gic/v4`、`drivers/hisilicon/gits/v4`、`drivers/arm/pmu`、`lib/shell`、`lib/interrupt`、`tc_common` 等。

## 关键配置项（`platform.mk` / `platform_def.h`）

- `ARM_ARCH_MAJOR/MINOR`、`TOTEM_ARCH_VERSION`：指令集架构与片上互连/拓扑版本，决定编入的汇编与驱动分支。
- `ENABLE_RME`：RME 模式；`ENABLE_RME=1` 时 Makefile 强制要求 `SEPARATE_CODE_AND_RODATA=1`，并启用 RMM 相关路径（SPD 仅允许 `spmd`）。
- `ENABLE_FPGA_PLAT` / `ENABLE_ESL_PLAT`：平台场景切换，会影响内存基址/容量（如 `hi1650` 的 `PLAT_QB_BOOT_MEM_BASE` 在 FPGA 下为 `0x10000000`）与 DDR/UB 容量配置；新增平台要明确原型验证目标场景。
- `MULTI_CHIP`：多 die/多 socket 支持开关；多 socket 时结合 `CPU_SOCKET_MASK` 与 socket 域 MPIDR。
- `GIC_ARCH_MAJOR/MINOR`、`ENABLE_GICV4_LPI`、`ENABLE_GICV4_VIRTUAL`：GIC 版本与 GITS/LPI 支持，需与 GIC 驱动和 `PLAT_GITS_*` 参数一致。
- `LOAD_IMAGE_V2=1`：使用 `*_boot_el1_mem_params_desc.c` 描述符加载；新增平台务必核对 descriptor 中的入口、权限、大小与交接链。
- `ENABLE_SMMU`、`ENABLE_UB`、`ENABLE_UB_MEM`、`ubmem_mode`、`ENABLE_PA`、`RBOS_USER_MODE` 等：外设/UB 内存/运行模式开关，按首版芯片硬件能力裁剪。
- `PLAT_SHELL_TIPS`：shell 提示符，需与 `fpga_autotest` 的 RBOS prompt 对齐（默认适配写死 `hi1650->`，其他平台需同步修改/覆盖）。
- 拓扑：`PLATFORM_SOCKET_COUNT`、`PLATFORM_TOTEM_COUNT`、`PLATFORM_CLUSTER_COUNT`、`PLATFORM_CORE_COUNT_PER_CLUSTER` 来自 `hw_memmap.h` 的当前配置模式；`PLATFORM_CORE_COUNT = SOCKET * CLUSTER * CORE_PER_CLUSTER`，`PLATFORM_CORE_COUNT_PER_TOTEM = PER_CLUSTER*CLUSTER/TOTEM`，`PLATFORM_CORE_COUNT_PER_SOCKET = PER_CHIP`。`CPU_CORE_MASK` 有多套（1/2/4/7/8/9/10/11/12/14/16 核与 4 核定制掩码等），实际核数以所选掩码分支为准，不在文档中写死。
- MPIDR：`THREAD_ID_SHIFT=AFF0`、`CORE_ID_SHIFT=AFF1`、`CLUSTER_ID_SHIFT=AFF2`、`DIE_ID_SHIFT=AFF3`、`SKT_ID_SHIFT=35`，`MPIDR_FORMAT(socket, die, cluster, core, thread)` 构造；`plat_my_core_pos()`/topology 映射必须与 `hw_memmap.h` 和硬件实际 MPIDR 一致。`fpga_autotest` 的 `rbos_op_send`/`rbos_wake_up_all_core` 以 `phy_core_num*2-1` 为线程号上界（每物理核 2 线程），改核数/线程拓扑时需核对。

## Hi1650 家族配置矩阵

| 平台 | `ARM_ARCH` | 核库 | `ENABLE_RME` | `MULTI_CHIP` | `ENABLE_FPGA_PLAT` | `ENABLE_ESL_PLAT` | `RT_EL3_BIG_SIZE` | `PLAT_SHELL_TIPS` |
|---|---|---|---|---|---|---|---|---|
| `hi1650` | 8.7 | linxcore_930 | 1 | 1 | 1 | 0 | 1 | `hi1650->` |
| `hi1650_es_n7` | 8.7 | linxcore_930 | 0 | 0 | 0 | 0 | 0 | `hi1650_es_n7->` |
| `hi1650_v110` | 8.7 | linxcore_930 | 0 | 0 | 0 | 0 | 0 | `hi1650_v110->` |
| `hi1650_v170` | 8.7 | linxcore_930_v170 | 1 | 1 | 1 | 0 | 1 | `hi1650_v170->` |
| `hi1650_v190` | 8.7 | linxcore_930_v190 | 0 | 0 | 0 | 0 | 0 | `hi1650_v190->` |
| `hi1650_v200` | 8.7 | linxcore_950 | 0 | 0 | 0 | 0 | 0 | `hi1650_v200->` |

共同项：`TOTEM_ARCH_VERSION=3`、`GIC_ARCH_MAJOR=4`、`GIC_ARCH_MINOR=1`、`LOAD_IMAGE_V2=1`、`COLD_BOOT_SINGLE_CPU=1`、`HW_ASSISTED_COHERENCY=1`、`ENABLE_LSE_ATOMIC=1`、`ENABLE_LMBENCH=1`、`ENABLE_TRACE_PLAT=1`、`ENABLE_SYS_REG_TRACE_FOR_NS=1`、`ENABLE_SMMU=0`、`ENABLE_DTS_LINUX=0`、`MEM_MALLOC_VERSION=2`、`PLAT_XLAT_TABLES_DYNAMIC=1`。
- `hi1650`/`hi1650_v170`：`ENABLE_RME=1` + `SEPARATE_CODE_AND_RODATA=1`、`ENABLE_MPAM=1`、`ENABLE_GICV4_LPI=1`、`ENABLE_GICV4_VIRTUAL=1`、`ENABLE_AUTOCASE=0`。
- `hi1650_v200`：`ENABLE_GQM=1`、`ENABLE_PA=1`、`ENABLE_PCIE=0`、`ENABLE_UB=1`、`ENABLE_UB_MEM=0`、`ubmem_mode=2`、`RBOS_USER_MODE=2`、`ENABLE_MPAM=0`；唯一使用 `linxcore_950` 的平台（`PLAT_INCLUDES` 加 `-Iinclude/drivers/cpus/linxcore_950/`，各镜像 `SOURCES` 加 `lib/cpus/aarch64/linxcore_950.S`），`platform.mk` 另引入 `drivers/nimbusV7/nimbus_drv.mk`。
- `hi1650_v190`/`hi1650_v200`：`ENABLE_RME=0`、`SEPARATE_CODE_AND_RODATA=0`。

## Hi1650Lite / KP950Lite 适配现状与步骤

### 现状

- `rbos_v2` 无 `hi1650Lite`/`hi1650LiteV100`/`KP950`/`KP950Lite`/`950Lite` 平台目录或字符串；`build_rbos_ns.sh`、`build_rbos_sec.sh`、`build_emu2st.sh` 菜单无 Lite 项；`build_all.sh` 的 `MERGE_CHIPS` 无 Lite。
- 命名对应关系（用于对齐项目）：`KP950` ↔ `Hi1650`（V100，`plat/hisilicon/hi1650`，linxcore_930）；`KP950Lite`/鲲鹏950Lite ↔ Hi1650Lite V100 / 1650L（16 核，linxcore_950）。`hi1650` 不是 Lite，不能直接替代。
- 可复用：`plat/hisilicon/common/`、通用 `drivers/`/`lib/`/`services/`/`tc_common/`、`linxcore_950` 核库（`hi1650_v200` 已使用）、v1/v2 shell 与 `set_amu_state`/`plat_send_sgi_to_cpu` 等通用测试接口（需平台实现相应 GIC/AMU 支持）。
- 必须重做：平台目录、`platform_def.h` 内存布局与 `hw_memmap.h` 地址/核拓扑、电源管理（1650L 与 V200 的外设拓扑不同，PPU/PCU/中断/内存布局不能照搬 v200）、GIC/SCMI/时钟/互连驱动、testcase、`PLAT_SHELL_TIPS`、构建菜单与 `fpga_autotest` 加载地址/提示符。

### 适配 checklist

1. **明确硬件基线**：核数、线程数、cluster/totem/socket、die 拓扑、PPU/PCU/时钟/GIC/内存映射、目标场景（FPGA/ESL/ASIC）；据此确定 `hw_memmap.h` 配置掩码与 `platform_def.h` 地址。不要复用 `hi1650_v200` 的地址/拓扑作为默认值。
2. **创建平台目录**：`plat/hisilicon/hi1650Lite.../`（命名与产品约定一致），从 v200 骨架复制 `platform.mk`、`include/platform_def.h`、`include/hw_memmap.h`、`<plat>_def.h`、mem params descriptor、setup/image_load/pm/power_switch/gic/topology/scmi/drv/stdlib、`drivers/plat_drv.mk`、`testcase/plat_testcase.mk`、`aarch64/`、`rt_s_el1/`。引用 `linxcore_950` 核库（include 路径 + `lib/cpus/aarch64/linxcore_950.S`）。
3. **裁剪配置**：按 Lite 硬件设置 `ARM_ARCH`、`TOTEM_ARCH_VERSION`、`ENABLE_RME`（无 RME 则 0 + `SEPARATE_CODE_AND_RODATA=0`）、`MULTI_CHIP`、`ENABLE_FPGA_PLAT`/`ENABLE_ESL_PLAT`、`GIC_ARCH_*`、`ENABLE_SMMU`、`ENABLE_UB`/`ubmem_mode`/`RBOS_USER_MODE` 等；确认 `LOAD_IMAGE_V2=1` descriptor 的镜像基址/大小与 `platform_def.h` 一致。
4. **补齐驱动与测试**：实现平台 GIC（`plat_send_sgi_to_cpu`）、PSCI/电源域、SCMI/时钟、topology/MPIDR 映射；移植所需低功耗/AMU/中断测试命令到 `testcase/`，确认 `set_amu_state` 的 SMC 路径（`PRIVATE_AMU_SVC_SWITCH=0xC700000E`）在目标平台可用。
5. **构建验证**：确保 `aarch64-none-elf-` 工具链存在；执行 `./build_rbos_ns.sh <plat>`（应产出 `boot.bin`、`boot_el1.bin`、`rt_el3.bin`、`rt_ns_el1.bin`）与 `./build_rbos_sec.sh <plat>`（额外 `rt_s_el1.bin`、`rt_ns_el2.bin`）；按需在 `build_rbos_ns.sh`/`build_rbos_sec.sh` 菜单增加分支（merge/md5/generic，参照 Hi1650 家族）；若需批量打包，在 `build_all.sh` 中确认排除/包含与 `MERGE_CHIPS`；若 `merge_bin.sh` 需要全 8 段产物，先确认 `tmplate_data.bin`/`rbos_config.bin` 等存在，否则脚本会静默 `exit 0`。
6. **启动与交互验证**：按 `platform_def.h` 地址表用 UEFI Shell `provision` 加载镜像 + `flushcache` + `startubos`；确认打印的 `PLAT_SHELL_TIPS` 与预期一致；验证 `showaddr`、`showsym set_amu_state`、`send`/`sends`、`plat_send_sgi_to_cpu` 等命令；确认从核唤醒/AMU 用例可跑通。
7. **接入 `fpga_autotest`**：更新 `swarmtest/cases/iautos_compat.py` 中 RBOS prompt 映射（当前固定 `hi1650->`）或环境提示符，使其等于该平台 `PLAT_SHELL_TIPS`；更新 `start_os(ApOsType.RBOS)` 的 provision 文件名/地址/flushcache 范围；在项目知识库记录平台专属地址/提示符/用例前置条件。
