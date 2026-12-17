"""Thermostat state, polling schedule and commands.

State is fed from *every* frame on the bus (the thermostat polls the indoor and
outdoor units constantly, so most values arrive for free) plus our own reads.
Commands are bus writes shaped exactly like the ones Infinitude and InfinitESP
verified on hardware; after a command the displayed value is held optimistically
for a few seconds and the thermostat is read back at 2 Hz until it confirms.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from typing import Any

from . import registers as R
from .bus import PRIO_NOW, PRIO_POLL, Bus
from .config import Config
from .frame import ADDR_THERMOSTAT as T, REPLY, WRITE, Frame
from .sam import SamEmulator

log = logging.getLogger(__name__)

PENDING_S = 6.0          # how long a commanded value is shown before the bus must confirm it
MODE_PENDING_S = 8.0
MODE_RESEND_S = 4.0      # InfinitESP re-sends a write after 4 s; we do so only if the mode was not adopted
BURST_S = 8.0            # fast read-back window after a command
BURST_INTERVAL = 0.5
SLOW_POLL_S = 31.0       # comfort rows (preset detection / activity writes)
KEEPALIVE_S = 3.0        # SAM-style polling that keeps the thermostat's "SAM comm fault" clear
KEEPALIVE_REGS = (R.R_DEVICE_INFO, 0x3003, 0x3005)
STALE_S = 120.0


class CommandError(Exception):
    """A command could not be carried out (message is safe to show a user)."""


def _fmt(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.2f}".rstrip("0").rstrip(".")
    return str(value)


class Controller:
    def __init__(self, cfg: Config, bus: Bus) -> None:
        self.cfg = cfg
        self.bus = bus
        self.sam = SamEmulator(cfg) if cfg.emulate_sam else None
        self.regs: dict[tuple[int, int], tuple[bytes, float]] = {}
        self.metric = False
        self.sysstate: dict = {}
        self.zonestate: dict = {}
        self.comfort: dict[int, list[dict]] = {}
        self.sys_mode: int | None = None
        self._mode_pending_until = 0.0
        self.pending: dict[tuple[int, str], tuple[Any, float]] = {}
        self.equip: dict[str, Any] = {}
        self.equip_ts: dict[str, float] = {}
        self.idu_addr = cfg.idu_address
        self.odu_addr = cfg.odu_address
        self.hold_minutes = {z: R.quantize_hold(cfg.hold_minutes) for z in cfg.zones}
        self.last_thermostat_rx = 0.0
        self.changed = asyncio.Event()
        self._burst_until = 0.0
        self._cmd_lock = asyncio.Lock()
        self._mode_seq = 0
        self._tasks: set[asyncio.Task] = set()
        self._dropped: dict[tuple[int, int], tuple[int, float]] = {}
        bus.on_frame = self.on_frame

    # ---- bus -> state ----------------------------------------------------

    def _touch(self) -> None:
        self.changed.set()

    def on_frame(self, f: Frame) -> bytes | None:
        now = time.monotonic()
        reg = f.reg
        if f.src == T:
            self.last_thermostat_rx = now
            if reg is not None and len(f.payload) > 3:
                if f.func == REPLY:
                    self._ingest_thermostat(reg, f.data, False, now)
                elif f.func == WRITE and reg == R.R_STATE:
                    self._ingest_thermostat(reg, f.data, True, now)
        elif f.func == REPLY and reg is not None and len(f.payload) > 3:
            unit = self._unit_for(f.src, reg)
            if unit:
                self._ingest_equipment(unit, reg, f.data, now)
        return self.sam.handle(f) if self.sam else None

    def _state_for_sam(self, data: bytes, now: float) -> bytes:
        """What we serve as 3B02 when the thermostat reads the SAM. While a mode change is
        pending it must carry the commanded mode (the thermostat may read it back to adopt
        the change, as InfinitESP does); our own polling must not overwrite it with the old one."""
        if (self.cfg.sam_mirror_mode and self._mode_pending_until
                and now < self._mode_pending_until and len(data) > 22):
            patched = bytearray(data)
            patched[22] = (self.sys_mode or 0) & 0x0F
            return bytes(patched)
        return bytes(data)

    def _unit_for(self, addr: int, reg: int) -> str | None:
        if reg in R.IDU_REGS and (addr == self.idu_addr or (self.idu_addr is None and addr >> 4 == 4)):
            if self.idu_addr is None:
                self.idu_addr = addr
                log.info("indoor unit found at 0x%02X", addr)
            return "idu"
        if reg in R.ODU_REGS and (addr == self.odu_addr or (self.odu_addr is None and addr >> 4 == 5)):
            if self.odu_addr is None:
                self.odu_addr = addr
                log.info("outdoor unit found at 0x%02X", addr)
            return "odu"
        return None

    def _ingest_equipment(self, unit: str, reg: int, data: bytes, now: float) -> None:
        changed = False
        for key, val in R.decode_equipment(unit, reg, data).items():
            if self.equip.get(key) != val:
                self.equip[key] = val
                changed = True
            self.equip_ts[key] = now
        if changed:
            self._touch()

    def _ingest_thermostat(self, reg: int, data: bytes, from_write: bool, now: float) -> None:
        if reg == R.R_STATE:
            p = R.parse_state(data, from_write)
            if not p:
                return
            self.regs[(T, reg)] = (bytes(data), now)
            if self.sam:
                self.sam.mirror(reg, self._state_for_sam(data, now))
            if "metric" in p:
                self.metric = p["metric"]
            self.sysstate.update(p)
            self._update_mode(p["mode"], p["stage"], now)
            self._touch()
        elif reg == R.R_ZONES and not from_write:
            p = R.parse_zones(data)
            if not p:
                return
            self.regs[(T, reg)] = (bytes(data), now)
            if self.sam:
                self.sam.mirror(reg, data)
            self.metric = p["metric"]
            self.zonestate = p
            self._resolve_pending(now)
            self._touch()
        elif reg == R.R_ACCESSORIES and self.sam and not from_write:
            self.sam.mirror(reg, data)
        elif R.R_COMFORT0 <= reg < R.R_COMFORT0 + 8 and not from_write:
            rows = R.parse_comfort(data)
            if rows:
                self.comfort[reg - R.R_COMFORT0 + 1] = rows
                self._touch()

    def _update_mode(self, nibble: int, stage: int, now: float) -> None:
        """The mode nibble shows the *running direction* while stage > 0, so an AUTO
        system would flap heat_cool -> cool -> heat_cool. Trust it only when idle,
        when it says AUTO, or when we do not believe we are in AUTO (InfinitESP rule)."""
        if self._mode_pending_until:
            if now < self._mode_pending_until:
                if nibble == self.sys_mode:
                    self._mode_pending_until = 0.0
                return
            self._mode_pending_until = 0.0
            if nibble != self.sys_mode:
                log.warning("system mode: wrote %s and the thermostat acknowledged it, but it reports "
                            "%s (stage %d) after %.0fs: the change was NOT adopted",
                            R.MODE_TO_HA.get(self.sys_mode, self.sys_mode),
                            R.MODE_TO_HA.get(nibble, nibble), stage, MODE_PENDING_S)
        if stage == 0 or nibble == R.MODE_AUTO or self.sys_mode != R.MODE_AUTO:
            self.sys_mode = nibble

    # ---- derived values --------------------------------------------------

    def _polled(self, zone: int, field: str) -> Any:
        zs, i = self.zonestate, zone - 1
        if not zs:
            return None
        if field == "hold":
            if zs["timed"] >> i & 1:
                return "timed"
            return "perm" if zs["holding"] >> i & 1 else "none"
        return zs[field][i]

    def eff(self, zone: int, field: str) -> Any:
        ent = self.pending.get((zone, field))
        if ent and time.monotonic() < ent[1]:
            return ent[0]
        return self._polled(zone, field)

    def _resolve_pending(self, now: float) -> None:
        for (zone, field), (value, until) in list(self.pending.items()):
            polled = self._polled(zone, field)
            if polled != value and now >= until:
                log.warning("zone %d %s: wrote %s and the thermostat acknowledged it, but it still "
                            "reports %s after %.0fs: the change was NOT adopted (out of range, "
                            "inside the heat/cool deadband, or not allowed in this mode?)",
                            zone, field, value, polled, PENDING_S)
            if now >= until or polled == value:
                del self.pending[(zone, field)]

    def preset(self, zone: int) -> str | None:
        hold = self.eff(zone, "hold")
        if hold is None:
            return None
        if hold == "timed":
            return "hold_until"
        if hold == "perm":
            heat, cool, fan = (self.eff(zone, k) for k in ("heat", "cool", "fan"))
            for name, row in zip(R.ACTIVITIES, self.comfort.get(zone, [])):
                if (R.comfort_to_setpoint(row["heat"], self.metric) == heat
                        and R.comfort_to_setpoint(row["cool"], self.metric) == cool
                        and row["fan"] == fan):
                    return name
            return "hold"
        return "schedule"

    def _fresh_equip(self, key: str) -> Any:
        ts = self.equip_ts.get(key)
        return self.equip.get(key) if ts and time.monotonic() - ts < STALE_S else None

    def action(self) -> str | None:
        mode = self.sys_mode
        if mode is None:
            return None
        if mode == R.MODE_OFF:
            return "off"
        if self._fresh_equip("_idu_cooling"):
            return "cooling"
        if (self._fresh_equip("idu_furnace_stage") or 0) > 0:
            return "heating"
        if (self._fresh_equip("odu_compressor_speed_rpm") or 0) > 0:
            return "cooling" if mode == R.MODE_COOL else "heating"
        raw, stage = self.sysstate.get("mode"), self.sysstate.get("stage", 0)
        if stage > 0 and raw in (R.MODE_HEAT, R.MODE_EHEAT, R.MODE_HEATPUMP):
            return "heating"
        if stage > 0 and raw == R.MODE_COOL:
            return "cooling"
        if (self._fresh_equip("idu_blower_rpm") or 0) > 0:
            return "fan"
        return "idle"

    @property
    def unit(self) -> str:
        return "C" if self.metric else "F"

    @property
    def temp_limits(self) -> tuple[int, int]:
        return (5, 37) if self.metric else (40, 99)

    @property
    def bus_ok(self) -> bool:
        return self.bus.connected and time.monotonic() - self.last_thermostat_rx < 60

    def snapshot(self) -> dict[str, str]:
        """All current values as {topic suffix: payload}."""
        out: dict[str, str] = {}
        ss = self.sysstate
        for z in self.cfg.zones:
            i = z - 1
            b = f"zone/{z}/"
            if ss:
                out[b + "current_temp"] = _fmt(ss["temperature"][i])
                out[b + "humidity"] = _fmt(ss["humidity"][i])
            if self.sys_mode is not None:
                out[b + "mode"] = R.MODE_TO_HA.get(self.sys_mode, "heat_cool")
                if (act := self.action()):
                    out[b + "action"] = act
            if self.zonestate:
                heat, cool = self.eff(z, "heat"), self.eff(z, "cool")
                out[b + "temp_low"], out[b + "temp_high"] = _fmt(heat), _fmt(cool)
                single = {R.MODE_HEAT: heat, R.MODE_EHEAT: heat, R.MODE_HEATPUMP: heat,
                          R.MODE_COOL: cool}.get(self.sys_mode)
                out[b + "temp"] = _fmt(single) if single is not None else "None"
                out[b + "fan"] = R.FAN_TO_HA.get(self.eff(z, "fan"), "auto")
                if (p := self.preset(z)):
                    out[b + "preset"] = p
                timed = self._polled(z, "hold") == "timed"
                out[b + "hold_remaining"] = _fmt(self.zonestate["hold_minutes"][i] if timed else 0)
            out[b + "hold_minutes"] = _fmt(self.hold_minutes[z])
        if ss:
            out["sensor/outdoor_temp"] = _fmt(ss["oat"])
        for key, val in self.equip.items():
            if not key.startswith("_"):
                out["sensor/" + key] = _fmt(val)
        return out

    # ---- commands --------------------------------------------------------

    def _burst(self) -> None:
        self._burst_until = time.monotonic() + BURST_S

    def _need_write(self) -> None:
        if not self.cfg.emulate_sam:
            raise CommandError("read-only: set EMULATE_SAM=1 to allow writes to the thermostat")

    async def _fresh(self, reg: int, max_age: float, size: int) -> bytes:
        ent = self.regs.get((T, reg))
        if ent and len(ent[0]) >= size and time.monotonic() - ent[1] <= max_age:
            return ent[0]
        rep = await self.bus.read(T, reg, PRIO_NOW, attempts=2)
        if not rep.ok:
            raise CommandError(f"thermostat did not answer a read of {reg:04X} ({rep.status})")
        ent = self.regs.get((T, reg))
        if not ent or len(ent[0]) < size:
            raise CommandError(f"register {reg:04X} reply too short")
        return ent[0]

    def _set_pending(self, zone: int, ch: dict) -> None:
        until = time.monotonic() + PENDING_S
        for field in ("heat", "cool", "fan"):
            if ch.get(field) is not None:
                self.pending[(zone, field)] = (ch[field], until)
        hold = ch.get("hold")
        if hold is not None:
            kind = "none" if hold == "cancel" else "perm" if hold == "permanent" else "timed"
            self.pending[(zone, "hold")] = (kind, until)

    async def _write_zone(self, zone: int, **changes: Any) -> None:
        self._need_write()
        if zone not in self.cfg.zones:
            raise CommandError(f"zone {zone} is not configured")
        async with self._cmd_lock:
            base = await self._fresh(R.R_ZONES, 3.0, R.ZONES_SIZE)
            payload, cache = R.build_zone_write(base, zone, **changes)
            rep = await self.bus.write(T, payload)
            if not rep.ok:
                raise CommandError(f"zone write not acknowledged ({rep.status})")
            self.regs[(T, R.R_ZONES)] = (cache, time.monotonic())
            if self.sam:
                self.sam.mirror(R.R_ZONES, cache)
            self._set_pending(zone, changes)
            self._burst()
            self._touch()
        log.info("zone %d write ok: %s", zone, changes)

    async def set_mode(self, ha_mode: str) -> None:
        nibble = R.HA_TO_MODE.get(ha_mode)
        if nibble is None:
            raise CommandError(f"unknown mode {ha_mode!r}")
        self._need_write()
        async with self._cmd_lock:
            state = await self._fresh(R.R_STATE, 3.0, R.STATE_SIZE)
            zones = await self._fresh(R.R_ZONES, 3.0, R.ZONES_SIZE)
            payloads = R.build_mode_writes(state, zones, nibble)
            previous_mode = self.sys_mode
            if self.sam and self.cfg.sam_mirror_mode:   # serve the new mode before the thermostat asks
                mirrored = bytearray(state)
                mirrored[22] = nibble & 0x0F
                self.sam.mirror(R.R_STATE, bytes(mirrored))
            self.sys_mode = nibble
            window = MODE_PENDING_S + self.cfg.mode_resend * MODE_RESEND_S
            self._mode_pending_until = time.monotonic() + window
            for payload in payloads:
                rep = await self.bus.write(T, payload)
                if not rep.ok:
                    self.sys_mode, self._mode_pending_until = previous_mode, 0.0
                    if self.sam and self.cfg.sam_mirror_mode:
                        self.sam.mirror(R.R_STATE, state)
                    raise CommandError(f"mode write not acknowledged ({rep.status})")
            self._mode_pending_until = time.monotonic() + window
            self._mode_seq += 1
            if self.cfg.mode_resend:
                task = asyncio.get_running_loop().create_task(
                    self._mode_resend(self._mode_seq, ha_mode, payloads))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            self._burst()
            self._touch()
        log.info("system mode write ok: %s", ha_mode)

    async def _mode_resend(self, seq: int, ha_mode: str, payloads: list[bytes]) -> None:
        """The thermostat ACKs a mode write whether or not it adopts it. If it has not adopted
        it a few seconds later, send the same pair again (as InfinitESP does)."""
        for n in range(1, self.cfg.mode_resend + 1):
            await asyncio.sleep(MODE_RESEND_S)
            if seq != self._mode_seq or not self._mode_pending_until:
                return                                  # superseded, or the thermostat adopted it
            async with self._cmd_lock:
                if seq != self._mode_seq or not self._mode_pending_until:
                    return
                log.info("system mode %s not adopted yet: sending the write again (%d/%d)",
                         ha_mode, n, self.cfg.mode_resend)
                for payload in payloads:
                    rep = await self.bus.write(T, payload)
                    if not rep.ok:
                        log.warning("mode re-send not acknowledged (%s)", rep.status)
                        return

    async def set_fan(self, zone: int, ha_fan: str) -> None:
        fan = R.HA_TO_FAN.get(ha_fan)
        if fan is None:
            raise CommandError(f"unknown fan mode {ha_fan!r}")
        await self._write_zone(zone, fan=fan)

    def _clamp(self, value: float) -> int:
        lo, hi = self.temp_limits
        return max(lo, min(hi, int(round(value))))

    async def set_temp_low(self, zone: int, value: float) -> None:
        await self._write_zone(zone, heat=self._clamp(value))

    async def set_setpoints(self, zone: int, low: float | None = None, high: float | None = None) -> None:
        """Low and/or high in ONE bus write. Home Assistant sends both in heat_cool; two writes
        2 ms apart made the thermostat drop the first (seen on hardware)."""
        changes: dict[str, Any] = {}
        if low is not None:
            changes["heat"] = self._clamp(low)
        if high is not None:
            changes["cool"] = self._clamp(high)
        if changes:
            await self._write_zone(zone, **changes)

    async def set_temp_high(self, zone: int, value: float) -> None:
        await self._write_zone(zone, cool=self._clamp(value))

    async def set_temp(self, zone: int, value: float) -> None:
        if self.sys_mode in (R.MODE_HEAT, R.MODE_EHEAT, R.MODE_HEATPUMP):
            await self.set_temp_low(zone, value)
        elif self.sys_mode == R.MODE_COOL:
            await self.set_temp_high(zone, value)
        else:
            raise CommandError("single setpoint only applies in heat or cool mode")

    def set_hold_minutes(self, zone: int, minutes: float) -> None:
        if zone not in self.hold_minutes:
            raise CommandError(f"zone {zone} is not configured")
        self.hold_minutes[zone] = R.quantize_hold(int(minutes))
        self._touch()

    async def set_preset(self, zone: int, preset: str) -> None:
        p = preset.lower()
        if p in ("none", "schedule"):
            await self._write_zone(zone, hold="cancel")
        elif p == "hold":
            await self._write_zone(zone, hold="permanent")
        elif p == "hold_until":
            await self._write_zone(zone, hold=self.hold_minutes[zone])
        elif p in R.ACTIVITIES:
            rows = self.comfort.get(zone)
            if rows is None:
                rep = await self.bus.read(T, R.comfort_reg(zone), PRIO_NOW, attempts=2)
                rows = self.comfort.get(zone) if rep.ok else None
            if rows is None:
                raise CommandError("comfort profile not available from the thermostat yet")
            row = rows[R.ACTIVITIES.index(p)]
            await self._write_zone(zone, heat=R.comfort_to_setpoint(row["heat"], self.metric),
                                   cool=R.comfort_to_setpoint(row["cool"], self.metric),
                                   fan=row["fan"], hold="permanent")
        else:
            raise CommandError(f"unknown preset {preset!r}")

    # ---- polling ---------------------------------------------------------

    def _equipment_targets(self) -> list[tuple[int, int]]:
        now = time.monotonic()
        targets = []
        for addr, regs in ((self.idu_addr, R.IDU_REGS), (self.odu_addr, R.ODU_POLL_REGS)):
            if addr is not None:
                targets += [(addr, r) for r in regs
                            if self._dropped.get((addr, r), (0, 0.0))[1] <= now]
        return targets

    async def _poll(self, dst: int, reg: int, track: bool = False) -> None:
        rep = await self.bus.read(dst, reg, PRIO_POLL)
        if not track:
            return
        key = (dst, reg)
        if rep.ok:
            self._dropped.pop(key, None)
        elif rep.status in ("timeout", "exception"):
            fails = self._dropped.get(key, (0, 0.0))[0] + 1
            if fails >= 3:
                log.info("%02X register %04X does not answer: pausing it for 10 min", dst, reg)
                self._dropped[key] = (0, time.monotonic() + 600)
            else:
                self._dropped[key] = (fails, 0.0)

    async def _probe_equipment(self) -> None:
        for attr, cands, reg in (("idu_addr", (0x40, 0x3E, 0x42), R.R_IDU_STATUS),
                                 ("odu_addr", (0x52, 0x50, 0x51), 0x0302)):
            if getattr(self, attr) is not None:
                continue
            for addr in cands:
                rep = await self.bus.read(addr, reg, PRIO_POLL)
                if rep.status in ("ok", "exception"):
                    setattr(self, attr, addr)
                    log.info("%s found at 0x%02X by probing", attr[:3], addr)
                    break

    async def poll_loop(self) -> None:
        cfg = self.cfg
        now = time.monotonic()
        next_fast = next_keep = now
        next_slow = now + 1.0
        next_equip = now + 2.0
        next_probe = now + cfg.probe_delay
        keep = itertools.cycle(KEEPALIVE_REGS)
        eq_idx = 0
        while True:
            await asyncio.sleep(0.02)
            if not self.bus.connected:
                continue
            now = time.monotonic()
            if cfg.poll_thermostat > 0 and now >= next_fast:
                interval = cfg.poll_thermostat
                if now < self._burst_until:
                    interval = min(interval, BURST_INTERVAL)
                next_fast = now + interval
                await self._poll(T, R.R_ZONES)
                await self._poll(T, R.R_STATE)
            elif self.sam and now >= next_keep:
                next_keep = now + KEEPALIVE_S
                await self._poll(T, next(keep))
            elif now >= next_slow and (cfg.poll_thermostat > 0 or self.sam):
                next_slow = now + SLOW_POLL_S
                for z in cfg.zones:
                    await self._poll(T, R.comfort_reg(z))
            elif cfg.poll_equipment > 0 and now >= next_probe and (
                    self.idu_addr is None or self.odu_addr is None):
                next_probe = now + 120.0
                await self._probe_equipment()
            elif cfg.poll_equipment > 0 and now >= next_equip:
                targets = self._equipment_targets()
                if targets:
                    addr, reg = targets[eq_idx % len(targets)]
                    eq_idx += 1
                    next_equip = now + cfg.poll_equipment / len(targets)
                    await self._poll(addr, reg, track=True)
                else:
                    next_equip = now + 5.0
