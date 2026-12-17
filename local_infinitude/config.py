"""Configuration from environment variables (docker-compose friendly)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Mapping

_TRUE = {"1", "true", "yes", "on", "y"}


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in _TRUE


def _float(value: str | None, default: float) -> float:
    if value is None or value.strip() == "":
        return default
    try:
        return float(value)
    except ValueError:
        raise ValueError(f"expected a number, got {value!r}") from None


def _int(value: str | None, default: int | None) -> int | None:
    if value is None or value.strip() == "":
        return default
    return int(value.strip(), 0)  # accepts 146 and 0x92


@dataclass
class Config:
    # --- bus connection ---
    serial_tty: str = ""
    serial_socket: str = ""          # host:port of a TCP<->RS485 bridge
    baud: int = 38400
    # --- behaviour ---
    zones: tuple[int, ...] = (1,)
    poll_thermostat: float = 3.0     # seconds between 3B02/3B03 reads; 0 = passive only
    poll_equipment: float = 15.0     # seconds for a full IDU/ODU read cycle; 0 = passive only
    sam_mirror_mode: bool = True     # serve the commanded mode from the SAM during a mode change
    mode_resend: int = 2             # re-send an unadopted mode write this many times (every 4 s)
    setpoint_coalesce_ms: int = 100  # merge a low+high pair from HA into one bus write (0 = off)
    probe_delay: float = 20.0        # seconds of passive listening before probing for IDU/ODU
    emulate_sam: bool = False        # answer as a SAM and allow writes to the thermostat
    hold_minutes: int = 60           # default length of the hold_until preset
    # --- bus addressing / timing ---
    sam_address: int = 0x92          # source of writes and of replies to the thermostat
    fake_sam_address: int = 0x93     # source of our reads
    idu_address: int | None = None   # learned from traffic when unset
    odu_address: int | None = None
    sam_unknown_read: str = "silent"  # silent | exception
    bus_idle_ms: int = 50
    read_timeout_ms: int = 400
    ack_timeout_ms: int = 1000
    write_attempts: int = 3
    # --- MQTT / Home Assistant ---
    mqtt_broker: str = ""            # host[:port]
    mqtt_user: str = ""
    mqtt_pass: str = ""
    mqtt_prefix: str = "homeassistant"
    mqtt_topic: str = "local_infinitude"
    mqtt_instance_id: str = "local_infinitude"
    mqtt_device_name: str = "Local Infinitude"
    debug_screen: bool = False       # live single-page register/write view on the terminal
    debug_screen_interval: float = 1.0
    log_frames: bool = False         # bus sniffer: log writes and changed register contents
    loglevel: str = "INFO"
    _ignored: list[str] = field(default_factory=list, repr=False)

    @property
    def mqtt_host_port(self) -> tuple[str, int]:
        host, _, port = self.mqtt_broker.partition(":")
        return host, int(port) if port else 1883

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        g = e.get

        zones = tuple(int(z) for z in (g("ZONES") or "1").replace(" ", "").split(",") if z)
        if not zones or any(z < 1 or z > 8 for z in zones):
            raise ValueError("ZONES must be a comma list of zone numbers 1-8")

        cfg = cls(
            serial_tty=g("SERIAL_TTY", "") or "",
            serial_socket=g("SERIAL_SOCKET", "") or "",
            baud=_int(g("BAUD"), 38400),
            zones=zones,
            poll_thermostat=_float(g("POLL_THERMOSTAT"), 3.0),
            poll_equipment=_float(g("POLL_EQUIPMENT"), 15.0),
            sam_mirror_mode=_bool(g("SAM_MIRROR_MODE"), True),
            mode_resend=max(0, min(5, _int(g("MODE_RESEND"), 2))),
            setpoint_coalesce_ms=max(0, min(1000, _int(g("SETPOINT_COALESCE_MS"), 100))),
            probe_delay=_float(g("EQUIPMENT_PROBE_DELAY"), 20.0),
            emulate_sam=_bool(g("EMULATE_SAM")),
            debug_screen=_bool(g("DEBUG_SCREEN")),
            debug_screen_interval=max(0.2, _float(g("DEBUG_SCREEN_INTERVAL"), 1.0)),
            hold_minutes=_int(g("HOLD_MINUTES"), 60),
            sam_address=_int(g("SAM_ADDRESS"), 0x92),
            fake_sam_address=_int(g("FAKE_SAM_ADDRESS"), 0x93),
            idu_address=_int(g("IDU_ADDRESS"), None),
            odu_address=_int(g("ODU_ADDRESS"), None),
            sam_unknown_read=(g("SAM_UNKNOWN_READ") or "silent").lower(),
            bus_idle_ms=_int(g("BUS_IDLE_MS"), 50),
            read_timeout_ms=_int(g("READ_TIMEOUT_MS"), 400),
            ack_timeout_ms=_int(g("ACK_TIMEOUT_MS"), 1000),
            write_attempts=_int(g("WRITE_ATTEMPTS"), 3),
            mqtt_broker=g("MQTT_BROKER", "") or "",
            mqtt_user=g("MQTT_USER", "") or "",
            mqtt_pass=g("MQTT_PASS", "") or "",
            mqtt_prefix=g("MQTT_PREFIX") or "homeassistant",
            mqtt_topic=(g("MQTT_TOPIC") or "local_infinitude").strip("/"),
            mqtt_instance_id=g("MQTT_INSTANCE_ID") or "local_infinitude",
            mqtt_device_name=g("MQTT_DEVICE_NAME") or "Local Infinitude",
            log_frames=_bool(g("LOG_FRAMES")),
            loglevel=(g("LOGLEVEL") or "INFO").upper(),
        )
        if cfg.sam_unknown_read not in ("silent", "exception"):
            raise ValueError("SAM_UNKNOWN_READ must be 'silent' or 'exception'")
        if cfg.poll_thermostat < 0 or (0 < cfg.poll_thermostat < 0.25):
            raise ValueError("POLL_THERMOSTAT must be 0 or at least 0.25 seconds")
        if not cfg.mqtt_instance_id.replace("_", "").replace("-", "").isalnum():
            raise ValueError("MQTT_INSTANCE_ID may only contain letters, digits, _ and -")
        # Infinitude-only settings that have no meaning here; accepted so an old
        # compose file still starts, but reported once at startup.
        cfg._ignored = [k for k in ("APP_SECRET", "PASS_REQS", "MODE", "SCAN_THERMOSTAT",
                                    "EMULATE_ZC") if g(k)]
        return cfg
