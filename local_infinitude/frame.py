"""ABCD (RS485) bus frames: build, parse, resynchronise.

Frame layout (all verified against Infinitude's CarBus::Frame and the
carrier_listener.py capture tool):

    [0] dst  [1] dst_bus  [2] src  [3] src_bus  [4] length  [5] pid  [6] ext
    [7] func  [8 .. 8+length) payload  [-2:] CRC-16/ARC, little endian

A register read payload is ``00 TT RR``; a reply is ``00 TT RR <data>``; a
write is ``00 TT RR <data>`` and is acknowledged by a bare ``00`` reply.
"""

from __future__ import annotations

from dataclasses import dataclass

READ, REPLY, WRITE, EXCEPTION = 0x0B, 0x06, 0x0C, 0x15

ADDR_THERMOSTAT = 0x20
ADDR_DISCOVERY = 0x1F  # thermostat is commissioning: stay off the bus
ADDR_SAM = 0x92
ADDR_FAKESAM = 0x93
ADDR_BROADCAST = 0xF1

MIN_FRAME = 10  # 8 header bytes + 2 CRC bytes (payload length >= 1 in practice)
MAX_FRAME = 10 + 255


def _make_table() -> list[int]:
    table = []
    for i in range(256):
        crc = i
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
        table.append(crc)
    return table


_TABLE = _make_table()


def crc16(data: bytes) -> int:
    """CRC-16/ARC (reflected 0xA001, initial value 0)."""
    crc = 0
    for byte in data:
        crc = (crc >> 8) ^ _TABLE[(crc ^ byte) & 0xFF]
    return crc


@dataclass(frozen=True, slots=True)
class Frame:
    dst: int
    dst_bus: int
    src: int
    src_bus: int
    pid: int
    ext: int
    func: int
    payload: bytes
    raw: bytes

    @property
    def reg(self) -> int | None:
        """Register number (table << 8 | row), or None when not a register payload."""
        p = self.payload
        if len(p) >= 3 and p[0] == 0:
            return (p[1] << 8) | p[2]
        return None

    @property
    def data(self) -> bytes:
        """Register data after the 3-byte ``00 TT RR`` prefix."""
        return self.payload[3:]


def build_frame(dst: int, src: int, func: int, payload: bytes,
                dst_bus: int = 1, src_bus: int = 1) -> bytes:
    if not 1 <= len(payload) <= 255:
        raise ValueError(f"payload length {len(payload)} out of range")
    body = bytes([dst, dst_bus, src, src_bus, len(payload), 0, 0, func]) + payload
    crc = crc16(body)
    return body + bytes([crc & 0xFF, crc >> 8])


def read_payload(reg: int) -> bytes:
    return bytes([0, reg >> 8, reg & 0xFF])


class FrameExtractor:
    """Incremental, resynchronising frame parser for a noisy half-duplex byte stream."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.crc_errors = 0

    def feed(self, data: bytes) -> list[Frame]:
        buf = self._buf
        buf += data
        n = len(buf)
        out: list[Frame] = []
        i = 0
        keep_from: int | None = None  # first candidate still waiting for more bytes
        while n - i >= MIN_FRAME:
            length = buf[i + 4]
            if buf[i + 3] != 1 or buf[i + 1] not in (0, 1, 0xF1) or length == 0:
                i += 1
                continue
            end = i + 10 + length
            if end > n:
                if keep_from is None:
                    keep_from = i
                i += 1
                continue
            raw = bytes(buf[i:end])
            if crc16(raw[:-2]) != raw[-2] | (raw[-1] << 8):
                self.crc_errors += 1
                i += 1
                continue
            out.append(Frame(raw[0], raw[1], raw[2], raw[3], raw[5], raw[6], raw[7],
                             raw[8:-2], raw))
            i = end
            keep_from = None
        if keep_from is not None:
            del buf[:keep_from]
        else:
            del buf[:i]                  # everything before i is consumed or rejected
        return out
