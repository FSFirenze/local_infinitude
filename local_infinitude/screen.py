"""Optional live debug page (DEBUG_SCREEN=1): one non-scrolling terminal screen showing every
register value we hold, how many seconds ago it was last updated, the last thing written to each
register, and the most recent log lines. Redrawn in place; nothing fancy."""

from __future__ import annotations

import asyncio
import collections
import logging
import shutil
import struct
import sys
import time

from . import __version__
from . import registers as R
from .bus import Bus
from .controller import Controller

T = 0x20
LOG_LINES = 6


class RingHandler(logging.Handler):
    """Keeps the last few log lines so they can be shown on the screen instead of scrolling."""

    def __init__(self, size: int = LOG_LINES) -> None:
        super().__init__()
        self.lines: collections.deque[str] = collections.deque(maxlen=size)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname).1s %(name)s: %(message)s",
                                            "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record).replace("\n", " "))


# (name, source label, register, byte range as shown in the docs, how to get the value)
# value getters: ("eq", key) = decoded equipment value, ("s", key[, idx]) = 3B02, ("z", key) = 3B03
EQUIPMENT_ROWS = [
    ("odu_outdoor_temp_f", "ODU 0302", "2-3"),
    ("odu_coil_temp_f", "ODU 0302", "6-7"),
    ("odu_suction_temp_f", "ODU 0302", "10-11"),
    ("odu_subcooling_degf_int", "ODU 0302", "14-15"),
    ("odu_discharge_temp_f", "ODU 0302", "22-23"),
    ("odu_suction_pressure_psi", "ODU 0303", "2-3"),
    ("odu_compressor_target_rpm", "ODU 0604", "0-1"),
    ("odu_compressor_speed_rpm", "ODU 0604", "2-3"),
    ("odu_compressor_frequency_hz", "ODU 0608", "5-6"),
    ("odu_superheat_actual_f", "ODU 061F", "5-8"),
    ("odu_subcooling_actual_f", "ODU 061F", "13-16"),
    ("odu_compressor_stage", "ODU 060E", "0"),
    ("idu_blower_rpm", "IDU 0306", "1-2"),
    ("idu_furnace_stage", "IDU 0316", "0"),
    ("idu_airflow_cfm", "IDU 0316", "4-5"),
]


def _fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        t = f"{v:.2f}"                 # 2 decimals, but never fewer than 1: 14.0, 53.5, 68.81
        return t[:-1] if t.endswith("0") else t
    return str(v)


def _age(now: float, t: float | None) -> str:
    return "never" if not t else f"{now - t:.1f}s"


def thermostat_rows(ctl: Controller) -> list[tuple[str, str, str, object, float | None]]:
    """(name, source, bytes, value, last-update time) from the thermostat tables as last read."""
    ss, zs = ctl.sysstate, ctl.zonestate
    t02 = ctl.regs.get((T, R.R_STATE), (None, None))[1]
    t03 = ctl.regs.get((T, R.R_ZONES), (None, None))[1]
    rows: list[tuple[str, str, str, object, float | None]] = []
    for z in ctl.cfg.zones:
        i = z - 1
        rows += [
            (f"zone{z}_current_temp", "Thermostat 3B02", str(3 + i), ss.get("temperature", [None] * 8)[i], t02),
            (f"zone{z}_humidity_pct", "Thermostat 3B02", str(11 + i), ss.get("humidity", [None] * 8)[i], t02),
            (f"zone{z}_target_temp_low", "Thermostat 3B03", str(12 + i), zs.get("heat", [None] * 8)[i], t03),
            (f"zone{z}_target_temp_high", "Thermostat 3B03", str(20 + i), zs.get("cool", [None] * 8)[i], t03),
            (f"zone{z}_fan", "Thermostat 3B03", str(3 + i),
             R.FAN_TO_HA.get(zs["fan"][i], zs["fan"][i]) if zs else None, t03),
            (f"zone{z}_hold", "Thermostat 3B03", "11/37",
             ctl.preset(z) if zs else None, t03),
        ]
    rows += [
        ("outdoor_temp", "Thermostat 3B02", "20", ss.get("oat"), t02),
        ("system_mode (nibble)", "Thermostat 3B02", "22 lo", R.MODE_TO_HA.get(ss["mode"], ss["mode"]) if ss else None, t02),
        ("system_stage", "Thermostat 3B02", "22 hi", ss.get("stage"), t02),
    ]
    return rows


def describe_write(reg: int, payload: bytes) -> str:
    """Short human summary of a write payload (00 TT RR + data)."""
    d = payload[3:]
    try:
        if reg == R.R_ZONES and len(d) >= 38:
            i, flags = d[0], d[2]
            parts = [f"zone{i + 1}", f"flags=0x{flags:02X}"]
            if flags & 0x01:
                parts.append(f"fan={R.FAN_TO_HA.get(d[3 + i], d[3 + i])}")
            if flags & 0x04:
                parts.append(f"low={d[12 + i]}")
            if flags & 0x08:
                parts.append(f"high={d[20 + i]}")
            if flags & 0x02:
                if flags & 0x80:
                    parts.append(f"hold=timed {struct.unpack_from('>H', d, 38 + 2 * i)[0]}min")
                else:
                    parts.append("hold=on" if d[11] & (1 << i) else "hold=off")
            if flags & 0x10:
                parts.append("(mode notify)")
            return " ".join(parts)
        if reg == R.R_STATE and len(d) >= 23:
            flags = d[2]
            txt = f"flags=0x{flags:02X}"
            if flags & 0x10:
                txt += f" mode={R.MODE_TO_HA.get(d[22] & 0x0F, d[22] & 0x0F)}"
            return txt
    except (IndexError, struct.error):
        pass
    return d[:16].hex(" ")


def render(ctl: Controller, bus: Bus, now: float | None = None, width: int = 100,
           log_lines: list[str] | None = None) -> list[str]:
    now = time.monotonic() if now is None else now
    cfg = ctl.cfg
    st = bus.stats
    hdr = (f"local_infinitude {__version__}  {time.strftime('%H:%M:%S')}  "
           f"bus={'connected' if bus.connected else 'DOWN'}  emulate_sam={'on' if cfg.emulate_sam else 'off'}  "
           f"poll={cfg.poll_thermostat}s")
    hdr2 = (f"IDU=0x{ctl.idu_addr:02X} " if ctl.idu_addr is not None else "IDU=? ") + \
           (f"ODU=0x{ctl.odu_addr:02X}  " if ctl.odu_addr is not None else "ODU=?  ") + \
           f"rx={st['rx_frames']} tx_read={st['tx_read']} tx_write={st['tx_write']} " \
           f"timeouts={st['timeout_read'] + st['timeout_write']} crc_err={bus._extractor.crc_errors}"
    lines = [hdr, hdr2, "",
             f"{'PARAMETER':<30}{'SOURCE':<17}{'BYTES':<7}{'VALUE':<12}{'LAST POLL'}"]
    for name, src, rng, val, t in thermostat_rows(ctl):
        lines.append(f"{name:<30}{src:<17}{rng:<7}{_fmt(val):<12}{_age(now, t)}")
    for name, src, rng in EQUIPMENT_ROWS:
        lines.append(f"{name:<30}{src:<17}{rng:<7}{_fmt(ctl.equip.get(name)):<12}"
                     f"{_age(now, ctl.equip_ts.get(name))}")
    lines += ["", f"{'LAST WRITES (REG xCOUNT)':<30}{'DEST':<6}{'AGE':<8}{'STATUS':<9}VALUE"]
    if not bus.write_log:
        lines.append("(none yet)")
    for (dst, reg), w in sorted(bus.write_log.items(), key=lambda kv: -kv[1]["t"])[:6]:
        lines.append(f"{f'{reg:04X} x{w['count']}':<30}{f'0x{dst:02X}':<6}"
                     f"{_age(now, w['t']):<8}{w['status']:<9}{describe_write(reg, w['payload'])}")
    if log_lines is not None:
        lines += ["", "LOG"] + (log_lines[-LOG_LINES:] or ["(empty)"])
    return [ln[:width] for ln in lines]


async def run(ctl: Controller, bus: Bus, ring: RingHandler | None) -> None:
    interval = ctl.cfg.debug_screen_interval
    out = sys.stdout
    out.write("\x1b[2J\x1b[?25l")                       # clear once, hide cursor
    try:
        while True:
            cols, rows = shutil.get_terminal_size((100, 50))
            lines = render(ctl, bus, width=cols - 1, log_lines=list(ring.lines) if ring else None)
            out.write("\x1b[H" + "".join(f"{ln}\x1b[K\n" for ln in lines[:rows - 1]) + "\x1b[J")
            out.flush()
            await asyncio.sleep(interval)
    finally:
        out.write("\x1b[?25h\n")
        out.flush()
