"""Shared runtime environment helpers: simulator startup and target redirection."""
from __future__ import annotations

from typing import Any

from .config import PlatformConfig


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
    for tc in config.targets.values():
        tc.conn["host"] = "127.0.0.1"
        tc.conn["port"] = sim.port
        tc.conn.setdefault("connect_minwait", 0.1)
        tc.read_timeout = min(tc.read_timeout, 0.4)
        tc.post_send_delay = min(tc.post_send_delay, 0.01)
        tc.send_chunk_size = max(tc.send_chunk_size, 64)
    return sim
