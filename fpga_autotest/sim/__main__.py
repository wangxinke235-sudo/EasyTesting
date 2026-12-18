"""Run the local firmware simulator: python -m fpga_autotest.sim [--port N]."""
from __future__ import annotations

import argparse
import asyncio

from .server import serve


def main() -> None:
    parser = argparse.ArgumentParser(description="1650L_1920 IPU firmware telnet simulator")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=2323)
    args = parser.parse_args()
    asyncio.run(serve(args.host, args.port))


if __name__ == "__main__":
    main()
