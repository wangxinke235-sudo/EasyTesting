# 启动流程与 Shell 使用

## 镜像职责与启动链

| 镜像 | 职责/入口 | 关键点 |
|---|---|---|
| `boot` | `boot/boot_main.c`、`boot/aarch64/boot_entrypoint.S` | 一级加载，`boot_load_boot_el1()` 加载并跳转 BOOT_EL1 |
| `boot_el1` | `boot_el1/boot_el1_main.c`、`boot_el1_load_images()`（`LOAD_IMAGE_V2=1`） | 按 `<plat>_boot_el1_mem_params_desc.c` 加载镜像并交接；`RT_EL3` 标记 `EP_FIRST_EXE`，`next_handoff_image_id` 串联后续镜像 |
| `rt_el3` | `rt_el3/rt_el3_main.c` | EL3 runtime：PSCI、异常/中断、安全世界切换；按 `next_image_type` 进入 NON_SECURE 或 SECURE；支持 `ENABLE_RME`/SPD |
| `rt_s_el1` | `rt_s_el1/rt_s_el1_main.c` | Secure EL1 runtime（`SPD=spd` 时构建）：SMC 服务、secure shell、`switch_sec_shell` 等；`RT_EL3_BASE` 平台定义需 `SPD_spd` 才声明 `RT_S_EL1_BASE` |
| `rt_ns_el2` | `rt_ns_el2/rt_ns_el2_main.c` | Non-Secure EL2 runtime（SPD 路径使用，`RT_NS_EL2_MEM_BASE` 如 `0x50000000`） |
| `rt_ns_el1` | `rt_ns_el1/rt_ns_el1_main.c` | Non-Secure EL1 runtime，交互 shell 主体（`RT_NS_EL1_MEM_BASE` 如 `0x51000000`） |

说明：
- 平台 image descriptor（`plat/hisilicon/<plat>/<plat>_boot_el1_mem_params_desc.c`）决定实际加载/执行顺序与每个镜像的 `image_base`/`image_max_size`：`RT_EL3` 为首个执行镜像；`RT_S_EL1_BASE` 存在（`SPD=spd`）时加入 `RT_S_EL1`；NS 侧存在 `RT_NS_EL1`/`RT_NS_EL2` 分支。具体链路以目标平台 descriptor 为准。
- `rt_ns_el1` 启动：`rt_ns_el1_platform_setup()` → `shell_register()` → `rt_ns_el1_plat_runtime_init()` → `master_shell_init()` → 主核 `master_shell_task_entry()`；从核走 `rt_ns_el1_slave_task()` → `shell_register()` → `rt_ns_el1_plat_runtime_init()` → `slave_shell_task_entry()`（轮询从核 shell 缓冲区执行主核下发的命令）。
- shell 启动时打印 `PLAT_SHELL_TIPS`（如 `hi1650->`、`hi1650_v200->`）。该字符串是上层自动化识别 RBOS 提示符的关键，平台适配时必须与测试侧配置一致。

## Shell 版本：v1（默认）与 v2

`make_helpers/defaults.mk` 中 `SHLL_VERSION := 1`；Hi1650 家族均未覆盖，默认 v1。要启用 v2：把 `SHLL_VERSION` 改为 `2`（全局或平台 `platform.mk`/命令行覆盖），`lib/shell/shell.mk` 会切换源文件集合为 `lib/shell/v2/shell_base/`、`shell_buf/`、`shell_cmd/`、`symbol/`。两种版本 `send`/`sends` 的职能相同，但语法解析实现不同。

### v1：符号表 shell（`lib/shell/shell.c` + `master_shell.c`）

**核心机制**：不是“固定命令表 + 参数”，而是把输入按符号表解析：
- `shell_parse_cmd()`：把空格、`=`、`,` 转为分隔符；约束“空格分隔命令与首个参数，其后必须用逗号分隔”；最多 `OS_SHELL_PARA_NUM=16` 个 token（命令 + 最多 15 个参数）；支持 `;` 分多条命令（最多 `OS_SHELL_CMDINLINE_NUM=16`）。
- `shell_parse_para()`：解析立即数（如 `0x7`）、`"字符串"`、符号名（函数→直接调用、全局变量→可读写、ABS 符号→只读值）、`&`/`*` 引用，以及赋值左侧的新变量名。
- `shell_exc_cmd()`：首 token 是**函数符号**时直接以函数指针调用，固定传 15 个参数并打印返回值；首 token 是控制台变量/符号时打印或赋值；首 token 为普通名字时尝试作为变量处理。
- 链接期生成的 `outsym.c` 符号表（`makeSymTbl.tcl`/`sort_sym.pl`）是函数/变量能被 shell 找到的前提；`showsym <name>` 可查看符号。

**主核命令**（`lib/shell/master_shell.c`，主核解析后分发/透传到从核；`QbPrePint` 输出目标核前缀）：

| 命令 | 说明 |
|---|---|
| `showaddr` | 打印各核 shell cmd buffer 地址 |
| `core <core_id>` / `QShellCore <core_id>` | 切换交互核；`quit` 退出（`QShellCore`） |
| `send <core_id> <cmd...>` / `QShell <core_id> <cmd...>` | 把 `<cmd...>` 余串透传给指定核执行；`send 0 plat_send_sgi_to_cpu 2, 6, 1` |
| `sends <begin> <end> <cmd...>` | 向 `[begin, end]` 闭区间所有核广播；`sends 1 15 set_amu_state 0x7` |
| `auto <cmd>` | 向 core 1..`PLATFORM_CORE_COUNT-1` 广播；v1 实现仅发送 `parameter_string[1]`，带参函数建议改用 `sends 1 <last> <函数及其参数>` |
| `exe <coremask> <cmd>` | 按位掩码选核执行（要求 `PLATFORM_CORE_COUNT < 64`） |
| `d <address>` | 读取 256 字节（`master_d(addr, 64, 4)`） |
| `devmem <address> <bit_width> [value]` | 无 value：`bit_width==64` 读 64 位否则读 32 位；有 value：写并回读（`devmem(addr, width, value)`） |
| `mm <address> <arg2> <arg3>` | **注意**：v1 实现调用 `devmem(addr, arg3 /*bit_width*/, arg2 /*value*/)`，即参数顺序为 `<addr> <value> <bit_width>`，与 v2 说明相反；优先用 `devmem` |
| `showsym <symbol_name>` | 查符号表并打印符号信息 |
| `showatc` | 调用 `show_atc_info()`（ATC 相关用例接口） |
| `reboot` | 调用 `plat_reboot()` |
| 函数符号调用 | 任意已在符号表中的函数：`<func> <arg1>, <arg2>, ...`（首个参数用空格分隔，后续用逗号） |

补充：
- 首 token 为函数时也可配合 `send`/`sends` 使用；从核执行 `shell_exc_cmdline()`，输出通过 shell 打印缓冲区汇聚。
- `master_shell.c` 的 `set_amu_state(x1,x2,x3)` 是符号函数：core0 上打印 `[WARN] Master Core can not switch to virt!` 并返回 0；其他核执行 `smc_call(PRIVATE_AMU_SVC_SWITCH=0xC700000E, x1,x2,x3,...)`。`x1` 为操作码：`0x1`/`0x2`/`0x3`/`0x4`/`0x7` 分别在 `fpga_autotest` 中用于 AMU 使能/清除/事件/设置/用户态开关（见下）。
- 各平台 `*_gic.c` 提供 `plat_send_sgi_to_cpu(core_id, int_id, grp_id)`：`send 0 plat_send_sgi_to_cpu <core_id>, 6, 1` 由 core0 给目标核发 SGI 6（Group1）。

### v2：命令表 shell（`lib/shell/v2/`，说明见 `lib/shell/v2/Readme_shell_v2.txt`）

- 命令：`auto [func] [para1..para7]`、`core [core_id]`（`quit` 退出）、`cpuinfo`、`d [address]`（256 字节）、`devmem [address] [bit_width] [value]`、`exe [core_id/mask] [func] [para...]`（mask 如 3 表示 core0&1）、`help`、`history [-c|-C] [count]`、`mm [address] [bit_width] [value]`、`reboot`（v2 说明标注未生效，调 `plat_reboot()`）、`send [core_id] [func] [para...]`、`sends [id_begin] [id_end] [func] [para1, para2 ... para7]`、`showaddr`、`showatc`、`showsym [symbol_name]`。
- 增强：Tab 补全、左右移动（无光标提示）、上下历史最多 16 条、`-h`/`-H` 打印帮助。
- 语法示例：`send 0 15 say_hello`（核 0 执行）、`send 5 8 set_reg 0x1000, 0x1234`、`sends 1 15 set_amu_state 0x7`（`cmd_sends.c` 把 `argv[2]` 与 `argv[3]` 拼回完整命令串后调 `QShell_multi`）。`sends`/`send` 的 `argv[1]` 是函数名，`argv[2]` 为逗号分隔参数列表。
- v2 与 v1 的 `mm` 参数均为 `[address] [bit_width] [value]`（v2 实现一致；v1 的 `mm` 是交换顺序，见上）。

## 与 `fpga_autotest` 的集成

`swarmtest/cases/iautos_compat.py` 已内置 RBOS 适配，概念：
- `ApOsType.RBOS = 0`；非模拟模式下 `_APAdapter.__init__` 按 `os_kind` 设置 ap 的 idle 提示符，其中 RBOS 写死为 **`hi1650->`**（`{"uefi":"Shell>", "linux":"root@localhost", "rbos":"hi1650->"}`）。若实际运行平台为 `hi1650_v200`（`hi1650_v200->`）等其他变体，必须让提示符与 `PLAT_SHELL_TIPS` 一致，否则 `run_command`/启动等待无法识别就绪；在环境/适配层覆盖 prompt 或按平台配置调整。
- `start_os(ApOsType.RBOS)`：在 UEFI Shell 下依次执行：

| 步骤 | 命令 |
|---|---|
| 配置网络 | `ifconfig -s eth0 static <ip> <mask> <gw>` |
| 加载 NS EL1 | `provision <ftp_host> -u <user> -p <passwd> -f rt_ns_el1.bin -a 0x51000000` |
| 加载 NS EL2 | `provision ... -f rt_ns_el2.bin -a 0x50000000` |
| 加载 BOOT | `provision ... -f boot.bin -a 0x40000000` |
| 加载 BOOT_EL1 | `provision ... -f boot_el1.bin -a 0x401d0000` |
| 加载 RT_EL3 | `provision ... -f rt_el3.bin -a 0x40018000` |
| 加载 RT_S_EL1 | `provision ... -f rt_s_el1.bin -a 0x58000000` |
| 刷新缓存 | `flushcache 0x40000000 0x10000000`；`flushcache 0x51000000 0x1000000`；`flushcache 0x58000000 0x1000000` |
| 启动 | `startubos`（不等待回显，随后由 RBOS shell 提示符判定启动完成） |

- 上述 `provision` 地址是 `fpga_autotest` 的用例侧实际加载地址；`rt_el3.bin` 的 `0x40018000` 与 `hi1650_v200/include/platform_def.h` 中非 BIG 分支代码计算值/注释不一致（详见 [构建、镜像与合并](build-and-artifacts.md)），换平台/换构建时必须与 `platform_def.h` 核对。安全构建才有 `rt_s_el1.bin`/`rt_ns_el2.bin`；非安全脚本只构建 4 个 bin，若加载清单包含全部 6 个文件，需提前准备对应产物或调整加载清单。
- `uefi2rbos(uefi)`：`start_os(RBOS)` → `RBOS.from_parent(uefi)` → `await rbos.run_command("", timeout=600)` 等提示符（日志 `rbos boot success`）；用于从 UEFI Shell 切换到 RBOS。
- 适配器 Targets：`self.ap_rbos` / `self.rbos` 均取 `targets["ap"]`；RBOS helper 均对 `ap` 目标发命令：

| Helper | 实际命令 |
|---|---|
| `amu_user_enable` | `sends 1 15 set_amu_state 0x7` |
| `amu_clear` | `sends 1 15 set_amu_state 0x2,0xFF`；`sends 1 15 set_amu_state 0x4` |
| `amu_event_set(events)` | 对每个事件：`sends 1 15 set_amu_state 0x3,{i},{event}`（4 次） |
| `amu_set` | `sends 1 15 set_amu_state 0x1,0xFF` |
| `rbos_op_send(op_type, phy_core_num, cmd)` | ThreadAll：`sends 1 {phy_core_num*2-1} {cmd}`；Thread0/1：跳过 core0 按 `i*2+op_type.value` 逐核 `send {core} {cmd}` |
| `plat_send_sgi_to_cpu(core_id)` | `send 0 plat_send_sgi_to_cpu {core_id}, 6, 1` |
| `rbos_wake_up_all_core` | ThreadAll：对 `2..phy_core_num*2-1` 逐核调用 `plat_send_sgi_to_cpu`；单线程按 `i*2+op_type.value` 跳过 core0 |

- 使用条件：ap 目标必须已经启动到 RBOS shell，且 `os_kind=rbos` 使提示符为对应平台 `PLAT_SHELL_TIPS`；若 ap 当前为 Linux/其他 OS，需先走 UEFI→RBOS 启动流程（`uefi2rbos`/`start_os(RBOS)`）再执行 `send`/`sends`/`amu_*`。当前 `1650L_1920` 工程已有环境把 ap 配为其他 OS（如 `root@localhost:/#`/`Shell>`），且因 Hi1650Lite 未适配 RBOS，直接复用现有 AMU 用例前需先完成 RBOS 平台适配与启动配置。
