# 固件工作流与真实 FPGA

## 固件工作流（`framework/firmware.py`）

1. `build()`：`make -C build DEFCONFIG=1650L_1920_FPGA_defconfig defconfig` + `make -C build -j2`，
   校验 `out/KP920G_IPU.bin`（262144 B，SHA-256）。
   固件构建串行执行（共享 `out/`，禁止并行）。
2. `flash()`：
   - 模拟器：`simctl load` + `simctl info` 回读校验
   - 真实 FPGA：`ftp` 上传 + `firmware.load_command` 串口加载 + `firmware.verify_command`
     回读（占位符 `{remote} {addr} {size} {sha256} {name}`）
3. `reset()`：优先 `reset_url` HTTP 钩子；否则发 `reboot` 并等待提示符。

## 1650L 固件修改（LowPower 仓库）

已提交 `LowPower` commit `f34056c`：

- `app/dvfs/dfs.c`：实现 1650L `PpuDfsCfgCheck`（原为 `TODO` 空分支，导致 `dfs acg3` 恒报 ERR），
  回读 `PPU_T_PPU_CUR_DIV_FREQ_CFG_REG` 与 `PPU_T_IsAcg3DfsDone`，容差 `MIN_FREQ_STEP=25`。
- `app/inject/inject.c`：修复 1650L `AlertInject` 字段错位（`maxPwrAlertSys`/`maxTempAlertSys`
  误用 `coreSveAlertSys` / `maxPwrAlertSys`），与 `PPU_T_AlertThInject` 位定义对齐。

## 指向真实 FPGA

复制 `configs/local.json` 为 `configs/hw.json`，修改：

- `targets.ipu.conn.host/port`
- `idle_resp`（同固件提示符）
- `send_chunk_size`（串口通常 4~8）、`send_chunk_delay`
- `sim.autostart=false`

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
