"""Real Mosquitto broker + Publisher + simulated thermostat."""

import asyncio
import contextlib
import json
import os
import shutil
import socket
import subprocess
import time

import aiomqtt
import pytest

from local_infinitude.ha import Publisher

from .helpers import stack, wait_for

MOSQ = shutil.which("mosquitto") or "/usr/sbin/mosquitto"
pytestmark = pytest.mark.skipif(not os.path.exists(MOSQ), reason="mosquitto not installed")


@contextlib.contextmanager
def broker():
    """Throw-away Mosquitto on a free port. No config file: distro AppArmor profiles can
    refuse to read one from /tmp, and `-p` on 2.x defaults to anonymous, local-only access."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    p = subprocess.Popen([MOSQ, "-p", str(port)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True)
    try:
        for _ in range(100):
            if p.poll() is not None:
                break
            try:
                socket.create_connection(("127.0.0.1", port), 0.1).close()
                break
            except OSError:
                time.sleep(0.1)
        else:
            p.terminate()
        if p.poll() is not None:
            raise RuntimeError(f"mosquitto did not start (exit {p.returncode}): {p.stdout.read()}")
        yield port
    finally:
        if p.poll() is None:
            p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
        p.stdout.close()


def test_discovery_state_and_commands():
    async def go(port):
        async with stack(mqtt_broker=f"127.0.0.1:{port}", mqtt_topic="li", mqtt_instance_id="li") \
                as (sim, bus, ctl):
            pub = asyncio.create_task(Publisher(ctl.cfg, ctl).run())
            got: dict[str, str] = {}

            async with aiomqtt.Client("127.0.0.1", port) as c:
                await c.subscribe("#")

                async def collect():
                    async for m in c.messages:
                        got[str(m.topic)] = m.payload.decode()
                col = asyncio.create_task(collect())
                try:
                    await wait_for(lambda: got.get("li/zone/1/temp_high") == "78"
                                   and got.get("li/availability") == "online"
                                   and "li/sensor/odu_superheat_actual_f" in got, timeout=8)
                    clim = json.loads(got["homeassistant/climate/li/zone1/config"])
                    assert clim["modes"] == ["off", "heat", "cool", "heat_cool"]
                    assert clim["fan_modes"] == ["auto", "low", "medium", "high"]
                    assert {"schedule", "home", "away", "sleep", "wake", "hold", "hold_until"} \
                        <= set(clim["preset_modes"])
                    assert clim["availability_topic"] == "li/availability"
                    cfgs = [t for t in got if t.startswith("homeassistant/sensor/li/")]
                    assert len(cfgs) >= 12
                    assert got["li/zone/1/mode"] == "heat_cool" and got["li/zone/1/action"] == "idle"

                    # HA -> bridge: set the cool setpoint, bus write must land fast
                    await c.publish("li/zone/1/temp_high/set", "80")
                    await wait_for(lambda: sim.cool[0] == 80, timeout=2)
                    await wait_for(lambda: got["li/zone/1/temp_high"] == "80", timeout=2)
                    await c.publish("li/zone/1/preset/set", "away")
                    await wait_for(lambda: sim.heat[0] == 62 and sim.holding & 1, timeout=3)
                    await c.publish("li/zone/1/mode/set", "off")
                    await wait_for(lambda: sim.mode == 5, timeout=3)
                    await c.publish("li/zone/1/fan/set", "medium")
                    await wait_for(lambda: sim.fan[0] == 2, timeout=3)
                finally:
                    col.cancel()
                    pub.cancel()
                    await asyncio.gather(col, pub, return_exceptions=True)

    with broker() as port:
        asyncio.run(asyncio.wait_for(go(port), 40))


def test_last_will_marks_offline_when_bridge_dies():
    async def go(port):
        async with stack(mqtt_broker=f"127.0.0.1:{port}", mqtt_topic="li", mqtt_instance_id="li") \
                as (sim, bus, ctl):
            pub = asyncio.create_task(Publisher(ctl.cfg, ctl).run())
            got = {}
            async with aiomqtt.Client("127.0.0.1", port) as c:
                await c.subscribe("li/availability")

                async def collect():
                    async for m in c.messages:
                        got["a"] = m.payload.decode()
                col = asyncio.create_task(collect())
                await wait_for(lambda: got.get("a") == "online", timeout=8)
                sim.server.close()
                for w in list(sim._writers):
                    w.close()
                await wait_for(lambda: got.get("a") == "offline", timeout=15)
                col.cancel(); pub.cancel()
                await asyncio.gather(col, pub, return_exceptions=True)

    with broker() as port:
        asyncio.run(asyncio.wait_for(go(port), 40))


def test_low_and_high_from_ha_become_one_write():
    """HA publishes temp_low/set and temp_high/set back to back; the thermostat dropped the first of
    two overlapping writes on real hardware, so they must reach the bus as a single write."""
    async def go(port):
        async with stack(mqtt_broker=f"127.0.0.1:{port}", mqtt_topic="li", mqtt_instance_id="li") \
                as (sim, bus, ctl):
            pub = asyncio.create_task(Publisher(ctl.cfg, ctl).run())
            async with aiomqtt.Client("127.0.0.1", port) as c:
                try:
                    await wait_for(lambda: "zone/1/temp_high" in ctl.snapshot() and ctl.bus_ok, timeout=8)
                    await asyncio.sleep(0.5)
                    await c.publish("li/zone/1/temp_low/set", "66")
                    await c.publish("li/zone/1/temp_high/set", "79")
                    await wait_for(lambda: sim.heat[0] == 66 and sim.cool[0] == 79, timeout=3)
                    zone_writes = [(r, f) for r, f, _ in sim.writes if r == 0x3B03]
                    assert zone_writes == [(0x3B03, 0x0C)], zone_writes
                finally:
                    pub.cancel()
                    await asyncio.gather(pub, return_exceptions=True)

    with broker() as port:
        asyncio.run(asyncio.wait_for(go(port), 40))
