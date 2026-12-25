from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
import json


@dataclass
class TargetConfig:
    name: str
    conn: dict[str, Any]
    idle_resp: str
    protocol: str = "telnet"
    auth: dict[str, Any] = field(default_factory=dict)
    log_prefix: str = "logs"
    send_chunk_size: int = 4
    send_chunk_delay: float = 0.002
    post_send_delay: float = 0.05
    read_timeout: float = 2.0
    hang_timeout: int = 100


@dataclass
class FirmwareConfig:
    repo_dir: str = "../LowPower/Kunpeng/1650_V200"
    defconfig: str = "1650L_1920_FPGA_defconfig"
    product: str = "1650L_1920"
    artifact_name: str = "KP920G_IPU.bin"
    artifacts_dir: str = "artifacts"
    load_addr: str = "0x20000000"
    skip_build: bool = False
    # Real-FPGA flash: upload image over FTP, then load it from the console.
    # `load_command` may use {remote}, {addr}, {size}, {sha256} placeholders.
    remote_dir: str = "/home/ftpuser"
    remote_name: str = ""
    load_command: str = ""
    verify_command: str = ""
    load_timeout: int = 120
    verify_expect: str = ""

@dataclass
class PlatformConfig:
    dut_id: str = "SIM-1650L-01"
    reset_url: str = ""
    ftp: dict[str, str] = field(default_factory=lambda: {"host": "127.0.0.1", "user": "ftpuser", "passwd": "p"})
    targets: dict[str, TargetConfig] = field(default_factory=dict)
    firmware: FirmwareConfig = field(default_factory=FirmwareConfig)
    sim: dict[str, Any] = field(default_factory=dict)
    case_options: dict[str, Any] = field(default_factory=dict)
    llm: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | Path) -> "PlatformConfig":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        targets = {
            name: TargetConfig(**{**tc, "name": name})
            for name, tc in raw.get("targets", {}).items()
        }
        fw = FirmwareConfig(**raw.get("firmware", {}))
        return cls(
            dut_id=raw.get("dut_id", "SIM-1650L-01"),
            reset_url=raw.get("reset_url", ""),
            ftp=raw.get("ftp", {"host": "127.0.0.1", "user": "ftpuser", "passwd": "p"}),
            targets=targets,
            firmware=fw,
            sim=raw.get("sim", {}),
            case_options=raw.get("case_options", {}),
            llm=raw.get("llm", {}),
        )

    def target(self, name: str) -> TargetConfig:
        if name not in self.targets:
            raise KeyError(f"target {name!r} not in config (have: {sorted(self.targets)})")
        return self.targets[name]
