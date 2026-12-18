# local_infinitude

A small, fast bridge between a **Carrier Infinity / Bryant Evolution** thermostat (the RS485 "ABCD" bus)
and **Home Assistant** over **MQTT** (Mosquitto). It exposes a normal HA **climate entity** per zone for
the main controls and separate **sensors** for everything else (indoor/outdoor unit data, humidity, hold
time left, …).

It talks to the bus directly: no web UI, no cloud proxy, no XML state files. The goals of this derivative work are

1. Enabling a fully wired, cloud independent, wi-fi independent connection to enhance reliable communications. Infinitude and InfinitESP are doing similar jobs, however Infinitude doesn't poll the thermostat continuously, does not write to the thermostat using the ABCD bus, rather using the proxy mechanism, and/or not fast enough for what I am looking for. InfinitESP relies on a wi-fi connection and router which can introduce unreliability or unnecessary dependencies in a typical home setup

2. Being a *reactive* thermostat: setpoint changes are put on the bus ahead of any polling, acknowledged and
retried, and shown in HA with a real world 3-5 sec latency.

3. Allowing to move past the 4.05 firmware version of the thermostat, as the proxy mechanism of Infinitude breaks on newer versions

Worth nothing that [anantha](https://github.com/anupcshan/anantha/) reaches similar goals

> ## Derivative work and thanks
> **local_infinitude is a derivative work of
> [nebulous/infinitude](https://github.com/nebulous/infinitude) (© 2015 John Lifsey) and
> [nebulous/infinitesp](https://github.com/nebulous/infinitesp) (© 2022 nebulous).**
> The bus framing, register layouts, write sequences (zone writes, holds, mode changes, SAM emulation)
> and the equipment decoders all come from the work of those projects and the community around them,
> who reverse engineered this protocol and verified it on real hardware. Our heartfelt thanks to
> everyone who contributed to Infinitude and InfinitESP: this project would not exist without you.
> Write payloads are checked byte-for-byte against Infinitude's own code in the test suite.
> Released under the MIT licence, keeping both upstream copyright notices (see `LICENSE`).

> ## Safety
> This software talks to, and can change settings on, HVAC equipment. Read `NOTICE`. It is experimental,
> **has not been tested on real hardware by its author** (it is tested against a simulator and against
> Infinitude's own output), and you use it at your own risk. Start with `EMULATE_SAM=0` (read-only).

## Quick start

```bash
git clone https://github.com/FSFirenze/local_infinitude.git
cd local_infinitude
# edit docker-compose.yaml: MQTT_BROKER, MQTT_USER, MQTT_PASS, device path
docker compose up -d --build
docker compose logs -f
```

Home Assistant must have the **MQTT integration** with discovery enabled (default prefix `homeassistant`).
The entities appear on their own under a device named `MQTT_DEVICE_NAME`.

> **Migrating from Infinitude:** stop the Infinitude container first, it also owns the bus (and, with
> `EMULATE_SAM`, the SAM address). If you keep `MQTT_TOPIC=infinitude` / `MQTT_INSTANCE_ID=infinitude`
> the new entities will collide with the old retained ones; delete the old entities or pick new values.

## What Home Assistant gets

| Entity | Notes |
|---|---|
| `climate` per zone | modes `off, heat, cool, heat_cool`; fan `auto, low, medium, high`; presets `schedule, home, away, sleep, wake, hold, hold_until` (HA adds `none`, treated as `schedule`); single setpoint in heat/cool, low/high in heat_cool; current temperature & humidity; `hvac_action` |
| `number` per zone | length of the `hold_until` preset in minutes (15-minute steps) |
| sensors | outdoor temp, hold time remaining, indoor-unit blower rpm / furnace stage / airflow, outdoor-unit temperatures, pressure, compressor rpm/frequency/stage, superheat, subcooling |
| availability | `…/availability` with an MQTT last-will, so entities go *unavailable* if the bridge or the bus dies |

`hvac_action` is derived from the equipment: cooling flag → *cooling*; furnace stage > 0 → *heating*;
compressor running → *cooling/heating* by mode; otherwise blower only → *fan*; else *idle*.

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `SERIAL_TTY` | – | RS485 adapter, e.g. `/dev/ttyRS485` (or `SERIAL_SOCKET=host:port` for a serial-over-TCP bridge) |
| `BAUD` | 38400 | bus speed |
| `ZONES` | `1` | comma list of zones to expose, e.g. `1,2` |
| `POLL_THERMOSTAT` | `3` | seconds between reads of 3B03 (zones) and 3B02 (state); `0` = passive only, minimum `0.25` |
| `POLL_EQUIPMENT` | `15` | seconds for one full cycle of indoor/outdoor unit registers; `0` = passive only |
| `EMULATE_SAM` | `0` | `1` = act as a SAM: answers the thermostat's queries **and enables all writes** |
| `HOLD_MINUTES` | `60` | default `hold_until` length |
| `MQTT_BROKER` | – | `host[:port]`; unset = log values only |
| `MQTT_USER` / `MQTT_PASS` | – | credentials |
| `MQTT_TOPIC` | `local_infinitude` | base topic for state/command topics |
| `MQTT_PREFIX` | `homeassistant` | discovery prefix |
| `MQTT_INSTANCE_ID` | `local_infinitude` | MQTT client id and unique-id prefix |
| `MQTT_DEVICE_NAME` | `Local Infinitude` | device name in HA |
| `SAM_ADDRESS` / `FAKE_SAM_ADDRESS` | `0x92` / `0x93` | our bus addresses (writes & SAM replies / reads) |
| `IDU_ADDRESS` / `ODU_ADDRESS` | auto | indoor/outdoor unit; learned from traffic, then by probing |
| `SAM_UNKNOWN_READ` | `silent` | reply to unknown SAM register reads: `silent` (InfinitESP) or `exception` (Infinitude) |
| `BUS_IDLE_MS` / `READ_TIMEOUT_MS` / `ACK_TIMEOUT_MS` / `WRITE_ATTEMPTS` | 50 / 400 / 1000 / 3 | bus timing |
| `EQUIPMENT_PROBE_DELAY` | 20 | seconds of passive listening before probing for the units |
| `LOGLEVEL` | `INFO` | `DEBUG` also logs written frames and what the SAM is asked |
| `LOG_FRAMES` | `0` | `1` = bus sniffer: logs every write, exception, and *changed* register content, plus reads of our SAM |
| `SETPOINT_COALESCE_MS` | `100` | HA sends low and high setpoints a few ms apart; they are merged into one bus write (`0` = off) |
| `MODE_RESEND` | `2` | re-send a mode write up to N times (every 4 s) if the thermostat has not adopted it; `0` = off |
| `DEBUG_SCREEN` | `0` | `1` = live one-page terminal view, see below |
| `DEBUG_SCREEN_INTERVAL` | `1` | seconds between redraws (min 0.2) |

`APP_SECRET`, `PASS_REQS`, `MODE`, `SCAN_THERMOSTAT` and `EMULATE_ZC` from Infinitude are accepted and
ignored (logged once): there is no web interface or cloud proxy to configure.

## Debug screen

`DEBUG_SCREEN=1` replaces the log output with a single page that is redrawn in place (no scrolling):
every thermostat/indoor/outdoor value with its **source register, byte offsets, current value and seconds
since it was last read**, the **last write per register** (age, ACK status, decoded value, how many were
sent), bus counters (rx/tx, timeouts, CRC errors), and the last few log lines.

It needs a terminal. In Docker, set `tty: true` and `stdin_open: true` in the compose file, then
`docker attach --sig-proxy=false local_infinitude` (detach with Ctrl-p Ctrl-q). Without a terminal
the option is ignored with a warning and normal logging continues. The page works with or without MQTT.

## My Hardware
A tiny PC, running Debian and HomeAssistant in a docker container, the Mosquitto container, the container of this software. the PC communicated to the ABCD bus thru a Waveshare USB to RS485/422 which has Isolated terminals, and based on the  Original FT232RL and SP485EEN chipsets. I am connecting only A, B and C, NOT the D terminal. The connection I am using is a non ideal star configuration, as follows

```text
ODU ----- FURNACE ----- THERMOSTAT
             |
             |
         WAVESHARE
```

The ODU-FURNACE and FURNACE-THERMOSTAT are traditional thermostat wires, while the FURNACE-WAVESHARE branch is a 10 ft repurposed Cat5e cable (A&B on a twisted pair, C on another pair)
it works but it would be better to intercept either the ODU-FURNACE or the FURNACE-THERMOSTAT wiring and connect there in a real daisy chain like the below

```text
ODU ----- FURNACE ----- WAVESHARE ----- THERMOSTAT
```
   or

```text
ODU ----- WAVESHARE ----- FURNACE ----- THERMOSTAT
```

## Why it is fast

* one task owns the port; a priority queue sends **writes first**, on-demand reads next, polls last;
* only one request is on the bus at a time, after a short idle gap (never starves: forced after 0.5 s);
* writes are retried when the thermostat's ACK does not arrive;
* after a command the new value is shown at once and the thermostat is re-read in a short burst until it
  agrees (or 8 s pass, then the real value wins);
* the thermostat already polls the equipment constantly, so unit values are also decoded **passively**.

## Differences from Infinitude worth knowing

* Presets (`home/away/sleep/wake`) are applied **on the bus** (comfort-row setpoints + hold), like
  InfinitESP. Infinitude's MQTT preset handler only edits its XML.
* Writes need `EMULATE_SAM=1`; with `0` the bridge never transmits anything the thermostat could act on.
* While a stage is running the thermostat's mode nibble shows the *running* direction; in `heat_cool`
  the bridge does not let that flip the displayed mode.
* No `electric_heat` / `eheat` / `heatpump` mode writing (refused).

## Development

```bash
pip install -r requirements.txt pytest && python -m pytest -q   # needs mosquitto for the MQTT tests
```
`tests/sim.py` is a simulated thermostat + indoor/outdoor unit on a TCP socket, used by the end-to-end
tests. `docs/PROTOCOL.md` lists the registers used.

## Licence

MIT, see `LICENSE` (copyright: FSFirenze, nebulous, John Lifsey) and `NOTICE`.

## Known issues

On my system, SYSTXCCITC01-B that runs the 4.05 firmware (CESR131626-04.05), 2-stage Furnace 58TN0A090C211320, Variable Speed Outside Unit 24VNA960A00310, no zoning, has been impossible to write the mode "off" on the thermostat, despite many attempts, the thermostat simply rejects the change. A similar challenge was in writing the mode "heat_cool" to the thermostat, which kept being rejected by the Thermostat, however the fix was simply turning on (enabling) the Auto Mode Set Up on the thermostat, under Service (long hold) / Setup / Thermostat 

I am currently having challenges in setting up pre-set modes, but this is not something that I am focusing on right now, as I use HomeAssistant to handle schedules and pre-sets. 
