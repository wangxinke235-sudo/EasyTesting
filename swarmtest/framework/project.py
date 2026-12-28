"""Per-project workspace loader (untracked content).

The framework itself is project-agnostic and lives in git. Everything project
specific — cases, knowledge base, testpoint forms, eval suites, config — lives
under an untracked workspace directory:

    workspace/
      project.yaml                 # active: <project>
      projects/<name>/
        config.json                # optional project config
        cases/*.py                 # case classes (TestCase subclasses)
        knowledge/                 # address map, registers, testpoints, docs
        forms/                     # case-form files
        evals/                     # eval suites

Workspace root can be overridden with SWARMTEST_WORKSPACE.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Type

import yaml

from ..cases.base import ShellCase
from .case import TestCase
from .config import PlatformConfig, TargetConfig
from .knowledge import KnowledgeBase


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def workspace_root() -> Path:
    env = os.environ.get("SWARMTEST_WORKSPACE")
    return Path(env) if env else repo_root() / "workspace"


def active_project_name(root: Path | None = None) -> str:
    root = root or workspace_root()
    meta = root / "project.yaml"
    if meta.is_file():
        data = yaml.safe_load(meta.read_text(encoding="utf-8")) or {}
        name = data.get("active")
        if name:
            return str(name)
    projects = root / "projects"
    if projects.is_dir():
        subs = sorted(p for p in projects.iterdir() if p.is_dir() and not p.name.startswith("."))
        if subs:
            return subs[0].name
    raise FileNotFoundError(f"no active project defined under {root}")


def list_project_names(root: Path | None = None) -> list[str]:
    ws = root or workspace_root()
    projects = ws / "projects"
    if not projects.is_dir():
        return []
    return sorted(p.name for p in projects.iterdir()
                  if p.is_dir() and not p.name.startswith("."))


def set_active_project(name: str, *, root: Path | None = None) -> str:
    ws = root or workspace_root()
    pdir = ws / "projects" / name
    if not pdir.is_dir():
        raise FileNotFoundError(f"project directory not found: {pdir}")
    meta = ws / "project.yaml"
    data: dict[str, Any] = {}
    if meta.is_file():
        try:
            loaded = yaml.safe_load(meta.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (yaml.YAMLError, OSError):
            data = {}
    data["active"] = name
    ws.mkdir(parents=True, exist_ok=True)
    meta.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return name


@dataclass
class CaseRegistry:
    cases: list[Type[TestCase]] = field(default_factory=list)
    by_name: dict[str, Type[TestCase]] = field(default_factory=dict)

    def add(self, cls: Type[TestCase]) -> None:
        name = getattr(cls, "name", cls.__name__)
        if name in self.by_name:
            return
        self.cases.append(cls)
        self.by_name[name] = cls


@dataclass
class Project:
    name: str
    root: Path

    @property
    def cases_dir(self) -> Path:
        return self.root / "cases"

    @property
    def knowledge_dir(self) -> Path:
        return self.root / "knowledge"

    @property
    def common_knowledge_dir(self) -> Path:
        from .knowledge import COMMON_KNOWLEDGE_DIR
        return COMMON_KNOWLEDGE_DIR

    @property
    def forms_dir(self) -> Path:
        return self.root / "forms"

    @property
    def evals_dir(self) -> Path:
        return self.root / "evals"

    @property
    def config_path(self) -> Path | None:
        p = self.root / "config.json"
        return p if p.is_file() else None

    @property
    def settings_path(self) -> Path:
        """Project-level firmware + run policy live in config.json (shared by environments)."""
        return self.root / "config.json"

    def load_config_dict(self) -> dict[str, Any]:
        import json
        p = self.config_path
        if p is None:
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        return data if isinstance(data, dict) else {}

    def save_config_dict(self, data: dict[str, Any]) -> Path:
        import json
        p = self.settings_path
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return p

    def project_settings(self) -> dict[str, Any]:
        """Firmware and run_policy belong to the project and apply to every environment."""
        from .config import FirmwareConfig, normalize_run_policy
        raw = self.load_config_dict()
        fw_raw = raw.get("firmware") or {}
        fw = FirmwareConfig(**{k: v for k, v in fw_raw.items() if hasattr(FirmwareConfig, k)})
        return {
            "project": self.name,
            "config_path": str(self.settings_path),
            "firmware": {**fw.__dict__, **fw_raw},
            "run_policy": normalize_run_policy(raw.get("run_policy")),
        }

    def update_project_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        """Persist firmware / run_policy edits into the project's config.json."""
        from .config import normalize_run_policy
        raw = self.load_config_dict()
        if isinstance(data.get("firmware"), dict):
            fw = dict(raw.get("firmware") or {})
            fw.update({k: v for k, v in data["firmware"].items() if v is not None})
            raw["firmware"] = fw
        if "run_policy" in data:
            raw["run_policy"] = normalize_run_policy(data["run_policy"])
        self.save_config_dict(raw)
        return self.project_settings()

    def knowledge(self) -> KnowledgeBase | None:
        if self.knowledge_dir.is_dir() or self.common_knowledge_dir.is_dir():
            try:
                return KnowledgeBase.load_layered(self.knowledge_dir, self.common_knowledge_dir)
            except FileNotFoundError:
                return None
        return None

    def case_meta(self) -> dict[str, dict[str, Any]]:
        """Project-level case detail metadata (workspace/projects/<p>/case_meta.yaml)."""
        p = self.root / "case_meta.yaml"
        if not p.is_file():
            return {}
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except (yaml.YAMLError, OSError):
            return {}
        cases = data.get("cases", data) if isinstance(data, dict) else {}
        if isinstance(cases, list):
            return {str(c.get("name", "")): c for c in cases if isinstance(c, dict) and c.get("name")}
        if isinstance(cases, dict):
            return {str(k): v for k, v in cases.items() if isinstance(v, dict)}
        return {}

    def update_case_meta(self, case_name: str, updates: dict[str, Any]) -> dict[str, Any]:
        """Persist per-case metadata overrides (e.g. b_version) into case_meta.yaml."""
        return self.update_case_meta_batch({case_name: updates})[case_name]

    def update_case_meta_batch(self, updates_by_case: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Apply per-case metadata overrides for several cases in one file write."""
        p = self.root / "case_meta.yaml"
        data: dict[str, Any]
        if p.is_file():
            try:
                loaded = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            except (yaml.YAMLError, OSError):
                loaded = {}
            data = loaded if isinstance(loaded, dict) else {}
        else:
            data = {}
        raw_cases = data.get("cases", data) if isinstance(data, dict) else {}
        if isinstance(raw_cases, list):
            cases: dict[str, Any] = {str(c.get("name", "")): c for c in raw_cases
                                     if isinstance(c, dict) and c.get("name")}
        elif isinstance(raw_cases, dict):
            cases = {str(k): (v if isinstance(v, dict) else {}) for k, v in raw_cases.items()}
        else:
            cases = {}
        out: dict[str, dict[str, Any]] = {}
        for case_name, updates in updates_by_case.items():
            entry = dict(cases.get(case_name) or {})
            for key, value in (updates or {}).items():
                if value is None or (isinstance(value, str) and not value.strip()):
                    entry.pop(key, None)
                else:
                    entry[key] = value.strip() if isinstance(value, str) else value
            if entry:
                cases[case_name] = entry
            else:
                cases.pop(case_name, None)
            out[case_name] = entry
        data["cases"] = cases
        p.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return out

    def load_cases(self) -> CaseRegistry:
        reg = CaseRegistry()
        if not self.cases_dir.is_dir():
            return reg
        for path in sorted(self.cases_dir.glob("*.py")):
            if path.name.startswith("_"):
                continue
            mod_name = f"swarm_case_{self.name}_{path.stem}"
            spec = importlib.util.spec_from_file_location(mod_name, path)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            try:
                spec.loader.exec_module(module)
            except Exception as exc:  # noqa: BLE001
                print(f"warning: failed to load project case module {path}: {exc}")
                continue
            for value in vars(module).values():
                case_name = getattr(value, "name", None)
                if (isinstance(value, type) and issubclass(value, TestCase)
                        and value is not TestCase and value is not ShellCase
                        and case_name and case_name != "unnamed"
                        and value.__module__ == mod_name):
                    reg.add(value)
        return reg


def default_config(project: Project) -> PlatformConfig:
    """Fallback config when the project does not provide config.json."""
    return PlatformConfig(
        dut_id=f"{project.name}-SIM",
        sim={"autostart": True, "port": 0},
        targets={"ipu": TargetConfig(
            name="ipu",
            conn={"host": "127.0.0.1", "port": 2323},
            idle_resp="Huawei LiteOS #",
            send_chunk_size=64,
            send_chunk_delay=0.0,
            post_send_delay=0.01,
            read_timeout=0.3,
            hang_timeout=30,
        )},
    )


def init_project(name: str, *, root: Path | None = None, set_active: bool = True,
                 force: bool = False) -> Path:
    """Create an empty untracked project skeleton under workspace/projects/<name>."""
    ws = root or workspace_root()
    pdir = ws / "projects" / name
    if pdir.exists() and not force:
        raise FileExistsError(f"project already exists: {pdir}")
    for sub in ("cases", "knowledge/docs", "forms", "evals"):
        (pdir / sub).mkdir(parents=True, exist_ok=True)
    (pdir / "knowledge" / "project.yaml").write_text(
        yaml.safe_dump({"name": name, "chip": "", "cores": 0, "description": ""},
                       allow_unicode=True, sort_keys=False), encoding="utf-8")
    (pdir / "knowledge" / "address_map.yaml").write_text(
        yaml.safe_dump({"addresses": []}, allow_unicode=True), encoding="utf-8")
    (pdir / "knowledge" / "registers.yaml").write_text(
        yaml.safe_dump({"registers": []}, allow_unicode=True), encoding="utf-8")
    (pdir / "knowledge" / "testpoints.yaml").write_text(
        yaml.safe_dump({"testpoints": []}, allow_unicode=True), encoding="utf-8")
    cfg_path = pdir / "config.json"
    if not cfg_path.is_file():
        import json
        from dataclasses import asdict
        cfg = default_config(Project(name=name, root=pdir))
        cfg_path.write_text(json.dumps(asdict(cfg), ensure_ascii=False, indent=2), encoding="utf-8")
    if set_active:
        (ws / "project.yaml").write_text(
            yaml.safe_dump({"active": name}, allow_unicode=True, sort_keys=False),
            encoding="utf-8")
    return pdir


def load_project(name: str | None = None, *, root: Path | None = None) -> Project:
    ws = root or workspace_root()
    pname = name or active_project_name(ws)
    pdir = ws / "projects" / pname
    if not pdir.is_dir():
        raise FileNotFoundError(f"project directory not found: {pdir}")
    return Project(name=pname, root=pdir)
