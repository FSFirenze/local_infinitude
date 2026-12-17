from __future__ import annotations

import asyncio
import contextlib
import time

from local_infinitude.bus import Bus
from local_infinitude.config import Config
from local_infinitude.controller import Controller

from .sim import SimThermostat


def make_cfg(port: int, **kw) -> Config:
    base = dict(serial_socket=f"127.0.0.1:{port}", poll_thermostat=0.3, poll_equipment=0.3,
                emulate_sam=True, probe_delay=0.5, bus_idle_ms=5, read_timeout_ms=300, ack_timeout_ms=300)
    base.update(kw)
    return Config(**base)


async def wait_for(pred, timeout: float = 5.0, step: float = 0.01) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return
        await asyncio.sleep(step)
    raise AssertionError("condition not reached in time")


@contextlib.asynccontextmanager
async def stack(sim: SimThermostat | None = None, **cfg_kw):
    """Simulated thermostat + Bus + Controller, polling like the real service."""
    sim = sim or SimThermostat()
    port = await sim.start()
    cfg = make_cfg(port, **cfg_kw)
    bus = Bus(cfg)
    ctl = Controller(cfg, bus)
    tasks = [asyncio.create_task(bus.run()), asyncio.create_task(bus.tx_loop()),
             asyncio.create_task(ctl.poll_loop())]
    try:
        yield sim, bus, ctl
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await sim.stop()
