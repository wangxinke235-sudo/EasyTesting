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

TARGET_ALIASES: dict[str, tuple[str, ...]] = {
    "ap": ("cpu",),
    "cpu": ("ap",),
}


def resolve_target_name(targets: dict[str, Any], name: str) -> str:
    """Return the configured target name for `name`, following TARGET_ALIASES."""
    if name in targets:
        return name
    for alias in TARGET_ALIASES.get(name, ()):
        if alias in targets:
            return alias
    return name


@dataclass
class PlatformConfig:
    dut_id: str = "SIM-1650L-01"
    reset_url: str = ""
    ftp: dict[str, str] = field(default_factory=lambda: {"host": "127.0.0.1", "user": "ftpuser", "passwd": "p"})
    targets: dict[str, TargetConfig] = field(default_factory=dict)
    firmware: FirmwareConfig = field(default_factory=FirmwareConfig)
    sim: dict[str, Any] = field(default_factory=dict)
    case_options: dict[str, Any] = field(default_factory=dict)
    run_policy: dict[str, Any] = field(default_factory=lambda: default_run_policy())
    llm: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | Path) -> "PlatformConfig":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        targets = {
            name: TargetConfig(name=name, **{k: v for k, v in tc.items() if k != "name"})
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
            run_policy=normalize_run_policy(raw.get("run_policy")),
            llm=raw.get("llm", {}),
        )

    def resolve_target_name(self, name: str) -> str:
        return resolve_target_name(self.targets, name)

    def has_target(self, name: str) -> bool:
        return self.resolve_target_name(name) in self.targets

    def target(self, name: str) -> TargetConfig:
        key = self.resolve_target_name(name)
        if key not in self.targets:
            raise KeyError(f"target {name!r} not in config (have: {sorted(self.targets)})")
        return self.targets[key]


def default_run_policy() -> dict[str, Any]:
    return {"timeout_s": 0, "retries": 0, "auto_diagnose": True, "tags": [],
            "allow_diagnose_edits": False,
            "firmware_edit_allow": [], "firmware_edit_deny": [],
            "high_risk_edits": False, "edit_max_lines": 40, "edit_max_files": 4}


def normalize_run_policy(value: Any) -> dict[str, Any]:
    """Validate/normalize a run policy dict (project-level, stored in config.json)."""
    out = default_run_policy()
    if not isinstance(value, dict):
        return out
    try:
        out["timeout_s"] = max(0, int(value.get("timeout_s", 0) or 0))
    except (TypeError, ValueError):
        pass
    try:
        out["retries"] = max(0, int(value.get("retries", 0) or 0))
    except (TypeError, ValueError):
        pass
    out["auto_diagnose"] = bool(value.get("auto_diagnose", True))
    out["allow_diagnose_edits"] = bool(value.get("allow_diagnose_edits", False))
    out["high_risk_edits"] = bool(value.get("high_risk_edits", False))
    for key, default in (("edit_max_lines", 40), ("edit_max_files", 4)):
        try:
            out[key] = max(0, int(value.get(key, default) or 0))
        except (TypeError, ValueError):
            out[key] = default
    for key in ("firmware_edit_allow", "firmware_edit_deny"):
        raw = value.get(key, [])
        if isinstance(raw, str):
            raw = [t.strip() for t in raw.replace("，", ",").split(",") if t.strip()]
        if isinstance(raw, list):
            out[key] = [str(t).strip().strip("/") for t in raw if str(t).strip()]
    tags = value.get("tags", [])
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.replace("，", ",").split(",") if t.strip()]
    if isinstance(tags, list):
        out["tags"] = [str(t).strip() for t in tags if str(t).strip()]
    return out
