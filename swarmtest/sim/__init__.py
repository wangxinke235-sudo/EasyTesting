"""Local Telnet firmware simulator for the 1650L_1920 low-power IPU firmware.

Mirrors the shell command set and output formats implemented in
LowPower/Kunpeng/1650_V200 (branch 1650L_1920/main), so the test cases can be
developed and regression-tested without physical FPGA hardware.
"""
from .server import FirmwareSim, SimState, serve

__all__ = ["FirmwareSim", "SimState", "serve"]
