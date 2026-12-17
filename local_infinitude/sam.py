"""Emulated System Access Module (SAM): the thermostat reads and writes it.

The thermostat expects a SAM on the bus: it reads its device info, status and the
3B0x tables, and writes an "activity" flag after it has processed one of our
writes. Replies here are immediate and never go through the transmit queue.
Behaviour follows Infinitude's CarBus::SAM and InfinitESP's SAM serving.
"""

from __future__ import annotations

import logging

from .config import Config
from .frame import EXCEPTION, READ, REPLY, WRITE, Frame, build_frame
from . import registers as R

log = logging.getLogger(__name__)


def _padded(text: str, size: int) -> bytes:
    return text.encode("ascii")[:size].ljust(size, b"\0")


def device_info() -> bytes:
    """0104, 120 bytes. Identity strings are the ones Infinitude's SAM presents."""
    return (_padded("SYSTEM ACCESS MODULE", 24) + _padded("", 24) + _padded("infinitude", 16)
            + _padded("INFINITUDE01", 20) + _padded("SAM00001", 12)
            + _padded("000000000001000000000001", 24))


def _defaults() -> dict[int, bytes]:
    dealer = (bytes([8, 0, 0, 3, 4, 4, 1, 0xFF, 0xFF, 1, 0, 0])
              + _padded("infinitude", 20) + bytes(20))
    return {
        R.R_DEVICE_INFO: device_info(),
        R.R_SAM_STATUS: bytes([61, 62, 63, 0, 0, 0, 0]),
        R.R_VACATION: bytes([0xFF, 0, 0, 0, 0, 0, 60, 85, 0, 100, 0]),
        R.R_DEALER: dealer,
        R.R_ACTIVITY: bytes([0]),
    }


class SamEmulator:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.addresses = {cfg.sam_address, cfg.fake_sam_address}
        self.regs: dict[int, bytes] = _defaults()
        self.reads_served = 0
        self.writes_acked = 0

    def mirror(self, reg: int, data: bytes) -> None:
        """Keep served copies of the thermostat-owned tables current."""
        if reg != R.R_DEVICE_INFO:
            self.regs[reg] = bytes(data)

    def handle(self, f: Frame) -> bytes | None:
        """Return a raw reply frame for a read/write addressed to us, else None."""
        if f.dst not in self.addresses or f.src in self.addresses:
            return None
        reg = f.reg
        if reg is None:
            return None
        if f.func == READ:
            data = self.regs.get(reg)
            if data is None:
                log.debug("SAM read of unknown register %04X from %02X", reg, f.src)
                if self.cfg.sam_unknown_read == "exception":
                    return self._reply(f, EXCEPTION, bytes([0, reg >> 8, reg & 0xFF, 0x04]))
                return None
            self.reads_served += 1
            log.debug("SAM served read %04X to %02X (%d bytes)%s", reg, f.src, len(data),
                      f" mode nibble {data[22] & 0x0F}" if reg == R.R_STATE and len(data) > 22 else "")
            return self._reply(f, REPLY, bytes([0, reg >> 8, reg & 0xFF]) + data)
        if f.func == WRITE:
            log.debug("SAM received write %04X from %02X: %s", reg, f.src, f.payload[:12].hex(" "))
            if len(f.payload) > 3:
                self.mirror(reg, f.payload[3:])
            self.writes_acked += 1
            return self._reply(f, REPLY, f.payload)   # echo, as Infinitude and InfinitESP do
        return None

    @staticmethod
    def _reply(f: Frame, func: int, payload: bytes) -> bytes:
        return build_frame(f.src, f.dst, func, payload, dst_bus=f.src_bus, src_bus=f.dst_bus)
