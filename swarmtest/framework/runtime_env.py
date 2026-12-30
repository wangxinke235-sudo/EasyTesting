"""Shared runtime environment helpers: simulator startup and target redirection."""
from __future__ import annotations

from typing import Any

from .config import PlatformConfig, TargetConfig

SIM_PROMPT = "Huawei LiteOS #"
_SIM_ALIASES = ("ap", "bmc", "vtof1")


async def prepare_sim(config: PlatformConfig, *, force_sim: bool = False) -> Any:
    """Start the local simulator when requested/configured and redirect targets to it.

    Returns the running SimServer (or None when hardware mode is used).
    """
    if not (force_sim or config.sim.get("autostart")):
        return None
    from ..sim.server import SimServer

    port = int(config.sim.get("port", 2323))
    sim = SimServer(host="127.0.0.1", port=port,
                    faults=config.sim.get("faults") or None)
    await sim.start()
    config.sim["active"] = True
    for tc in config.targets.values():
        tc.conn["host"] = "127.0.0.1"
        tc.conn["port"] = sim.port
        tc.conn.setdefault("connect_minwait", 0.1)
        tc.protocol = "telnet"
        tc.auth = {}
        tc.idle_resp = SIM_PROMPT
        tc.read_timeout = min(tc.read_timeout, 0.4)
        tc.post_send_delay = 0.0
        tc.send_chunk_delay = 0.0
        tc.send_chunk_size = max(tc.send_chunk_size, 64)
    for name in _SIM_ALIASES:
        if name in config.targets:
            continue
        config.targets[name] = TargetConfig(
            name=name,
            conn={"host": "127.0.0.1", "port": sim.port, "connect_minwait": 0.1},
            idle_resp=SIM_PROMPT,
            protocol="telnet",
            send_chunk_size=64,
            post_send_delay=0.0,
            send_chunk_delay=0.0,
            read_timeout=0.4,
        )
    return sim
