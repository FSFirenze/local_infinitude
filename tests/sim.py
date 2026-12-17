"""A simulated thermostat + indoor/outdoor unit on a TCP "RS485 bridge".

Behaves like the real devices in the ways that matter to the bridge: serves the
3B02/3B03/comfort/equipment registers, acknowledges writes with a bare 00, adopts
write flags (optionally after a delay, like the real thermostat), emits its own
chatter (broadcast 3B02, reads of the SAM, 3B0E activity writes, unsolicited IDU
replies), can echo every byte back like a half-duplex adapter, and can drop ACKs.
"""

from __future__ import annotations

import asyncio
import struct

from local_infinitude.frame import (EXCEPTION, READ, REPLY, WRITE, FrameExtractor, build_frame,
                                    read_payload)

TSTAT, IDU, ODU, SAM, FAKESAM, BCAST = 0x20, 0x40, 0x52, 0x92, 0x93, 0xF1


def tlv(*entries: tuple[int, float]) -> bytes:
    return b"".join(struct.pack(">Hh", t, int(round(v * 16))) for t, v in entries)


class SimThermostat:
    def __init__(self, metric: bool = False, echo: bool = False, adopt_delay: float = 0.0,
                 drop_acks: int = 0, chatter: float = 0.0) -> None:
        self.metric, self.echo, self.adopt_delay = metric, echo, adopt_delay
        self.drop_acks = drop_acks
        self.chatter = chatter
        self.mode, self.stage = 2, 0                      # AUTO, idle
        self.temperature, self.humidity, self.oat = 70, 45, 54
        self.fan = [0] * 8
        self.heat, self.cool = [70] * 8, [78] * 8
        self.holding, self.timed = 0, 0
        self.hold_minutes = [0] * 8
        self.furnace_stage, self.cooling_flag, self.airflow = 0, 0, 0
        self.blower_rpm, self.comp_rpm = 0, 0
        self.comfort = [(70, 76, 0), (62, 82, 0), (66, 78, 1), (70, 76, 2), (68, 76, 0)]
        self.writes: list[tuple[int, int, bytes]] = []    # (reg, flags, payload)
        self.reads: list[int] = []
        self.sam_replies: list = []
        self.client_frames: list = []
        self.server: asyncio.base_events.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self._tasks: list[asyncio.Task] = []
        self.port = 0

    # ---- register images -------------------------------------------------

    def reg_3b02(self) -> bytes:
        d = bytearray(29)
        d[0], d[1] = 1, int(self.metric)
        d[3:11] = bytes([self.temperature] + [0] * 7)
        d[11:19] = bytes([self.humidity] + [0] * 7)
        d[20] = self.oat
        d[22] = (self.stage << 4) | self.mode
        d[25] = 3
        struct.pack_into(">H", d, 26, 600)
        d[28] = 1
        return bytes(d)

    def reg_3b03(self) -> bytes:
        d = bytearray(150)
        d[0], d[1] = 1, int(self.metric)
        d[3:11] = bytes(self.fan)
        d[11] = self.holding
        d[12:20], d[20:28] = bytes(self.heat), bytes(self.cool)
        d[28:36] = bytes([50] * 8)
        d[37] = self.timed
        for i, m in enumerate(self.hold_minutes):
            struct.pack_into(">H", d, 38 + 2 * i, m)
        for i in range(8):
            d[54 + 12 * i:54 + 12 * i + 6] = f"Zone {i + 1}".encode()
        return bytes(d)

    def registers(self, dst: int) -> dict[int, bytes]:
        if dst == TSTAT:
            comfort = b"".join(bytes([h, c, f, 0, 0, 0x1E, 0x1E]) for h, c, f in self.comfort)
            return {0x3B02: self.reg_3b02(), 0x3B03: self.reg_3b03(), 0x400A: comfort,
                    0x0104: b"THERMOSTAT".ljust(120, b"\0"), 0x3003: bytes(4), 0x3005: bytes(4)}
        if dst == IDU:
            return {0x0306: bytes([0]) + struct.pack(">H", self.blower_rpm) + bytes(7),
                    0x0316: bytes([self.furnace_stage, 0, self.cooling_flag, 0])
                    + struct.pack(">HH", self.airflow, 512) + bytes(6)}
        if dst == ODU:
            return {
                0x0302: tlv((0x0111, 53.875), (0x0112, 53.5625), (0x0130, 53.75),
                            (0x014A, 0.0), (0x0120, 70.0), (0x0145, 91.6875)),
                0x0303: bytes([0x01, 0x30]) + struct.pack(">H", 120 * 16),
                0x0604: struct.pack(">HH", self.comp_rpm, self.comp_rpm),
                0x0608: bytes(5) + struct.pack(">H", int(self.comp_rpm / 30 * 10)),
                0x060E: bytes([2 if self.comp_rpm else 0]) + bytes(124),
                0x061F: bytes(1) + struct.pack(">ffffff", 7.5, 13.8, 14.0, 15.8, -5.0, 0.039),
            }
        return {}

    # ---- server ----------------------------------------------------------

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for w in self._writers:
            w.close()
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        if self.chatter:
            self._tasks.append(asyncio.create_task(self._chatter(writer)))
        ext = FrameExtractor()
        try:
            while data := await reader.read(512):
                if self.echo:
                    writer.write(data)
                for f in ext.feed(data):
                    self.client_frames.append(f)
                    if f.func in (READ, WRITE) and f.src in (SAM, FAKESAM) \
                            and f.dst in (TSTAT, IDU, ODU):
                        await self._serve(f, writer)
                    elif f.func in (REPLY, EXCEPTION) and f.src in (SAM, FAKESAM) \
                            and f.dst == TSTAT:
                        self.sam_replies.append(f)
        except (ConnectionError, asyncio.CancelledError):
            pass

    def _send(self, writer: asyncio.StreamWriter, dst, src, func, payload) -> None:
        writer.write(build_frame(dst, src, func, payload))

    async def _serve(self, f, writer) -> None:
        regs = self.registers(f.dst)
        reg = f.reg
        if f.func == READ:
            self.reads.append(reg)
            if reg in regs:
                self._send(writer, f.src, f.dst, REPLY, read_payload(reg) + regs[reg])
            else:
                self._send(writer, f.src, f.dst, EXCEPTION, read_payload(reg) + b"\x04")
        elif f.func == WRITE and f.dst == TSTAT:
            flags = f.payload[5] if len(f.payload) > 5 else 0
            self.writes.append((reg, flags, f.payload))
            if self.drop_acks > 0:
                self.drop_acks -= 1
            else:
                self._send(writer, f.src, f.dst, REPLY, b"\x00")
            if self.adopt_delay:
                asyncio.get_running_loop().call_later(self.adopt_delay, self._adopt, reg, f.payload)
            else:
                self._adopt(reg, f.payload)

    def _adopt(self, reg: int, payload: bytes) -> None:
        w = payload[3:]
        flags, idx = w[2], w[0]
        if reg == 0x3B03 and len(w) >= 150:
            if flags & 1:
                self.fan[idx] = w[3 + idx]
            if flags & 4:
                self.heat[idx] = w[12 + idx]
            if flags & 8:
                self.cool[idx] = w[20 + idx]
            if flags & 2:
                bit = 1 << idx
                if flags & 0x80:
                    self.holding &= ~bit & 0xFF
                    self.timed |= bit
                    self.hold_minutes[idx] = struct.unpack_from(">H", w, 38 + 2 * idx)[0]
                elif w[11] & bit:
                    self.holding |= bit
                    self.timed &= ~bit & 0xFF
                else:
                    self.holding &= ~bit & 0xFF
                    self.timed &= ~bit & 0xFF
                    self.hold_minutes[idx] = 0
        elif reg == 0x3B02 and len(w) >= 29 and flags & 0x10:
            self.mode, self.stage = w[22] & 0x0F, 0

    # ---- thermostat-initiated chatter ------------------------------------

    async def _chatter(self, writer: asyncio.StreamWriter) -> None:
        n = 0
        while True:
            await asyncio.sleep(self.chatter)
            n += 1
            self._send(writer, BCAST, TSTAT, WRITE, bytes([0, 0x3B, 0x02]) + self.reg_3b02())
            regs = self.registers(IDU)
            self._send(writer, TSTAT, IDU, REPLY, read_payload(0x0316) + regs[0x0316])
            self._send(writer, SAM, TSTAT, READ, read_payload(0x0104))
            self._send(writer, SAM, TSTAT, READ, read_payload(0x030D))
            self._send(writer, SAM, TSTAT, WRITE, bytes([0, 0x3B, 0x0E, 1]))
            self._send(writer, SAM, TSTAT, READ, read_payload(0x1234))   # unknown register
