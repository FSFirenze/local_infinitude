"""Register decoders and write builders.

Layouts come from Infinitude (lib/CarBus/*.pm) and InfinitESP (infinitesp.h), and
the equipment offsets were checked against a live system with carrier_listener.py.
Offsets below are relative to the first data byte (after the ``00 TT RR`` prefix).
"""

from __future__ import annotations

import math
import struct

# --- register numbers -------------------------------------------------------
R_DEVICE_INFO = 0x0104
R_SAM_STATUS = 0x030D
R_STATE = 0x3B02        # zone temps, humidity, outdoor temp, mode/stage, clock
R_ZONES = 0x3B03        # per-zone fan, hold, setpoints, names (read/write)
R_VACATION = 0x3B04
R_ACCESSORIES = 0x3B05
R_DEALER = 0x3B06
R_ACTIVITY = 0x3B0E
R_COMFORT0 = 0x400A     # zone 1 comfort rows; zone n is 0x400A + n - 1

R_IDU_STATUS = 0x0306
R_IDU_CONFIG = 0x0316
IDU_REGS = (R_IDU_STATUS, R_IDU_CONFIG)
ODU_REGS = (0x0302, 0x0303, 0x0604, 0x0608, 0x060E, 0x061F, 0x3E01, 0x3E02)   # decoded when seen
# Actively polled: the two-stage-only registers 3E01/3E02 are left out (many units never answer);
# they are still decoded if they are seen on the bus.
ODU_POLL_REGS = tuple(r for r in ODU_REGS if r not in (0x3E01, 0x3E02))

STATE_SIZE = 29
ZONES_SIZE = 150

# system mode nibble (3B02 byte 22, low nibble)
MODE_HEAT, MODE_COOL, MODE_AUTO, MODE_EHEAT, MODE_HEATPUMP, MODE_OFF = range(6)
MODE_TO_HA = {MODE_HEAT: "heat", MODE_COOL: "cool", MODE_AUTO: "heat_cool",
              MODE_EHEAT: "heat", MODE_HEATPUMP: "heat", MODE_OFF: "off"}
HA_TO_MODE = {"off": MODE_OFF, "heat": MODE_HEAT, "cool": MODE_COOL, "heat_cool": MODE_AUTO}

FAN_TO_HA = {0: "auto", 1: "low", 2: "medium", 3: "high"}
HA_TO_FAN = {v: k for k, v in FAN_TO_HA.items()}

# 3B03 change flags
CHG_FAN, CHG_HOLD, CHG_HEAT, CHG_COOL, CHG_MODE, CHG_TIMER = 0x01, 0x02, 0x04, 0x08, 0x10, 0x80

HOLD_PERMANENT = 0xFFFF
HOLD_STEP, HOLD_MIN, HOLD_MAX = 15, 15, 1425   # thermostat floor/ceiling, 15 minute grid

ACTIVITIES = ("home", "away", "sleep", "wake")  # comfort row order (row 4 is "manual")


def u16(d: bytes, off: int) -> int:
    return struct.unpack_from(">H", d, off)[0]


def comfort_reg(zone: int) -> int:
    return R_COMFORT0 + zone - 1


# --- thermostat registers ---------------------------------------------------

def parse_state(d: bytes, from_write: bool = False) -> dict | None:
    """3B02. ``from_write``: broadcast/write form, whose header bytes are not trustworthy."""
    if len(d) < STATE_SIZE:
        return None
    out = {
        "temperature": list(d[3:11]),
        "humidity": list(d[11:19]),
        "oat": d[20],
        "stage": d[22] >> 4,
        "mode": d[22] & 0x0F,
        "weekday": d[25],
        "minutes": u16(d, 26),
        "displayed_zone": d[28],
    }
    if not from_write:
        out["metric"] = bool(d[1])
        out["active_zones"] = d[0]
    return out


def parse_zones(d: bytes) -> dict | None:
    """3B03 (reply form)."""
    if len(d) < 54:
        return None
    return {
        "active_zones": d[0],
        "metric": bool(d[1]),
        "fan": list(d[3:11]),
        "holding": d[11],
        "heat": list(d[12:20]),
        "cool": list(d[20:28]),
        "humidity_sp": list(d[28:36]),
        "timed": d[37],
        "hold_minutes": [u16(d, 38 + 2 * i) for i in range(8)],
        "names": [d[54 + 12 * i:66 + 12 * i].split(b"\0")[0].decode("ascii", "replace")
                  for i in range(8)] if len(d) >= ZONES_SIZE else [],
    }


def parse_comfort(d: bytes) -> list[dict] | None:
    """400A+: five 7-byte rows (home, away, sleep, wake, manual): heat, cool, fan, ..."""
    if len(d) < 35:
        return None
    return [{"heat": d[7 * i], "cool": d[7 * i + 1], "fan": d[7 * i + 2]} for i in range(5)]


def comfort_to_setpoint(raw: int, metric: bool) -> int:
    """Comfort rows hold whole degF, or half-degrees (degC x 2) on a Celsius bus."""
    return int(round(raw / 2)) if metric else raw


# --- write builders ---------------------------------------------------------

def quantize_hold(minutes: int) -> int:
    minutes = HOLD_STEP * int(0.5 + minutes / HOLD_STEP)
    return max(HOLD_MIN, min(HOLD_MAX, minutes))


def apply_zone_changes(base: bytes, zone: int, *, heat: int | None = None,
                       cool: int | None = None, fan: int | None = None,
                       hold: str | int | None = None) -> tuple[bytearray, int]:
    """Return (modified copy of a 3B03 read image, change flags).

    ``hold``: ``"cancel"``, ``"permanent"`` or a number of minutes (timed hold).
    Hold encodings were verified on hardware by Infinitude and InfinitESP:
    permanent = flag 0x02 + bit set, cancel = flag 0x02 + bit clear,
    timed = flags 0x82 + bit clear + minutes.
    """
    if len(base) < ZONES_SIZE:
        raise ValueError(f"3B03 image too short ({len(base)} bytes)")
    if not 1 <= zone <= 8:
        raise ValueError("zone must be 1-8")
    data = bytearray(base[:ZONES_SIZE])
    idx = zone - 1
    bit = 1 << idx
    flags = 0
    if fan is not None:
        data[3 + idx] = fan
        flags |= CHG_FAN
    if heat is not None:
        data[12 + idx] = heat
        flags |= CHG_HEAT
    if cool is not None:
        data[20 + idx] = cool
        flags |= CHG_COOL
    if hold is not None:
        dur = 0
        if hold == "permanent":
            data[11] |= bit
            flags |= CHG_HOLD
        elif hold == "cancel":
            data[11] &= ~bit & 0xFF
            flags |= CHG_HOLD
        else:
            dur = quantize_hold(int(hold))
            data[11] &= ~bit & 0xFF
            flags |= CHG_HOLD | CHG_TIMER
        struct.pack_into(">H", data, 38 + 2 * idx, dur)
        # The timed-hold bitmask is owned by the thermostat; echoing its own
        # "timed active" bit back with 0 minutes is contradictory. Send it clear.
        data[37] &= ~bit & 0xFF
    return data, flags


def build_zone_write(base: bytes, zone: int, **changes) -> tuple[bytes, bytes]:
    """Build a 3B03 write payload. Returns (payload, updated cache image).

    Header is ``[zone-1, 0x00, flags]`` in place of the read header, and the echoed
    hold timers of a non-hold write are zeroed (the thermostat otherwise re-applies
    them, floored to 15 minutes -- InfinitESP, 2026-09 capture).
    """
    data, flags = apply_zone_changes(base, zone, **changes)
    if not flags:
        raise ValueError("nothing to write")
    wire = bytearray(data)
    wire[0], wire[1], wire[2] = zone - 1, 0, flags
    if not flags & CHG_HOLD:
        wire[38:54] = bytes(16)
    payload = bytes([0, R_ZONES >> 8, R_ZONES & 0xFF]) + bytes(wire)
    cache = bytes(base[:3]) + bytes(data[3:])
    return payload, cache


def build_mode_writes(state_base: bytes, zones_base: bytes, mode: int) -> list[bytes]:
    """System mode needs a 3B03 notify (flag 0x10) then the 3B02 write (InfinitESP)."""
    if mode not in (MODE_HEAT, MODE_COOL, MODE_AUTO, MODE_OFF):
        raise ValueError(f"refusing to write mode nibble {mode}")
    if len(state_base) < STATE_SIZE or len(zones_base) < ZONES_SIZE:
        raise ValueError("register image too short")
    z = bytearray(zones_base[:ZONES_SIZE])
    z[0], z[1], z[2] = 0, 0, CHG_MODE
    z[38:54] = bytes(16)
    z[37] = 0
    s = bytearray(state_base[:STATE_SIZE])
    s[22] = mode & 0x0F          # stage nibble cleared: "mode change, system idle"
    s[0], s[1], s[2] = 0, 0, CHG_MODE
    return [bytes([0, 0x3B, 0x03]) + bytes(z), bytes([0, 0x3B, 0x02]) + bytes(s)]


# --- equipment registers (indoor / outdoor unit) ----------------------------

def _tlv(d: bytes, *types: int) -> float | None:
    """0302/0303: 4-byte [type, signed value] entries, value = raw / 16."""
    if not any(d):
        return None
    for wanted in types:
        for off in range(0, len(d) - 3, 4):
            if u16(d, off) == wanted:
                return struct.unpack_from(">h", d, off + 2)[0] / 16
    return None


def _f32(d: bytes, off: int) -> float | None:
    if len(d) < off + 4:
        return None
    value = struct.unpack_from(">f", d, off)[0]
    return round(value, 2) if math.isfinite(value) else None


def decode_equipment(unit: str, reg: int, d: bytes) -> dict:
    """Decode an IDU (``"idu"``) or ODU (``"odu"``) register reply.

    Keys not starting with ``_`` become Home Assistant sensors. ``_idu_cooling``
    is the IDU's cooling flag (0316 byte 2, low two bits == 2), used for hvac_action.
    """
    out: dict = {}
    if unit == "idu":
        if reg == R_IDU_STATUS and len(d) >= 3:
            out["idu_blower_rpm"] = u16(d, 1)
        elif reg == R_IDU_CONFIG and len(d) >= 6:
            out["idu_furnace_stage"] = d[0] & 0x0F       # 0 off, 1 low, 2 high on a 2-stage furnace
            out["idu_airflow_cfm"] = u16(d, 4)
            out["_idu_cooling"] = (d[2] & 0x03) == 2
    elif unit == "odu":
        if reg == 0x0302:
            out["odu_outdoor_temp_f"] = _tlv(d, 0x0111)
            out["odu_coil_temp_f"] = _tlv(d, 0x0112)
            out["odu_suction_temp_f"] = _tlv(d, 0x0130, 0x0154)
            out["odu_discharge_temp_f"] = _tlv(d, 0x0145, 0x0140)
            out["odu_subcooling_degf_int"] = _tlv(d, 0x014A)
        elif reg == 0x0303:
            out["odu_suction_pressure_psi"] = _tlv(d, 0x0130)
        elif reg == 0x0604 and len(d) >= 4:
            out["odu_compressor_target_rpm"] = u16(d, 0)
            out["odu_compressor_speed_rpm"] = u16(d, 2)
        elif reg == 0x0608 and len(d) >= 7:
            out["odu_compressor_frequency_hz"] = u16(d, 5) / 10
        elif reg == 0x060E and d:
            out["odu_compressor_stage"] = d[0]
        elif reg == 0x061F:
            out["odu_superheat_actual_f"] = _f32(d, 5)
            out["odu_subcooling_actual_f"] = _f32(d, 13)
        elif reg == 0x3E01 and len(d) >= 4:      # two-stage outdoor units
            for name, off in (("odu_outdoor_temp_f", 0), ("odu_coil_temp_f", 2)):
                if u16(d, off) != 0x03FF:         # 0x03FF = no sensor fitted
                    out[name] = struct.unpack_from(">h", d, off)[0] / 16
        elif reg == 0x3E02 and d and d[0] <= 7:
            out["odu_compressor_stage"] = d[0] >> 1
    return {k: v for k, v in out.items() if v is not None}
