# 固件工作流与真实硬件

## 固件工作流（`framework/firmware.py`）

1. `build()`：执行 `make -C build DEFCONFIG=<defconfig> defconfig` + `make -C build -j2`，
   校验产物镜像的大小与 SHA-256（镜像名、目录由 `firmware` 配置决定）。
   固件构建串行执行（共享输出目录，禁止并行）。
2. `flash()`：
   - 模拟器：`simctl load` + `simctl info` 回读校验
   - 真实硬件：`ftp` 上传 + `firmware.load_command` 串口加载 + `firmware.verify_command`
     回读（占位符 `{remote} {addr} {size} {sha256} {name}`）
3. `reset()`：优先 `reset_url` HTTP 钩子；否则发 `reboot` 并等待提示符。

## 配置项

`configs/*.json` 中固件相关字段：

| 字段 | 说明 |
| :--- | :--- |
| `repo_dir` | 固件仓库相对路径 |
| `defconfig` | defconfig 名称 |
| `product` | 产品标识 |
| `artifact_name` / `artifacts_dir` | 产物文件名与目录 |
| `load_addr` | 加载地址 |
| `skip_build` | 跳过构建直接用现有产物 |
| `remote_dir` / `remote_name` | 真实硬件上传目录与文件名 |
| `load_command` | 串口加载命令模板 |
| `verify_command` / `verify_expect` | 回读命令与期望值 |
| `load_timeout` | 加载超时秒数 |

## 指向真实硬件

编辑项目工作区里的 `workspace/projects/<project>/config.json`（或另建一份配置并用 `--config` 指定）：

- `targets.<name>.conn.host/port`
- `idle_resp`（同目标固件提示符）
- `send_chunk_size`（串口通常 4~8）、`send_chunk_delay`
- `sim.autostart=false`

然后 `uv run fpga-autotest run --config <your-config.json>`。

真实硬件烧写需在配置中补齐：

```json
"ftp": {"host": "<board-ftp>", "user": "<user>", "passwd": "<passwd>"},
"firmware": {
  "remote_dir": "/home/ftpuser",
  "load_addr": "0x20000000",
  "load_command": "loadfile {remote} {addr}",
  "verify_command": "md {addr}",
  "verify_expect": "<镜像 SHA-256 前缀>",
  "load_timeout": 120
}
```

具体硬件的地址、寄存器与加载方式记录在本地知识库 `workspace/projects/<project>/knowledge/`，不写入框架文档。
