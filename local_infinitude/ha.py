"""Home Assistant over MQTT: discovery, state publishing, command handling.

One ``climate`` entity per zone (mode, fan, presets, setpoints, action), plus
separate ``sensor`` entities for everything else and a ``number`` for the
hold_until duration. Works with Mosquitto or any broker HA is connected to.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

import aiomqtt

from . import __version__
from .config import Config
from .controller import CommandError, Controller

log = logging.getLogger(__name__)

PRESETS = ["schedule", "home", "away", "sleep", "wake", "hold", "hold_until"]
MODES = ["off", "heat", "cool", "heat_cool"]
FANS = ["auto", "low", "medium", "high"]

# key, name, unit, device_class, icon.  Delta-T values deliberately carry no
# device_class so Home Assistant never offset-converts them between F and C.
EQUIPMENT_SENSORS = [
    ("idu_blower_rpm", "Indoor blower speed", "rpm", None, "mdi:fan"),
    ("idu_airflow_cfm", "Indoor airflow", "ft³/min", "volume_flow_rate", None),
    ("idu_furnace_stage", "Furnace stage", None, None, "mdi:fire"),
    ("odu_outdoor_temp_f", "ODU outdoor temperature", "°F", "temperature", None),
    ("odu_coil_temp_f", "ODU coil temperature", "°F", "temperature", None),
    ("odu_suction_temp_f", "ODU suction temperature", "°F", "temperature", None),
    ("odu_discharge_temp_f", "ODU discharge temperature", "°F", "temperature", None),
    ("odu_subcooling_degf_int", "ODU subcooling (integer)", "°F", None, "mdi:thermometer-lines"),
    ("odu_subcooling_actual_f", "ODU subcooling", "°F", None, "mdi:thermometer-lines"),
    ("odu_superheat_actual_f", "ODU superheat", "°F", None, "mdi:thermometer-lines"),
    ("odu_suction_pressure_psi", "ODU suction pressure", "psi", "pressure", None),
    ("odu_compressor_speed_rpm", "Compressor speed", "rpm", None, "mdi:engine"),
    ("odu_compressor_target_rpm", "Compressor target speed", "rpm", None, "mdi:engine"),
    ("odu_compressor_frequency_hz", "Compressor frequency", "Hz", "frequency", None),
    ("odu_compressor_stage", "Compressor stage", None, None, "mdi:engine"),
]


def _device(cfg: Config) -> dict:
    return {"identifiers": [cfg.mqtt_instance_id], "name": cfg.mqtt_device_name,
            "manufacturer": "Carrier / Bryant", "model": "Infinity / Evolution thermostat (ABCD bus)",
            "sw_version": f"local_infinitude {__version__}"}


def discovery_messages(cfg: Config, ctl: Controller) -> list[tuple[str, dict]]:
    """Every discovery (topic, payload) pair for the current configuration and unit."""
    base, iid, prefix = cfg.mqtt_topic, cfg.mqtt_instance_id, cfg.mqtt_prefix
    avail = f"{base}/availability"
    unit = "°C" if ctl.metric else "°F"
    lo, hi = ctl.temp_limits

    def common(key: str, name: str) -> dict:
        return {"name": name, "unique_id": f"{iid}_{key}", "device": _device(cfg),
                "availability_topic": avail}

    msgs: list[tuple[str, dict]] = []
    for z in cfg.zones:
        zb = f"{base}/zone/{z}"
        zname = f"Zone {z}" if len(cfg.zones) > 1 else "Thermostat"
        climate = common(f"zone{z}_climate", zname) | {
            "modes": MODES,
            "mode_state_topic": f"{zb}/mode", "mode_command_topic": f"{zb}/mode/set",
            "fan_modes": FANS,
            "fan_mode_state_topic": f"{zb}/fan", "fan_mode_command_topic": f"{zb}/fan/set",
            "preset_modes": PRESETS,
            "preset_mode_state_topic": f"{zb}/preset", "preset_mode_command_topic": f"{zb}/preset/set",
            "temperature_state_topic": f"{zb}/temp", "temperature_command_topic": f"{zb}/temp/set",
            "temperature_low_state_topic": f"{zb}/temp_low",
            "temperature_low_command_topic": f"{zb}/temp_low/set",
            "temperature_high_state_topic": f"{zb}/temp_high",
            "temperature_high_command_topic": f"{zb}/temp_high/set",
            "current_temperature_topic": f"{zb}/current_temp",
            "current_humidity_topic": f"{zb}/humidity",
            "action_topic": f"{zb}/action",
            "temperature_unit": ctl.unit, "min_temp": lo, "max_temp": hi,
            "temp_step": 1, "precision": 1.0,
        }
        msgs.append((f"{prefix}/climate/{iid}/zone{z}/config", climate))

        for key, name, topic, u, dc, extra in (
            ("current_temp", f"{zname} temperature", "current_temp", unit, "temperature", {}),
            ("humidity_pct", f"{zname} humidity", "humidity", "%", "humidity", {}),
            ("target_temp_low", f"{zname} heat setpoint", "temp_low", unit, "temperature", {}),
            ("target_temp_high", f"{zname} cool setpoint", "temp_high", unit, "temperature", {}),
            ("hold_remaining", f"{zname} hold remaining", "hold_remaining", "min", None,
             {"icon": "mdi:timer-outline"}),
        ):
            p = common(f"zone{z}_{key}", name) | {
                "state_topic": f"{zb}/{topic}", "unit_of_measurement": u,
                "state_class": "measurement"} | extra
            if dc:
                p["device_class"] = dc
            msgs.append((f"{prefix}/sensor/{iid}/zone{z}_{key}/config", p))

        msgs.append((f"{prefix}/number/{iid}/zone{z}_hold_minutes/config",
                     common(f"zone{z}_hold_minutes", f"{zname} hold_until duration") | {
                         "state_topic": f"{zb}/hold_minutes", "command_topic": f"{zb}/hold_minutes/set",
                         "min": 15, "max": 1425, "step": 15, "mode": "box",
                         "unit_of_measurement": "min", "icon": "mdi:timer-cog-outline"}))

    outdoor = common("outdoor_temp", "Outdoor temperature (thermostat)") | {
        "state_topic": f"{base}/sensor/outdoor_temp", "unit_of_measurement": unit,
        "device_class": "temperature", "state_class": "measurement"}
    msgs.append((f"{prefix}/sensor/{iid}/outdoor_temp/config", outdoor))

    for key, name, u, dc, icon in EQUIPMENT_SENSORS:
        p = common(key, name) | {"state_topic": f"{base}/sensor/{key}", "state_class": "measurement"}
        if u:
            p["unit_of_measurement"] = u
        if dc:
            p["device_class"] = dc
        if icon:
            p["icon"] = icon
        msgs.append((f"{prefix}/sensor/{iid}/{key}/config", p))
    return msgs


_CMD = re.compile(r"/zone/(\d)/(mode|fan|preset|temp|temp_low|temp_high|hold_minutes)/set$")


async def handle_command(ctl: Controller, zone: int, name: str, payload: str) -> None:
    try:
        if name == "mode":
            await ctl.set_mode(payload)
        elif name == "fan":
            await ctl.set_fan(zone, payload)
        elif name == "preset":
            await ctl.set_preset(zone, payload)
        elif name == "temp":
            await ctl.set_temp(zone, float(payload))
        elif name == "temp_low":
            await ctl.set_temp_low(zone, float(payload))
        elif name == "temp_high":
            await ctl.set_temp_high(zone, float(payload))
        elif name == "hold_minutes":
            ctl.set_hold_minutes(zone, float(payload))
    except (CommandError, ValueError) as exc:
        log.warning("command zone %d %s=%r failed: %s", zone, name, payload, exc)
        ctl.changed.set()          # republish the true state so the UI snaps back


class SetpointCoalescer:
    """HA publishes temp_low/set and temp_high/set a few ms apart. Collect them for a moment and
    send one write, so the thermostat does not see two overlapping zone writes."""

    def __init__(self, ctl: Controller, delay_ms: int) -> None:
        self.ctl, self.delay = ctl, delay_ms / 1000.0
        self._buf: dict[int, dict[str, float]] = {}
        self._tasks: dict[int, asyncio.Task] = {}

    def submit(self, zone: int, name: str, payload: str) -> None:
        if self.delay <= 0:
            asyncio.get_running_loop().create_task(handle_command(self.ctl, zone, name, payload))
            return
        try:
            value = float(payload)
        except ValueError:
            log.warning("command zone %d %s=%r ignored: not a number", zone, name, payload)
            return
        self._buf.setdefault(zone, {})[name] = value
        if zone not in self._tasks:
            self._tasks[zone] = asyncio.get_running_loop().create_task(self._flush(zone))

    async def _flush(self, zone: int) -> None:
        await asyncio.sleep(self.delay)
        items = self._buf.pop(zone, {})
        self._tasks.pop(zone, None)
        try:
            await self.ctl.set_setpoints(zone, low=items.get("temp_low"), high=items.get("temp_high"))
        except CommandError as exc:
            log.warning("setpoint command zone %d %s failed: %s", zone, items, exc)
            self.ctl.changed.set()


class Publisher:
    def __init__(self, cfg: Config, ctl: Controller) -> None:
        self.cfg, self.ctl = cfg, ctl
        self.base = cfg.mqtt_topic
        self.last: dict[str, str] = {}
        self._disc_unit: str | None = None
        self._online: bool | None = None
        self._coalescer = SetpointCoalescer(ctl, cfg.setpoint_coalesce_ms)

    async def _publish_discovery(self, client: aiomqtt.Client) -> None:
        for topic, payload in discovery_messages(self.cfg, self.ctl):
            await client.publish(topic, json.dumps(payload), retain=True)
        self._disc_unit = self.ctl.unit

    async def _publish_loop(self, client: aiomqtt.Client) -> None:
        ctl = self.ctl
        while True:
            try:
                await asyncio.wait_for(ctl.changed.wait(), 5.0)
            except asyncio.TimeoutError:
                pass
            ctl.changed.clear()
            await asyncio.sleep(0.02)                    # coalesce a burst of frames
            if ctl.unit != self._disc_unit:
                await self._publish_discovery(client)
            snap = ctl.snapshot()
            if any(self.last.get(k) != v for k, v in snap.items() if k.endswith("/mode")):
                # HA drops its setpoints on a mode switch and does not re-read retained
                # topics: resend them even though their values did not change.
                for k in [k for k in self.last if k.rsplit("/", 1)[-1] in ("temp", "temp_low", "temp_high")]:
                    del self.last[k]
            for suffix, payload in snap.items():
                if self.last.get(suffix) != payload:
                    await client.publish(f"{self.base}/{suffix}", payload, retain=True)
                    self.last[suffix] = payload
            ok = ctl.bus_ok
            if ok != self._online:
                self._online = ok
                await client.publish(f"{self.base}/availability",
                                     "online" if ok else "offline", retain=True)

    async def _command_loop(self, client: aiomqtt.Client) -> None:
        async for message in client.messages:
            m = _CMD.search(str(message.topic))
            if not m:
                continue
            payload = message.payload.decode(errors="replace").strip() \
                if isinstance(message.payload, (bytes, bytearray)) else str(message.payload)
            zone, name = int(m.group(1)), m.group(2)
            if name in ("temp_low", "temp_high"):
                self._coalescer.submit(zone, name, payload)
            else:
                asyncio.get_running_loop().create_task(handle_command(self.ctl, zone, name, payload))

    async def run(self) -> None:
        cfg = self.cfg
        host, port = cfg.mqtt_host_port
        avail = f"{self.base}/availability"
        while True:
            try:
                async with aiomqtt.Client(
                        hostname=host, port=port, username=cfg.mqtt_user or None,
                        password=cfg.mqtt_pass or None, identifier=cfg.mqtt_instance_id,
                        keepalive=30, will=aiomqtt.Will(avail, "offline", retain=True)) as client:
                    log.info("MQTT connected to %s:%d", host, port)
                    self.last.clear()
                    self._online = None
                    await client.subscribe(f"{self.base}/zone/+/+/set")
                    await self._publish_discovery(client)
                    tasks = [asyncio.create_task(self._publish_loop(client)),
                             asyncio.create_task(self._command_loop(client))]
                    try:
                        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        for t in done:
                            t.result()                   # re-raise
                    finally:
                        for t in tasks:
                            t.cancel()
                        if self._online is not False:
                            try:
                                await client.publish(avail, "offline", retain=True)
                            except aiomqtt.MqttError:
                                pass
            except aiomqtt.MqttError as exc:
                log.warning("MQTT connection lost (%s); retrying in 5s", exc)
                await asyncio.sleep(5)
