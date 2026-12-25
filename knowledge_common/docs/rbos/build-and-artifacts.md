# 构建、镜像与合并

## 顶层 Makefile

- 镜像目标（`MAKE_QB`）：`boot`、`boot_el1`、`rt_el3`、`rt_ns_el2`、`rt_ns_el1`、`rt_s_el1`。`all` 构建当前平台/开关下所有 `NEED_*=yes` 的镜像。
- 常用变量：`PLAT=<plat>`（未指定时默认 `DEFAULT_PLAT=hi1636`）、`DEBUG=1`（产物目录 `build/<plat>/debug`；`DEBUG=0` 为 `release`）、`SPD=spd`（启用 Secure-Runtime 与 SPD）、`CTX_INCLUDE_EL2_REGS=0`（非安全 1650 构建脚本固定传 0）、`EMU2ST=1`（EMU2ST 转换专用）、`ENABLE_RME=1`（要求同时 `SEPARATE_CODE_AND_RODATA=1`）。
- 输出目录：`build/<plat>/debug/`，镜像为 `<目标名>.bin`（如 `rt_ns_el1.bin`），并保留 `.dump`（构建 EMU2ST 时用于定位 `<emu2st>` 入口）。
- `rt_ns_el1`、`rt_s_el1` 链接时依赖 `makeSymTbl.tcl` + `sort_sym.pl` 生成 `outsym.c` 符号表；shell 的函数/变量符号调用、`showsym` 依赖该表。
- shell 版本：`make_helpers/defaults.mk` 中 `SHLL_VERSION := 1`（默认）；改 2 启用 v2 shell。当前仅 `plat/hisilicon/hi1636/platform.mk` 显式设为 1，Hi1650 家族未覆盖，默认均为 v1。机制与差异见 [启动流程与 Shell 使用](boot-and-shell.md)。

### 直接 make 示例

```bash
export CROSS_COMPILE=aarch64-none-elf-

# 非安全：逐镜像
make PLAT=hi1650_v200 DEBUG=1 boot CTX_INCLUDE_EL2_REGS=0
make PLAT=hi1650_v200 DEBUG=1 boot_el1 CTX_INCLUDE_EL2_REGS=0
make PLAT=hi1650_v200 DEBUG=1 rt_el3 CTX_INCLUDE_EL2_REGS=0
make PLAT=hi1650_v200 DEBUG=1 rt_ns_el1 CTX_INCLUDE_EL2_REGS=0

# 安全：一次构建全部
make PLAT=hi1650_v200 DEBUG=1 SPD=spd all
```

## 构建脚本

### `build_rbos.sh`（主菜单）

| 菜单 | 动作 |
|---|---|
| `a` | `./build_rbos_ns.sh`（无 Secure-Runtime） |
| `b` | `./build_rbos_sec.sh`（有 Secure-Runtime） |
| `c` | `./build_all.sh`（批量构建打包） |
| `f` | `./build_emu2st.sh`（EMU2ST 转换） |
| `q` | 退出 |

### `build_rbos_ns.sh`（非安全）

- 导出 `CROSS_COMPILE=aarch64-none-elf-`、`LC_ALL=C`。
- `./build_rbos_ns.sh <chip>`：`make realclean CTX_INCLUDE_EL2_REGS=0`，再依次 `make PLAT=<chip> DEBUG=1 boot|boot_el1|rt_el3|rt_ns_el1 CTX_INCLUDE_EL2_REGS=0`。
- `./build_rbos_ns.sh <chip> <image>`：`make realclean CTX_INCLUDE_EL2_REGS=0`，再 `make PLAT=<chip> DEBUG=1 <image> CTX_INCLUDE_EL2_REGS=0`。`set -e` 下 make 失败即退出。
- 交互模式额外动作：`build_merge_bin`（generic + `cd build/<chip>/debug && cp ../../../merge_bin.sh ./ && sh merge_bin.sh`）、`build_md5sum`（generic + `find ./ -name *.bin | xargs md5sum`）。
- Hi1650 家族菜单项：`r) hi1650`（merge）；`u) hi1650_v200`（md5）；`bb) hi1650_es_n7`（md5）；`cc) hi1650_v110`（generic）；`ee) hi1650_v170`（merge）；`gg) hi1650_v190`（md5）。无 Lite 项。

### `build_rbos_sec.sh`（Secure-Runtime）

- 导出 `CROSS_COMPILE=aarch64-none-elf-`、`LC_ALL=C`。
- `./build_rbos_sec.sh <chip>`：`make realclean SPD=spd`，再 `make PLAT=<chip> DEBUG=1 SPD=spd all`。
- `./build_rbos_sec.sh <chip> <image>`：`make realclean SPD=spd`，再 `make PLAT=<chip> DEBUG=1 SPD=spd <image>`。
- Hi1650 家族菜单项与 ns 脚本一致（`r/u/bb/cc/ee/gg`），同样无 Lite 项。
- `SPD=spd` 效果：包含 `services/spd/spd.mk`，定义 `SPD_spd`，向 `rt_el3` 加入 `SPD_SOURCES`，设置 `NEED_RT_S_EL1=yes`，使 `all` 额外构建 `rt_s_el1.bin`；平台 `platform_def.h` 中 `#ifdef SPD_spd` 的 `RT_S_EL1_BASE`（如 v200 为 `0x58000000`）与 EL2 路径随之生效。`rt_ns_el2` 源列表在平台 `platform.mk` 中无条件定义，目标存在；`all` 会按 `NEED_RT_NS_EL2=yes` 一并构建。

### `build_all.sh`（批量）

- 依赖 `zip` 命令，缺失直接退出；`set -e`、`set -o pipefail`；日志写到 `tag_build/tag_build.txt`，启动时清空 `tag_build/`。
- 遍历 `plat/hisilicon/*`：排除 `hisilicon`、`common`、`hi1230/1231/1260/1280/1290/1383`、`hi1620*`、`hi1823`、`hi1880`、`hi1911`、`hi1951`、`hi1951_pg2`、`hi1951Lite`、`hi1980/1981/1982`、`hi8310`、`sd5858/6187/6188/7601`、`solomon`、`tiramisu`。**排除列表里的 Hi1650 家族、hi163x、hi1952、david 等条目是注释状态**，因此默认会参与批量构建；任何平台构建失败即整体终止。
- 每个平台先非安全（`realclean` + 4 个镜像，检查 `boot/boot_el1/rt_el3/rt_ns_el1.bin`）再安全（`realclean SPD=spd` + `all`，检查增加 `rt_s_el1.bin`）；成功的 bin 复制到 `tag_build/<chip>/nssec/`、`tag_build/<chip>/sec/`，并尝试打包 `tag_build/<chip>.zip`（zip 失败只告警继续）。
- `MERGE_CHIPS` 内的平台在非安全构建通过后自动执行 `merge_bin.sh`，当前列表：`hi1630_v260 hi1630 hi1630_v200 hi1636 hi1650 hi1231 tiramisu hi1650_v170`。
- Hi1650 `hi1650_v200`/`hi1650_es_n7`/`hi1650_v110`/`hi1650_v190` 不在 `MERGE_CHIPS`。

### `build_emu2st.sh`（EMU2ST 转换）

- `make realclean` + `make PLAT=<chip> DEBUG=1 EMU2ST=1 rt_ns_el1`；从 `build/<chip>/debug/rt_ns_el1/rt_ns_el1.dump` 中查找 `<emu2st>` 入口，用 `scripts/modfiy_bin.c`（gcc 编译）把 `rt_ns_el1.bin` 首指令改为跳转，64K 对齐后拼接 `rbos2st.bin`，再通过 `scripts/u-boot-convert.sh`（依赖 `u-boot-convert.exe`）转换。
- 菜单仅有 `a`～`l`（hi1980/1260/1620 CS/1280/1951/1630/8310/sd5858/1880/1230/1951 PG2/1981）+ `p/q`，无 Hi1650 家族项。
- `EMU2ST=1` 时平台 `platform_def.h` 的 `ENABLE_EMU2ST` 分支会把 `RT_NS_EL1_MEM_BASE` 改为 `0x9010000`（常规为 `0x51000000`），仅用于该转换流程。

## 产物与合并

### `hi1650_v200` 内存布局（`include/platform_def.h`）

| 区域 | 地址/范围 | 说明 |
|---|---|---|
| `PLAT_QB_BOOT_MEM_BASE` | `0x40000000` | BOOT 区基址，大小 `0x00210000` |
| `BOOT_RO_BASE`/`LIMIT` | `0x40000000` / `0x40210000` | BOOT 只读区，`BOOT_RO_SIZE=0x10000` |
| `BOOT_EL1_BASE`/`LIMIT` | `0x401d0000` / `0x401f0000` | `BOOT_RW_BASE=0x401f0000` |
| `RT_EL3_BASE`/`LIMIT` | `RT_EL3_BIG_SIZE==1`：`0x44000000`/`0x48000000`；否则 `PLAT_RAM_BASE + PLAT_REM_RESERVED_SIZE` | v200 未设 `RT_EL3_BIG_SIZE`，代码计算 `0x40008000+0x8000=0x40010000`；同文件注释写 `0x40180000`，存在差异，**以实际平台 `platform_def.h` 为准**；`hi1650`/`hi1650_v170` 为 `RT_EL3_BIG_SIZE=1` |
| `RT_NS_EL2_MEM_BASE` | `0x50000000`，大小 `0x800000` | 安全/SPD 路径使用 |
| `RT_NS_EL1_MEM_BASE` | `0x51000000`，大小 `0x7000000`；`ENABLE_EMU2ST` 时 `0x9010000` | 常规 NS shell 镜像 |
| `RT_S_EL1_BASE`/`LIMIT` | `0x58000000` / `0x5A000000`（`#ifdef SPD_spd`） | 安全构建 |
| 启动标志 | `RT_NS_EL1_BOOT_FLAG=0xABCD1234`、`RT_NS_EL1_READY_FLAG=0x98765432` | 核间握手 |
| shell 缓冲区 | `SHELL_PRT_LEN=0x10000`、`SHELL_CMD_LEN=0x10000` | 位于 shell 专用段 |
| 提示符 | `PLAT_SHELL_TIPS="hi1650_v200->"` | 其他变体不同，见总览表 |

- `hi1650`/`hi1650_es_n7`/`hi1650_v110` 的 `platform_def.h` 含 `ENABLE_FPGA_PLAT` 分支：`ENABLE_FPGA_PLAT==0` 时 `PLAT_QB_BOOT_MEM_BASE=0x40000000`，FPGA（`ENABLE_FPGA_PLAT==1`）时 `0x10000000`（`PLAT_QB_FPGA_BOOT_MEM_BASE=0x80000`）。**`hi1650_v200` 的 `platform_def.h` 没有该条件分支，固定为 `0x40000000`，且 `ENABLE_FPGA_PLAT` 未置 1**；`hi1650`/`hi1650_v170` 才是 `ENABLE_FPGA_PLAT=1` 配置。板级加载地址必须按所用平台/构建开关核对，不能跨平台套用。
- `fpga_autotest` 的 `provision` 加载地址表见 [启动流程与 Shell 使用](boot-and-shell.md)；其中 `rt_el3.bin` 使用 `0x40018000`，需与实际平台定义/固件构建核对。

### `merge_bin.sh`（生成 `rbos.bin`，max `0xA00000`）

在 `build/<chip>/debug/` 执行（脚本从当前目录读 bin、写 `rbos.bin`）：

| 段 | 文件 | 地址 | 预留大小 | 写入方式 |
|---|---|---|---|---|
| boot | `boot.bin` | `0x00000000` | `0x20000` | `cat > rbos.bin` |
| boot_el1 | `boot_el1.bin` | `0x00020000` | `0x20000` | `dd bs=1 seek=... conv=sync` |
| rt_el3 | `rt_el3.bin` | `0x00040000` | `0x180000` | 同上 |
| rt_ns_el2 | `rt_ns_el2.bin` | `0x001C0000` | `0x40000` | 同上 |
| rt_ns_el1 | `rt_ns_el1.bin` | `0x00200000` | `0x400000` | 同上 |
| rt_s_el1 | `rt_s_el1.bin` | `0x00600000` | `0x3E0000` | 同上 |
| tmplate_data | `tmplate_data.bin` | `0x009E0000` | `0x10000` | 同上 |
| rbos_config | `rbos_config.bin` | `0x009F0000` | `0x10000` | 同上 |

**注意**：8 段必须全部存在且非空；缺段/空文件打印 `<name> is not exist or empty`，超段打印 `<name> size is overflow`（判定 `real_size <= size` 才允许）。两种情况脚本都 **`exit 0`**，调用方（含 `build_rbos_ns.sh`/`build_rbos_sec.sh`、`build_all.sh`）不会感知失败，只会留下不完整或缺失的 `rbos.bin`。使用合并镜像前检查脚本输出“rbos merge bin end”并核对每段打印的 address/size。

此外，Makefile 的镜像目标只覆盖前 6 段；`tmplate_data.bin`、`rbos_config.bin` 在仓库中没有生成目标（`merge_bin.sh` 仅消费它们，`plat/hisilicon/hi1952*/` 只有 `rbos_config.c` 源文件），默认构建产物下合并会在第 7 段处提前 `exit 0`。非安全脚本只产 4 个 bin；`rt_ns_el2` 可单独 `make` 补齐，`rt_s_el1` 必须在 `SPD=spd` 下构建。要做完整合并必须确认 8 个 bin 都已备齐。

### `merge_postsi_bin.sh`（生成 `rbos_postsi.bin`，max `0x8000000`）

- boot 段：`boot.bin` @ `0x0`，预留 `0x100000`（直接 `cat`）；postsi 段：先 `cp ../../../postsi.bin ./`，再写 `postsi.bin` @ `0x100000`，预留 `0x7F00000`。
- 大小判定为 **`size > real_size` 才通过**（严格大于，即文件恰好等于预留大小也算 overflow，与 `merge_bin.sh` 的 `<=` 不同）；缺文件/溢出同样 `exit 0`。

## 构建注意事项

- 工具链：`aarch64-none-elf-`，脚本已导出；直接 make 需自行导出。`build_all.sh` 额外要求 `zip`。
- `realclean` 会删除整个 `build/`（不只是当前平台）；脚本每次构建前都执行，交叉构建/并行构建不要共用同一源码树。
- 安全与非安全产物不要混用：`SPD=spd` 定义会影响 `rt_el3` 源与 `rt_s_el1`/`rt_ns_el2` 路径，加载时 `rt_s_el1.bin` 与 `rt_ns_el2.bin` 仅在安全构建下有效。
- 构建日志/临时目录（`build/`、`tag_build/`、`rbos2st_build/`）不入库；清理时勿误删源码。
