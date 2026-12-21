"""Firmware workflow for the 1650L_1920 low-power IPU firmware.

Covers: build (make -C build with Kconfig preset), image verify, flash
(FTP upload + console load, or simulator `simctl load`), and environment reset
(HTTP reset hook when configured, otherwise a console reboot wait).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Awaitable

import requests

from .config import FirmwareConfig
from .target_machine import TargetMachine

log = logging.getLogger(__name__)


@dataclass
class FirmwareImage:
    path: Path
    size: int
    sha256: str


class FirmwareError(RuntimeError):
    pass


class FirmwareWorkflow:
    def __init__(self, cfg: FirmwareConfig, *, repo_root: Path | None = None) -> None:
        self.cfg = cfg
        self.repo_root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[3]
        self.repo_dir = (self.repo_root / cfg.repo_dir).resolve()

    # ---- build -----------------------------------------------------------
    def build(self, *, defconfig: str | None = None, timeout: int = 900) -> FirmwareImage:
        """Load defconfig and build. Serial by design (shares out/)."""
        dc = defconfig or self.cfg.defconfig
        build_dir = self.repo_dir / "build"
        if not build_dir.is_dir():
            raise FirmwareError(f"firmware build dir not found: {build_dir}")
        cmds = [
            ["make", "-C", str(build_dir), f"DEFCONFIG={dc}", "defconfig"],
            ["make", "-C", str(build_dir), "-j2"],
        ]
        for cmd in cmds:
            log.info("run: %s", " ".join(cmd))
            proc = subprocess.run(cmd, cwd=self.repo_dir, capture_output=True, text=True,
                                  timeout=timeout)
            if proc.returncode != 0:
                tail = (proc.stdout + proc.stderr)[-2000:]
                raise FirmwareError(f"build failed ({proc.returncode}): {' '.join(cmd)}\n{tail}")
        return self.verify_artifact()

    def verify_artifact(self) -> FirmwareImage:
        p = (self.repo_root / self.cfg.artifacts_dir / self.cfg.artifact_name).resolve()
        if not p.is_file():
            p = (self.repo_dir / "out" / self.cfg.artifact_name).resolve()
        if not p.is_file():
            raise FirmwareError(f"firmware artifact missing: {self.cfg.artifact_name}")
        data = p.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if len(data) != 262144:
            log.warning("artifact size %d != 262144 (expected dd-truncated image)", len(data))
        return FirmwareImage(p, len(data), sha)

    # ---- flash -----------------------------------------------------------
    async def flash(self, target: TargetMachine, image: FirmwareImage | None = None,
                    *, ftp: dict[str, str] | None = None) -> dict[str, Any]:
        img = image or self.verify_artifact()
        # Simulated target supports a control channel; real FPGA uses FTP+load command.
        info = await target.run_command("simctl info", timeout=5)
        if any("loaded:" in line for line in info):
            out = await target.run_command(f"simctl load {img.path} {img.size} {img.sha256}", timeout=10)
            if not any("OK" == line.strip() for line in out):
                raise FirmwareError(f"simctl load failed: {out}")
            # verify readback
            rb = await target.run_command("simctl info", timeout=5)
            line = next((l for l in rb if "loaded:" in l), "")
            if str(img.size) not in line or img.sha256[:16] not in line:
                raise FirmwareError(f"flash readback mismatch: {line}")
            return {"mode": "sim", "path": str(img.path), "size": img.size, "sha256": img.sha256, "readback": line}
        return await self._flash_real(target, img, ftp or {})

    async def _flash_real(self, target: TargetMachine, img: FirmwareImage,
                          ftp: dict[str, str]) -> dict[str, Any]:
        if not ftp.get("host"):
            raise FirmwareError("real FPGA flash requires ftp.{host,user,passwd} in config")
        if not self.cfg.load_command:
            raise FirmwareError(
                "real FPGA flash requires firmware.load_command "
                "(placeholders: {remote} {addr} {size} {sha256} {name})"
            )
        remote_dir = self.cfg.remote_dir.rstrip("/") or "/"
        remote_name = self.cfg.remote_name or img.path.name
        remote = f"{remote_dir}/{remote_name}"
        await asyncio.to_thread(self._ftp_upload, img.path, remote, ftp)
        cmd = self.cfg.load_command.format(
            remote=remote, addr=self.cfg.load_addr, size=img.size, sha256=img.sha256,
            name=remote_name,
        )
        out = await target.run_command(cmd, timeout=max(60, self.cfg.load_timeout))
        if not any(("OK" in l) or ("ok" in l) for l in out):
            raise FirmwareError(f"console load command failed: {cmd}\n{out}")
        readback = ""
        if self.cfg.verify_command:
            vcmd = self.cfg.verify_command.format(
                remote=remote, addr=self.cfg.load_addr, size=img.size, sha256=img.sha256,
            )
            rb = await target.run_command(vcmd, timeout=30)
            readback = " | ".join(rb)
            expect = self.cfg.verify_expect or img.sha256[:16]
            if expect and expect not in readback:
                raise FirmwareError(f"flash readback mismatch: expected {expect!r}, got {readback!r}")
        return {
            "mode": "fpga", "path": str(img.path), "remote": remote,
            "size": img.size, "sha256": img.sha256,
            "addr": self.cfg.load_addr, "readback": readback,
        }

    @staticmethod
    def _ftp_upload(local: Path, remote: str, ftp: dict[str, str]) -> None:
        from ftplib import FTP, error_perm
        host = ftp.get("host", "")
        port = int(ftp.get("port", 21) or 21)
        user = ftp.get("user", "anonymous")
        passwd = ftp.get("passwd", "")
        remote_dir, _, remote_file = remote.rpartition("/")
        conn = FTP()
        try:
            conn.connect(host, port, timeout=30)
            conn.login(user, passwd)
            if remote_dir:
                try:
                    conn.cwd(remote_dir)
                except error_perm:
                    conn.mkd(remote_dir)
                    conn.cwd(remote_dir)
            with local.open("rb") as fp:
                conn.storbinary(f"STOR {remote_file}", fp)
        except Exception as exc:  # noqa: BLE001
            raise FirmwareError(f"FTP upload to {host}{remote} failed: {exc}") from exc
        finally:
            try:
                conn.quit()
            except Exception:
                pass

    # ---- reset -----------------------------------------------------------
    async def reset(self, target: TargetMachine, reset_url: str = "", timeout: int = 60) -> bool:
        if reset_url:
            resp = await asyncio.to_thread(requests.post, reset_url, timeout=15)
            if not resp.ok:
                raise FirmwareError(f"reset hook failed: HTTP {resp.status_code}")
        else:
            # console-level reboot: send reboot and wait for password/OS prompt if any.
            await target.run_command("reboot", ignore_resp=True, timeout=10)
        return await self.wait_ready(target, timeout=timeout)

    @staticmethod
    async def wait_ready(target: TargetMachine, timeout: int = 60) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if await target.is_ready(timeout=min(5, timeout)):
                return True
            await asyncio.sleep(0.5)
        return False
