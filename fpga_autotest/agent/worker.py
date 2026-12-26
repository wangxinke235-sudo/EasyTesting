"""Only launched by sandbox.execute, inside a private mount and PID namespace."""
import asyncio
import contextlib
import io
import json
import os
import resource
import runpy
import socket
import sys
from pathlib import Path

for kind, limit in [(resource.RLIMIT_AS, 512 << 20), (resource.RLIMIT_FSIZE, 1 << 20),
                    (resource.RLIMIT_NOFILE, 64), (resource.RLIMIT_CPU, 20),
                    (resource.RLIMIT_CORE, 0)]:
    resource.setrlimit(kind, (limit, limit))

sys.path[:0] = ["/app", "/deps"]
from fpga_autotest.sim.server import FirmwareSim
from fpga_autotest.framework.config import PlatformConfig
from fpga_autotest.framework.engine import TestEngine
from fpga_autotest.framework.case import TestCase


class Console:
    idle_resp = "Huawei LiteOS #"

    def __init__(self, sim):
        self.sim = sim

    async def is_ready(self, **kwargs):
        return True

    async def disconnect(self):
        pass

    async def run_command(self, command, **kwargs):
        return self.sim.handle(command)


async def main(req):
    try:
        socket.socket()
    except PermissionError:
        pass
    else:
        raise RuntimeError("network available")
    if os.getuid() == 0 or any(Path(x).exists() for x in ("/proc", "/dev", "/home", "/workspace")):
        raise RuntimeError("invalid mounts")
    if req["mode"] == "check":
        sim = FirmwareSim()
        return {"isolated": bool(sim.handle("cur_freq")) and not sim.state.loaded_image}
    ticket = req["access"]
    if req["mode"] == "repair":
        if (ticket["source"] not in ("manual", "chat", "repair") or ticket["actions"] != ["read"]
                or ticket["environment"] != "sim" or not ticket["task"] or not ticket["project"]):
            raise RuntimeError("invalid context")
        from fpga_autotest.sim.candidate import observe
        return observe(Path("/input"), req["file"])
    if (ticket["source"] != "chat" or set(ticket["actions"]) != {"read", "run"}
            or ticket["environment"] != "sim" or not ticket["task"] or not ticket["project"]):
        raise RuntimeError("invalid context")
    path = Path("/input") / req["file"]
    sys.path.append(str(path.parent))
    module = runpy.run_path(str(path))
    cls = next(c for c in module.values() if isinstance(c, type) and issubclass(c, TestCase)
               and c.name == req["name"])
    sim = FirmwareSim()
    config = PlatformConfig(ftp={}, case_options={"retries": req["retries"]})
    engine = TestEngine(config, Path("/tmp/runs"), targets={"ipu": Console(sim)})
    try:
        return (await engine.run_case(cls)).to_dict()
    finally:
        engine.close()


if __name__ == "__main__":
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            output = asyncio.run(main(json.load(sys.stdin)))
        print(json.dumps(output))
    except Exception:
        print('{"error_code":"WORKER_FAILED"}')
