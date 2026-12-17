"""Bus I/O: one reader, one prioritised transmitter, immediate SAM replies.

Why this is fast:
* a single transmit task owns the bus and runs one request at a time, so there is
  never a collision between our own frames;
* writes jump the queue (priority 0) ahead of on-demand reads (1) and polls (2);
* a request waits only for ``bus_idle_ms`` of silence, not for a poll tick;
* a missing ACK is retried after ``ack_timeout_ms`` (not seconds);
* SAM replies to the thermostat bypass the queue entirely.
"""

from __future__ import annotations

import asyncio
import collections
import itertools
import logging
import time
from dataclasses import dataclass, field
from typing import Callable

from .config import Config
from .frame import (ADDR_DISCOVERY, EXCEPTION, READ, REPLY, WRITE, Frame, FrameExtractor,
                    build_frame, read_payload)

log = logging.getLogger(__name__)

PRIO_WRITE, PRIO_NOW, PRIO_POLL = 0, 1, 2
DISCOVERY_HOLDOFF_S = 180.0


@dataclass
class Reply:
    status: str                      # ok | exception | timeout | offline | holdoff
    data: bytes = b""
    code: int | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"


@dataclass(order=False)
class _Req:
    kind: str                        # read | write
    dst: int
    src: int
    reg: int
    payload: bytes
    prio: int
    timeout: float
    attempts: int
    fut: asyncio.Future = field(repr=False)


class Bus:
    def __init__(self, cfg: Config,
                 on_frame: Callable[[Frame], bytes | None] | None = None) -> None:
        self.cfg = cfg
        self.on_frame = on_frame
        self.connected = False
        self.last_rx = 0.0
        self.stats = collections.Counter()
        # last write we put on the bus, per (dst, register): for the debug screen
        self.write_log: dict[tuple[int, int], dict] = {}
        self._sniffed: dict[tuple, bytes] = {}      # LOG_FRAMES: last contents seen per register
        self._extractor = FrameExtractor()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._seq = itertools.count()
        self._match: _Req | None = None
        self._result: Reply | None = None
        self._event = asyncio.Event()
        self._recent_tx: collections.deque[bytes] = collections.deque(maxlen=32)
        self._own = {cfg.sam_address, cfg.fake_sam_address}
        self._conflict_warned = False
        self._holdoff_until = 0.0

    # ---- public API ------------------------------------------------------

    async def read(self, dst: int, reg: int, prio: int = PRIO_POLL, attempts: int = 1) -> Reply:
        return await self._submit(_Req("read", dst, self.cfg.fake_sam_address, reg,
                                       read_payload(reg), prio, self.cfg.read_timeout_ms / 1000,
                                       attempts, self._future()))

    async def write(self, dst: int, payload: bytes, prio: int = PRIO_WRITE) -> Reply:
        reg = (payload[1] << 8) | payload[2]
        return await self._submit(_Req("write", dst, self.cfg.sam_address, reg, payload, prio,
                                       self.cfg.ack_timeout_ms / 1000,
                                       self.cfg.write_attempts, self._future()))

    def send_now(self, raw: bytes) -> None:
        """Transmit immediately (SAM replies to the thermostat)."""
        if self._writer is None or not self.connected:
            return
        self._recent_tx.append(raw)
        self._writer.write(raw)
        self.stats["tx_replies"] += 1

    # ---- internals -------------------------------------------------------

    @staticmethod
    def _future() -> asyncio.Future:
        return asyncio.get_running_loop().create_future()

    async def _submit(self, req: _Req) -> Reply:
        await self._queue.put((req.prio, next(self._seq), req))
        return await req.fut

    async def tx_loop(self) -> None:
        while True:
            _, _, req = await self._queue.get()
            if req.fut.done():
                continue
            try:
                reply = await self._execute(req)
            except asyncio.CancelledError:
                raise
            except Exception:                                    # pragma: no cover
                log.exception("transmit failed")
                reply = Reply("offline")
            if not req.fut.done():
                req.fut.set_result(reply)

    async def _wait_ready(self, req: _Req) -> str | None:
        """Wait for connection + bus silence. Returns an error status or None when ready."""
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        idle = self.cfg.bus_idle_ms / 1000
        give_up = 0.5 if req.prio == PRIO_WRITE else 2.0   # then send anyway: never starve
        while True:
            if not self.connected:
                return "offline"
            now = loop.time()
            if now < self._holdoff_until:
                return "holdoff"
            if now - self.last_rx >= idle or now - t0 >= give_up:
                return None
            await asyncio.sleep(0.003)

    async def _execute(self, req: _Req) -> Reply:
        if req.kind == "write":
            if self.cfg.log_frames:
                log.info("FRAME %02X->%02X WRITE %04X len=%d %s  (sent by us)", req.src, req.dst, req.reg,
                         len(req.payload), req.payload[:43].hex(" ") + (" ..." if len(req.payload) > 43 else ""))
            log.debug("TX write %02X %04X: %s", req.dst, req.reg, req.payload.hex(" "))
        rep = await self._execute_once(req)
        if req.kind == "write":
            log.debug("write %04X result: %s%s", req.reg, rep.status,
                      f" (exception code {rep.code})" if rep.code is not None else "")
            prev = self.write_log.get((req.dst, req.reg), {"count": 0})
            self.write_log[(req.dst, req.reg)] = {"t": time.monotonic(), "payload": req.payload,
                                                  "status": rep.status, "count": prev["count"] + 1}
        return rep

    async def _execute_once(self, req: _Req) -> Reply:
        for attempt in range(req.attempts):
            err = await self._wait_ready(req)
            if err:
                return Reply(err)
            raw = build_frame(req.dst, req.src, READ if req.kind == "read" else WRITE, req.payload)
            self._match, self._result = req, None
            self._event.clear()
            self._recent_tx.append(raw)
            assert self._writer is not None
            self._writer.write(raw)
            self.stats["tx_" + req.kind] += 1
            try:
                await asyncio.wait_for(self._event.wait(), req.timeout)
            except asyncio.TimeoutError:
                pass
            self._match = None
            if self._result is not None:
                return self._result        # ok, or an exception: do not retry a refusal
            self.stats["timeout_" + req.kind] += 1
            if attempt + 1 < req.attempts:
                log.debug("no reply to %s %04X (attempt %d)", req.kind, req.reg, attempt + 1)
        return Reply("timeout")

    @staticmethod
    def _classify(req: _Req, f: Frame) -> Reply | None:
        prefix = bytes([0, req.reg >> 8, req.reg & 0xFF])
        if f.func == EXCEPTION:
            if len(f.payload) < 3 or f.payload[:3] == prefix:
                return Reply("exception", code=f.payload[3] if len(f.payload) > 3 else None)
            return None
        if f.func != REPLY:
            return None
        if req.kind == "read":
            return Reply("ok", f.payload[3:]) if f.payload[:3] == prefix else None
        # a write is acknowledged by a bare 00 (the SAM-style echo is accepted too)
        if f.payload == b"\x00" or f.payload[:3] == prefix:
            return Reply("ok")
        return None

    def _sniff(self, f: Frame) -> None:
        """LOG_FRAMES=1: print every write, exception and *changed* register content seen on the
        bus (so a mode change made at the thermostat's own screen shows up, without the polling noise)."""
        name = {READ: "READ ", REPLY: "REPLY", WRITE: "WRITE", EXCEPTION: "EXCPT"}.get(f.func, f"F{f.func:02X}")
        reg = f"{f.reg:04X}" if f.reg is not None else "----"
        key = (f.src, f.dst, f.func, f.reg)
        body = bytes(f.payload)
        if f.func == READ:
            if f.dst not in self._own:           # polling of other devices is just noise
                return
        elif f.func != WRITE and self._sniffed.get(key) == body:
            return
        self._sniffed[key] = body
        shown = body[:3 + 40].hex(" ") + (" ..." if len(body) > 43 else "")
        log.info("FRAME %02X->%02X %s %s len=%d %s", f.src, f.dst, name, reg, len(body), shown)

    def _dispatch(self, f: Frame, now: float) -> None:
        if f.raw in self._recent_tx:                    # our own bytes echoed back by the adapter
            self._recent_tx.remove(f.raw)
            self.stats["echo"] += 1
            return
        if self.cfg.log_frames:
            self._sniff(f)
        if f.src in self._own:
            if not self._conflict_warned:
                self._conflict_warned = True
                log.warning("another device is transmitting as 0x%02X; change SAM_ADDRESS / "
                            "FAKE_SAM_ADDRESS or remove the real SAM", f.src)
            return
        if f.src == ADDR_DISCOVERY or f.dst == ADDR_DISCOVERY:
            if now >= self._holdoff_until:
                log.info("thermostat commissioning seen: pausing transmit for %ds",
                         DISCOVERY_HOLDOFF_S)
            self._holdoff_until = now + DISCOVERY_HOLDOFF_S
        req = self._match
        if req is not None and f.dst == req.src and f.src == req.dst:
            result = self._classify(req, f)
            if result is not None:
                self._result = result
                self._event.set()
        if self.on_frame is not None:
            try:
                reply = self.on_frame(f)
            except Exception:                                 # pragma: no cover
                log.exception("frame handler failed")
                reply = None
            if reply:
                self.send_now(reply)

    # ---- connection ------------------------------------------------------

    async def _open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        cfg = self.cfg
        if cfg.serial_tty:
            try:
                import serial_asyncio_fast as serial_asyncio
            except ImportError:                                # pragma: no cover
                import serial_asyncio                           # type: ignore
            return await serial_asyncio.open_serial_connection(url=cfg.serial_tty,
                                                               baudrate=cfg.baud)
        if cfg.serial_socket:
            host, _, port = cfg.serial_socket.partition(":")
            return await asyncio.open_connection(host or "localhost", int(port or 23))
        raise RuntimeError("set SERIAL_TTY or SERIAL_SOCKET")

    async def run(self) -> None:
        """Connect, read forever, reconnect with backoff."""
        loop = asyncio.get_running_loop()
        backoff = 1.0
        while True:
            try:
                self._reader, self._writer = await self._open()
            except (OSError, RuntimeError) as exc:
                log.warning("cannot open bus (%s); retrying in %.0fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 15.0)
                continue
            log.info("bus connected (%s)", self.cfg.serial_tty or self.cfg.serial_socket)
            backoff = 1.0
            self.connected = True
            self.last_rx = loop.time()
            self._extractor = FrameExtractor()
            try:
                while True:
                    chunk = await self._reader.read(512)
                    if not chunk:
                        raise ConnectionError("bus closed")
                    now = loop.time()
                    self.last_rx = now
                    for frame in self._extractor.feed(chunk):
                        self.stats["rx_frames"] += 1
                        self._dispatch(frame, now)
            except (OSError, ConnectionError) as exc:
                log.warning("bus lost (%s)", exc)
            finally:
                self.connected = False
                if self._match is not None:
                    self._result = Reply("offline")
                    self._event.set()
                if self._writer is not None:
                    self._writer.close()
                self._reader = self._writer = None
            await asyncio.sleep(1.0)
