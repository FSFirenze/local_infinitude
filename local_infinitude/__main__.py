"""Entry point: ``python -m local_infinitude`` (settings come from environment variables)."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

from . import __version__
from .bus import Bus
from .config import Config
from .controller import Controller
from .ha import Publisher
from .screen import RingHandler
from .screen import run as run_screen

log = logging.getLogger("local_infinitude")


async def _log_changes(ctl: Controller) -> None:
    """No MQTT broker configured: print state changes (useful for first bring-up)."""
    last: dict[str, str] = {}
    while True:
        await ctl.changed.wait()
        ctl.changed.clear()
        await asyncio.sleep(0.05)
        for k, v in ctl.snapshot().items():
            if last.get(k) != v:
                last[k] = v
                log.info("%-32s %s", k, v)


async def amain() -> None:
    cfg = Config.from_env()
    level = getattr(logging, cfg.loglevel, logging.INFO)
    ring: RingHandler | None = None
    use_screen = cfg.debug_screen and sys.stdout.isatty()
    if use_screen:
        ring = RingHandler()                     # log lines go onto the screen, not the terminal
        logging.basicConfig(level=level, handlers=[ring])
    else:
        logging.basicConfig(level=level, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    if cfg.debug_screen and not use_screen:
        log.warning("DEBUG_SCREEN needs a terminal: set `tty: true` in the compose file and use "
                    "`docker attach`; continuing with normal logging")
    log.info("local_infinitude %s (derivative of Infinitude and InfinitESP, MIT)", __version__)
    if cfg._ignored:
        log.info("ignoring Infinitude-only settings: %s", ", ".join(cfg._ignored))
    if not (cfg.serial_tty or cfg.serial_socket):
        sys.exit("set SERIAL_TTY (e.g. /dev/ttyRS485) or SERIAL_SOCKET (host:port)")
    log.info("zones=%s poll_thermostat=%ss poll_equipment=%ss emulate_sam=%s",
             list(cfg.zones), cfg.poll_thermostat, cfg.poll_equipment, cfg.emulate_sam)
    if not cfg.emulate_sam:
        log.info("EMULATE_SAM is off: read-only, commands from Home Assistant will be refused")

    bus = Bus(cfg)
    ctl = Controller(cfg, bus)
    tasks = [asyncio.create_task(bus.run(), name="bus"),
             asyncio.create_task(bus.tx_loop(), name="tx"),
             asyncio.create_task(ctl.poll_loop(), name="poll")]
    if cfg.mqtt_broker:
        tasks.append(asyncio.create_task(Publisher(cfg, ctl).run(), name="mqtt"))
    elif not use_screen:
        log.warning("MQTT_BROKER not set: running without Home Assistant, logging values only")
        tasks.append(asyncio.create_task(_log_changes(ctl), name="log"))
    else:
        log.warning("MQTT_BROKER not set: running without Home Assistant")

    if use_screen:
        tasks.append(asyncio.create_task(run_screen(ctl, bus, ring), name="screen"))

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    waiter = asyncio.create_task(stop.wait())
    done, _ = await asyncio.wait([waiter, *tasks], return_when=asyncio.FIRST_COMPLETED)
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for t in done:
        if t is not waiter and not t.cancelled() and t.exception():
            raise t.exception()


def main() -> None:
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
