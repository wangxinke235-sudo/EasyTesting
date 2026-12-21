"""Web workbench for FPGA automated testing (stdlib HTTP server + single-page UI)."""
from .server import AgentService, serve_web

__all__ = ["AgentService", "serve_web"]
