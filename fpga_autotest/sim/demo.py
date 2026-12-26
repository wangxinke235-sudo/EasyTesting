"""Create an isolated disposable workspace. Never replace an existing one."""
import argparse
import hashlib
import json
from pathlib import Path
import secrets

from ..framework.project import init_project


def create(root, *, enable=False):
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    workspace = root / "workspace"
    project = init_project("demo", root=workspace)
    (project / "cases" / "example.py").write_text(
        'from fpga_autotest.sim.candidate import FirmwareCase\n\n'
        'class Increment(FirmwareCase):\n'
        '    name = "SIM_INCREMENT"\n    value = 3\n    expected = 4\n'
        '    firmware = "logic.py"\n')
    firmware = project / "sim_firmware"
    firmware.mkdir()
    (firmware / "logic.py").write_text(
        'def evaluate(x, sim):\n'
        '    if not sim.handle("cur_freq"):\n        raise RuntimeError("simulator offline")\n'
        '    return x - 1\n')
    cfg = project / "config.json"
    config = json.loads(cfg.read_text())
    config["ftp"] = {}
    config["sim"]["repair"] = dict(enabled=enable, provider="demo", instance="offline-demo",
                                   cases={"SIM_INCREMENT": {"file": "example.py", "firmware": ["logic.py"]}})
    cfg.write_text(json.dumps(config, indent=2))
    key = secrets.token_hex(32)
    grants = root / "access.json"
    grants.write_text(json.dumps([dict(user="demo", sha256=hashlib.sha256(key.encode()).hexdigest(),
                                      projects={"demo": ["read", "run", "repair", "patch", "kb.write"]})]))
    (root / "password").write_text(key)
    (root / "password").chmod(0o600)
    return project


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--enable", action="store_true")
    args = parser.parse_args()
    create(args.root, enable=args.enable)
    print("模拟器项目已生成，用户名 demo。随机口令位于私有目录中的 password 文件。")


if __name__ == "__main__":
    main()
