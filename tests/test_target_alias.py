"""Target alias resolution: `ap` and `cpu` are interchangeable names."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from swarmtest.cases.iautos_compat import IAutosCaseBase
from swarmtest.framework import case as case_mod
from swarmtest.framework.case import StepLogger, TestContext
from swarmtest.framework.config import PlatformConfig, TargetConfig
from swarmtest.framework.runtime_env import prepare_sim


def _tc(host: str = "10.0.0.1", port: int = 10004, name: str = "cpu") -> TargetConfig:
    return TargetConfig(
        name=name,
        conn={"host": host, "port": port, "connect_minwait": 0.1},
        idle_resp="# ",
        send_chunk_size=64,
        post_send_delay=0.01,
        read_timeout=0.3,
        hang_timeout=30,
    )


class _FakeTarget:
    def __init__(self, cfg: TargetConfig) -> None:
        self.name = cfg.name
        self.idle_resp = cfg.idle_resp
        self.conn = dict(cfg.conn)
        self.commands: list[str] = []
        self.logger = None

    def set_idle_resp(self, prompt: str) -> None:
        self.idle_resp = prompt

    async def is_ready(self, timeout: float = 10) -> bool:
        return True

    async def run_command(self, cmd: str, timeout: int = 15, ignore_resp: bool = False):
        self.commands.append(cmd)
        return []

    async def disconnect(self) -> None:
        pass


def test_platform_config_target_alias_both_directions() -> None:
    cpu_only = PlatformConfig(targets={"cpu": _tc(name="cpu")})
    assert cpu_only.target("ap") is cpu_only.targets["cpu"]
    assert cpu_only.has_target("ap") and cpu_only.has_target("cpu")

    ap_only = PlatformConfig(targets={"ap": _tc(name="ap")})
    assert ap_only.target("cpu") is ap_only.targets["ap"]
    assert ap_only.has_target("cpu") and ap_only.has_target("ap")

    both = PlatformConfig(targets={"cpu": _tc(name="cpu"), "ap": _tc(name="ap", port=10005)})
    assert both.target("cpu") is both.targets["cpu"]
    assert both.target("ap") is both.targets["ap"]

    none = PlatformConfig(targets={"ipu": _tc(name="ipu")})
    assert not none.has_target("ap") and not none.has_target("cpu")
    with pytest.raises(KeyError):
        none.target("ap")


@pytest.mark.asyncio
async def test_context_target_alias_shares_one_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[TargetConfig] = []

    async def fake_create(cfg: TargetConfig):
        created.append(cfg)
        return _FakeTarget(cfg)

    monkeypatch.setattr(case_mod, "create_target", fake_create)
    cfg = PlatformConfig(targets={"cpu": _tc(name="cpu")})
    logger = StepLogger(tmp_path / "run.log")
    try:
        ctx = TestContext(config=cfg, case_name="T", run_dir=tmp_path, logger=logger)
        a = await ctx.target("ap")
        b = await ctx.target("cpu")
        c = await ctx.target("ap")
        assert a is b is c
        assert len(created) == 1
        assert created[0].name == "cpu"
        await ctx.close_targets()
    finally:
        logger.close()


@pytest.mark.asyncio
async def test_autos_case_setup_resolves_aliased_required_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_create(cfg: TargetConfig):
        return _FakeTarget(cfg)

    monkeypatch.setattr(case_mod, "create_target", fake_create)

    class ApCase(IAutosCaseBase):
        name = "ALIAS_AP_CASE"
        required_targets = ("ap",)

        async def run(self) -> None:
            pass

    cfg = PlatformConfig(sim={"active": True}, targets={"cpu": _tc(name="cpu")})
    logger = StepLogger(tmp_path / "run.log")
    try:
        ctx = TestContext(config=cfg, case_name="ALIAS_AP_CASE", run_dir=tmp_path, logger=logger)
        case = ApCase(ctx)
        await case.setup()
        assert set(case.targets) == {"ap"}
        assert case.ap is case.targets["ap"]
        await case.run()
        await ctx.close_targets()
    finally:
        logger.close()


@pytest.mark.asyncio
async def test_prepare_sim_exposes_cpu_alias(tmp_path: Path) -> None:
    cfg = PlatformConfig(
        sim={"autostart": True, "port": 0},
        targets={"ipu": _tc(name="ipu", port=2323)},
    )
    sim = await prepare_sim(cfg, force_sim=True)
    try:
        assert cfg.has_target("ap")
        assert cfg.target("cpu") is cfg.targets["ap"]
        assert cfg.target("cpu").conn["host"] == "127.0.0.1"
    finally:
        await sim.stop()


def test_standalone_config_alias() -> None:
    from swarmtest import standalone_runtime as sr

    cfg = sr.PlatformConfig(targets={"cpu": sr.TargetConfig(name="cpu", conn={}, idle_resp="# ")})
    assert cfg.target("ap") is cfg.targets["cpu"]
    assert cfg.has_target("ap")
    cfg2 = sr.PlatformConfig(targets={"ap": sr.TargetConfig(name="ap", conn={}, idle_resp="# ")})
    assert cfg2.target("cpu") is cfg2.targets["ap"]
