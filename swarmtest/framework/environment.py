"""Test environment ("platform") definitions stored under a project workspace.

Each environment describes one runnable target platform: its DUT identity, the
connection targets, firmware build/flash settings, simulator options and run
policy. Environments live in untracked project data:

    workspace/projects/<project>/environments/<id>.json
    workspace/projects/<project>/environments.yaml   # active: <id>, metadata

The project's ``config.json`` remains the base default; an environment overlays
the fields it defines. Secrets (API keys, FTP passwords) are stored in the
environment file but never returned by the management API.
"""
from __future__ import annotations

import copy
import json
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
SENSITIVE_FIELDS = ("api_key", "passwd", "password")


def _new_id(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", (name or "").strip()).strip("-").lower()
    if not slug:
        slug = "env"
    return f"{slug[:40]}-{uuid.uuid4().hex[:6]}"


@dataclass
class Environment:
    id: str
    name: str
    project: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    default: bool = False
    status: str = "unknown"          # unknown / online / offline / maintenance
    # DUT identity (logical id + physical asset identity)
    dut: dict[str, Any] = field(default_factory=lambda: {
        "dut_id": "", "board_id": "", "serial_no": "", "hardware_rev": "",
    })
    # Connection endpoints (multiple ports per environment) + role -> endpoint id
    endpoints: list[dict[str, Any]] = field(default_factory=list)
    role_bindings: dict[str, str] = field(default_factory=dict)
    # Legacy single-target overlay, auto-migrated into endpoints on load
    targets: dict[str, Any] = field(default_factory=dict)
    sim: dict[str, Any] = field(default_factory=dict)
    ftp: dict[str, Any] = field(default_factory=dict)
    case_options: dict[str, Any] = field(default_factory=dict)
    # LLM settings are optional per environment; credentials are never echoed.
    llm: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self, *, redact: bool = False) -> dict[str, Any]:
        d = {
            "id": self.id, "name": self.name, "project": self.project,
            "description": self.description, "tags": list(self.tags),
            "default": self.default, "status": self.status,
            "dut": dict(self.dut),
            "endpoints": _redact_endpoints(self.endpoints, redact=redact),
            "role_bindings": dict(self.role_bindings),
            "targets": copy.deepcopy(self.targets),
            "sim": copy.deepcopy(self.sim),
            "ftp": copy.deepcopy(self.ftp), "case_options": copy.deepcopy(self.case_options),
            "llm": _redact_llm(copy.deepcopy(self.llm)) if redact else copy.deepcopy(self.llm),
            "created_at": self.created_at, "updated_at": self.updated_at,
        }
        if redact:
            d["ftp"].pop("passwd", None)
        return d


ENDPOINT_PROTOCOLS = ("telnet", "ssh")


def _redact_endpoints(endpoints: list[dict[str, Any]], *, redact: bool) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ep in endpoints or []:
        if not isinstance(ep, dict):
            continue
        item = copy.deepcopy(ep)
        auth = item.get("auth")
        if isinstance(auth, dict):
            if redact:
                has_pw = bool(auth.pop("password", ""))
                has_pass = bool(auth.pop("passphrase", ""))
                if has_pw or has_pass:
                    auth["has_password"] = True
            else:
                auth = dict(auth)
        out.append(item)
    return out


def _normalize_endpoint(ep: dict[str, Any], index: int = 0) -> dict[str, Any]:
    if not isinstance(ep, dict):
        raise ValueError("endpoint must be an object")
    role = str(ep.get("role") or ep.get("name") or f"target{index}").strip()
    ep_id = str(ep.get("id") or role).strip()
    protocol = str(ep.get("protocol") or "telnet").strip().lower()
    if protocol not in ENDPOINT_PROTOCOLS:
        raise ValueError(f"unsupported protocol: {protocol}")
    host = str(ep.get("host") or (ep.get("conn") or {}).get("host") or "")
    port = ep.get("port")
    if port is None:
        port = (ep.get("conn") or {}).get("port", 22 if protocol == "ssh" else 2323)
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise ValueError(f"invalid port for endpoint {ep_id}")
    prompt = ep.get("prompt") if ep.get("prompt") is not None else ep.get("idle_resp", "")
    timeout = ep.get("timeout") if isinstance(ep.get("timeout"), dict) else {}
    read_timeout = ep.get("read_timeout", timeout.get("read", 0.3 if protocol == "telnet" else 1.0))
    hang_timeout = ep.get("hang_timeout", timeout.get("hang", 30))
    conn = ep.get("conn") if isinstance(ep.get("conn"), dict) else {}
    auth = ep.get("auth") if isinstance(ep.get("auth"), dict) else {}
    out = {
        "id": ep_id,
        "role": role,
        "label": str(ep.get("label") or ep.get("description") or role),
        "protocol": protocol,
        "host": host,
        "port": port,
        "prompt": str(prompt or ""),
        "auth": {
            "username": str(auth.get("username") or auth.get("user") or ""),
            "password": str(auth.get("password") or ""),
        },
        "send_chunk_size": int(ep.get("send_chunk_size", conn.get("send_chunk_size", 64 if protocol == "telnet" else 4096))),
        "send_chunk_delay": float(ep.get("send_chunk_delay", conn.get("send_chunk_delay", 0.0))),
        "post_send_delay": float(ep.get("post_send_delay", conn.get("post_send_delay", 0.05))),
        "read_timeout": float(read_timeout),
        "hang_timeout": int(hang_timeout),
        "connect_minwait": float(conn.get("connect_minwait", ep.get("connect_minwait", 0.1))),
        "enabled": bool(ep.get("enabled", True)),
        "tags": _str_list(ep.get("tags")),
    }
    if auth.get("key_file"):
        out["auth"]["key_file"] = str(auth["key_file"])
    if auth.get("passphrase"):
        out["auth"]["passphrase"] = str(auth["passphrase"])
    return out


def _migrate_legacy_targets(env: "Environment") -> None:
    """Convert old targets{name: {conn, idle_resp}} into endpoints + role_bindings."""
    if env.endpoints:
        return
    if not isinstance(env.targets, dict) or not env.targets:
        return
    endpoints: list[dict[str, Any]] = []
    bindings: dict[str, str] = dict(env.role_bindings or {})
    for idx, (name, tc) in enumerate(env.targets.items()):
        if not isinstance(tc, dict):
            continue
        conn = tc.get("conn") if isinstance(tc.get("conn"), dict) else {}
        ep = _normalize_endpoint({
            "id": name, "role": name, "label": name,
            "protocol": tc.get("protocol", "telnet"),
            "host": conn.get("host", ""), "port": conn.get("port", 2323),
            "prompt": tc.get("idle_resp", ""),
            "auth": tc.get("auth") or {},
            "read_timeout": tc.get("read_timeout", 0.3),
            "hang_timeout": tc.get("hang_timeout", 30),
            "connect_minwait": conn.get("connect_minwait", 0.1),
            "send_chunk_size": tc.get("send_chunk_size", 64),
            "send_chunk_delay": tc.get("send_chunk_delay", 0.0),
            "post_send_delay": tc.get("post_send_delay", 0.01),
        }, idx)
        endpoints.append(ep)
        bindings.setdefault(name, ep["id"])
    env.endpoints = endpoints
    env.role_bindings = bindings


def _redact_llm(llm: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(llm, dict):
        return {}
    out = dict(llm)
    has_key = bool(out.pop("api_key", ""))
    out["has_api_key"] = has_key
    return out


def _now() -> str:
    import datetime
    return datetime.datetime.now().isoformat(timespec="seconds")




def _endpoint_to_target(ep: dict[str, Any], role: str, target_cls: Any) -> Any:
    protocol = (ep.get("protocol") or "telnet").lower()
    conn: dict[str, Any] = {
        "host": ep.get("host", "127.0.0.1"),
        "port": int(ep.get("port") or (22 if protocol == "ssh" else 2323)),
        "connect_minwait": float(ep.get("connect_minwait", 0.1 if protocol == "telnet" else 0.5)),
    }
    return target_cls(
        name=role,
        conn=conn,
        idle_resp=str(ep.get("prompt") or ("# " if protocol == "ssh" else "Huawei LiteOS #")),
        protocol=protocol,
        auth=dict(ep.get("auth") or {}),
        send_chunk_size=int(ep.get("send_chunk_size", 64 if protocol == "telnet" else 4096)),
        send_chunk_delay=float(ep.get("send_chunk_delay", 0.0)),
        post_send_delay=float(ep.get("post_send_delay", 0.05)),
        read_timeout=float(ep.get("read_timeout", 0.3 if protocol == "telnet" else 1.0)),
        hang_timeout=int(ep.get("hang_timeout", 30)),
    )


class EnvironmentStore:
    def __init__(self, project_root: Path, project_name: str = "") -> None:
        self.root = Path(project_root)
        self.project_name = project_name or self.root.name
        self.dir = self.root / "environments"
        self.meta_path = self.root / "environments.yaml"


    def migrate_legacy_fields(self) -> None:
        """Move firmware/run_policy embedded in older environment files into config.json."""
        if not self.dir.is_dir():
            return
        cfg_path = self.root / "config.json"
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        except (json.JSONDecodeError, OSError):
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        changed = False
        for p in sorted(self.dir.glob("*.json")):
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(raw, dict):
                continue
            moved = False
            fw = raw.pop("firmware", None)
            if isinstance(fw, dict) and fw:
                cfg.setdefault("firmware", {})
                for k, v in fw.items():
                    cfg["firmware"].setdefault(k, v)
                moved = True
            policy = raw.pop("run_policy", None)
            if isinstance(policy, dict) and any(policy.get(k) for k in ("timeout_s", "retries", "auto_diagnose", "tags")):
                from .config import normalize_run_policy
                current = normalize_run_policy(cfg.get("run_policy"))
                incoming = normalize_run_policy(policy)
                for k in ("timeout_s", "retries", "tags"):
                    if incoming.get(k) and not current.get(k):
                        current[k] = incoming[k]
                cfg["run_policy"] = current
                moved = True
            if moved:
                p.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
                changed = True
        if changed:
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # ---- persistence ----------------------------------------------------
    def _meta(self) -> dict[str, Any]:
        if self.meta_path.is_file():
            try:
                data = yaml.safe_load(self.meta_path.read_text(encoding="utf-8")) or {}
                if isinstance(data, dict):
                    return data
            except yaml.YAMLError:
                pass
        return {}

    def _write_meta(self, meta: dict[str, Any]) -> None:
        self.meta_path.write_text(
            yaml.safe_dump(meta, allow_unicode=True, sort_keys=False), encoding="utf-8")

    def _file(self, env_id: str) -> Path:
        return self.dir / f"{env_id}.json"

    def _load_one(self, env_id: str) -> Environment | None:
        p = self._file(env_id)
        if not p.is_file():
            return None
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        if not isinstance(raw, dict):
            return None
        raw.setdefault("id", env_id)
        raw.setdefault("project", self.project_name)
        known = {f for f in Environment.__dataclass_fields__}  # type: ignore[attr-defined]
        kw = {k: v for k, v in raw.items() if k in known}
        env = Environment(**kw)
        if not isinstance(env.dut, dict):
            env.dut = {}
        env.dut = {
            "dut_id": str(env.dut.get("dut_id", "")),
            "board_id": str(env.dut.get("board_id", "")),
            "serial_no": str(env.dut.get("serial_no", "")),
            "hardware_rev": str(env.dut.get("hardware_rev", "")),
        }
        env.endpoints = [_normalize_endpoint(ep, i) for i, ep in enumerate(env.endpoints or [])]
        env.role_bindings = {str(k): str(v) for k, v in (env.role_bindings or {}).items()}
        _migrate_legacy_targets(env)
        return env

    def _save_one(self, env: Environment) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self._file(env.id).write_text(
            json.dumps(env.to_dict(redact=False), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    # ---- queries --------------------------------------------------------
    def list(self) -> list[Environment]:
        if not self.dir.is_dir():
            return []
        active = self.active_id()
        out: list[Environment] = []
        for p in sorted(self.dir.glob("*.json")):
            env = self._load_one(p.stem)
            if env is not None:
                env.default = (env.id == active)
                out.append(env)
        out.sort(key=lambda e: (not e.default, e.name.lower(), e.id))
        return out

    def get(self, env_id: str) -> Environment | None:
        if not env_id or not _ID_RE.match(env_id):
            return None
        env = self._load_one(env_id)
        if env is not None:
            env.default = (env.id == self.active_id())
        return env

    def active_id(self) -> str | None:
        meta = self._meta()
        active = meta.get("active")
        if active and self._file(str(active)).is_file():
            return str(active)
        envs = [p.stem for p in sorted(self.dir.glob("*.json"))] if self.dir.is_dir() else []
        return envs[0] if envs else None

    def active(self) -> Environment | None:
        env_id = self.active_id()
        return self.get(env_id) if env_id else None

    # ---- mutations ------------------------------------------------------
    def set_active(self, env_id: str) -> Environment:
        env = self.get(env_id)
        if env is None:
            raise KeyError(f"environment not found: {env_id}")
        meta = self._meta()
        meta["active"] = env_id
        self._write_meta(meta)
        env.default = True
        return env

    def create(self, data: dict[str, Any]) -> Environment:
        name = str(data.get("name") or "新环境").strip()
        env_id = str(data.get("id") or "").strip() or _new_id(name)
        if not _ID_RE.match(env_id):
            raise ValueError("invalid environment id")
        if self._file(env_id).is_file():
            raise ValueError(f"environment already exists: {env_id}")
        now = _now()
        env = Environment(
            id=env_id, name=name, project=self.project_name,
            description=str(data.get("description") or ""),
            tags=_str_list(data.get("tags")),
            status=str(data.get("status") or "unknown"),
            dut=_clean_dut(data.get("dut")),
            endpoints=[_normalize_endpoint(ep, i) for i, ep in enumerate(data.get("endpoints") or [])],
            role_bindings={str(k): str(v) for k, v in (data.get("role_bindings") or {}).items()
                           if isinstance(data.get("role_bindings"), dict)},
            targets=_ensure_dict(data.get("targets"), "targets"),
            sim=_ensure_dict(data.get("sim"), "sim"),
            ftp=_ensure_dict(data.get("ftp"), "ftp"),
            case_options=_ensure_dict(data.get("case_options"), "case_options"),
            llm=_ensure_dict(data.get("llm"), "llm"),
            created_at=now, updated_at=now,
        )
        self._save_one(env)
        if data.get("default") or self.active_id() is None:
            self.set_active(env.id)
        return self.get(env.id) or env

    def update(self, env_id: str, data: dict[str, Any]) -> Environment:
        env = self.get(env_id)
        if env is None:
            raise KeyError(f"environment not found: {env_id}")
        if "name" in data and str(data["name"]).strip():
            env.name = str(data["name"]).strip()
        if "description" in data:
            env.description = str(data["description"] or "")
        if "tags" in data:
            env.tags = _str_list(data["tags"])
        if "status" in data:
            env.status = str(data["status"] or "unknown")
        if "dut" in data:
            merged = dict(env.dut)
            merged.update(_clean_dut(data["dut"]))
            env.dut = merged
        if "endpoints" in data and isinstance(data["endpoints"], list):
            old_by_id = {ep.get("id"): ep for ep in (env.endpoints or []) if isinstance(ep, dict)}
            normalized: list[dict[str, Any]] = []
            for idx, ep in enumerate(data["endpoints"]):
                norm = _normalize_endpoint(ep, idx)
                old_auth = (old_by_id.get(norm["id"]) or {}).get("auth") or {}
                if not norm["auth"].get("password") and old_auth.get("password"):
                    norm["auth"]["password"] = old_auth["password"]
                if not norm["auth"].get("passphrase") and old_auth.get("passphrase"):
                    norm["auth"]["passphrase"] = old_auth["passphrase"]
                normalized.append(norm)
            env.endpoints = normalized
        if "role_bindings" in data and isinstance(data["role_bindings"], dict):
            env.role_bindings = {str(k): str(v) for k, v in data["role_bindings"].items() if v}
        if "targets" in data and isinstance(data["targets"], dict):
            env.targets = copy.deepcopy(data["targets"])
        for key in ("sim", "ftp", "case_options"):
            if key in data:
                value = _ensure_dict(data[key], key)
                current = getattr(env, key)
                if isinstance(value, dict) and isinstance(current, dict):
                    # replace target dict explicitly when provided (allows removing keys)
                    merged = dict(current)
                    for k, v in value.items():
                        merged[k] = v
                    setattr(env, key, merged if key != "targets" else value)
                else:
                    setattr(env, key, value)
        if "llm" in data:
            incoming = _ensure_dict(data["llm"], "llm")
            merged = dict(env.llm or {})
            merged.update(incoming)
            # keep existing key when the form leaves api_key blank
            if not incoming.get("api_key") and (env.llm or {}).get("api_key") and incoming.get("enabled") is not False:
                merged["api_key"] = env.llm["api_key"]
            env.llm = merged
        env.updated_at = _now()
        self._save_one(env)
        if data.get("default"):
            self.set_active(env.id)
        return self.get(env.id) or env

    def delete(self, env_id: str) -> bool:
        p = self._file(env_id)
        if not p.is_file():
            return False
        p.unlink()
        meta = self._meta()
        if meta.get("active") == env_id:
            remaining = sorted(x.stem for x in self.dir.glob("*.json"))
            meta["active"] = remaining[0] if remaining else ""
            self._write_meta(meta)
        return True

    def duplicate(self, env_id: str) -> Environment:
        src = self.get(env_id)
        if src is None:
            raise KeyError(f"environment not found: {env_id}")
        data = src.to_dict()
        data["name"] = f"{src.name} 副本"
        data["default"] = False
        data.pop("id", None)
        return self.create(data)

    # ---- effective config overlay --------------------------------------
    def overlay_config(self, base: PlatformConfig, env: Environment) -> PlatformConfig:
        """Apply environment fields onto a deep-copied PlatformConfig."""
        from .config import TargetConfig

        cfg = copy.deepcopy(base)
        if env.dut.get("dut_id"):
            cfg.dut_id = str(env.dut["dut_id"])
        if env.endpoints:
            _migrate_legacy_targets(env)
            targets: dict[str, Any] = {}
            by_id = {ep["id"]: ep for ep in env.endpoints if ep.get("enabled", True)}
            bound_ids: set[str] = set()
            for role, ep_id in (env.role_bindings or {}).items():
                ep = by_id.get(ep_id)
                if ep is None:
                    continue
                bound_ids.add(ep_id)
                targets[role] = _endpoint_to_target(ep, role, TargetConfig)
            for ep in env.endpoints:
                if not ep.get("enabled", True) or ep["id"] in bound_ids:
                    continue
                role = ep.get("role") or ep["id"]
                if role not in targets:
                    targets[role] = _endpoint_to_target(ep, role, TargetConfig)
            if targets:
                cfg.targets = targets
        elif env.targets:
            merged_targets: dict[str, Any] = {}
            for name, tc in cfg.targets.items():
                existing = {
                    "name": tc.name, "conn": copy.deepcopy(tc.conn),
                    "idle_resp": tc.idle_resp, "log_prefix": tc.log_prefix,
                    "send_chunk_size": tc.send_chunk_size,
                    "send_chunk_delay": tc.send_chunk_delay,
                    "post_send_delay": tc.post_send_delay,
                    "read_timeout": tc.read_timeout, "hang_timeout": tc.hang_timeout,
                }
                merged_targets[name] = existing
            for name, patch in (env.targets or {}).items():
                if not isinstance(patch, dict):
                    continue
                base_tc = merged_targets.get(name, {
                    "name": name, "conn": {}, "idle_resp": "",
                    "send_chunk_size": 4, "send_chunk_delay": 0.002,
                    "post_send_delay": 0.05, "read_timeout": 2.0, "hang_timeout": 100,
                })
                conn = dict(base_tc.get("conn") or {})
                conn.update(patch.get("conn") or {})
                merged = dict(base_tc)
                merged.update({k: v for k, v in patch.items() if k != "conn"})
                merged["conn"] = conn
                merged_targets[name] = merged
            cfg.targets = {
                name: TargetConfig(name=name, **{k: v for k, v in tc.items() if k != "name"})
                for name, tc in merged_targets.items()
            }
        if env.sim:
            sim = dict(cfg.sim or {})
            sim.update(env.sim)
            cfg.sim = sim
        if env.ftp:
            ftp = dict(cfg.ftp or {})
            ftp.update(env.ftp)
            cfg.ftp = ftp
        if env.case_options:
            opts = dict(cfg.case_options or {})
            opts.update(env.case_options)
            cfg.case_options = opts
        if env.llm:
            llm = dict(cfg.llm or {})
            llm.update({k: v for k, v in env.llm.items() if v not in (None, "")})
            cfg.llm = llm
        return cfg


def _ensure_dict(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return copy.deepcopy(value)


def _str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [x.strip() for x in value.split(",") if x.strip()]
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    return []


def _clean_dut(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {"dut_id": "", "board_id": "", "serial_no": "", "hardware_rev": ""}
    return {
        "dut_id": str(value.get("dut_id") or "").strip(),
        "board_id": str(value.get("board_id") or "").strip(),
        "serial_no": str(value.get("serial_no") or "").strip(),
        "hardware_rev": str(value.get("hardware_rev") or "").strip(),
    }

